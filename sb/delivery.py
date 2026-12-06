"""Evidence and explicit apply for file and coding jobs."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from .fsutil import flocked
from .paths import WORKSPACE

MANIFEST = '.sb-deliverables.json'
BACKUP = '.sb-backup'
DIGEST = re.compile(r'[a-f0-9]{64}')
PROTECTED = {'.git', '.agents', '.codex', '.aws', '.ssh', MANIFEST}


def roots_summary(policy):
    """One line naming the permitted write/workdir roots (N11, 30 Nov 2026). Paths only, no values."""
    cfg = policy.get('writable_roots') or {}
    allowed = cfg.get('allowed_prefixes', [WORKSPACE])
    denied = cfg.get('deny', [])
    return ('allowed: existing dirs strictly under ' + ', '.join(allowed)
            + ('; denied: ' + ', '.join(denied) if denied else '')
            + '; see `sb roots`')


def _nearest_dir(raw):
    p = raw
    while not p.exists() and p != p.parent:
        p = p.parent
    return p


def allowed_root(value, policy):
    raw = Path(value)
    if not raw.is_absolute() or '..' in raw.parts:
        raise ValueError(f'write roots must be absolute directory paths (got {value}); ' + roots_summary(policy))
    try:
        root = raw.resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(f'write root {raw} does not exist (nearest existing: {_nearest_dir(raw)}); '
                         + roots_summary(policy)) from None
    cfg = policy.get('writable_roots') or {}
    allowed = [Path(p).resolve() for p in cfg.get('allowed_prefixes', [WORKSPACE])]
    denied = [Path(p).resolve() for p in cfg.get('deny', [])]
    if (raw != root or not root.is_dir() or PROTECTED.intersection(root.parts)
            or not any(root != base and root.is_relative_to(base) for base in allowed)
            or any(root.is_relative_to(path) for path in denied)):
        raise ValueError(f'write root {raw} is outside the permitted project directories; ' + roots_summary(policy))
    return root


def entry_path(root, name):
    rel = Path(name)
    if rel.is_absolute() or not rel.parts or '..' in rel.parts or PROTECTED.intersection(rel.parts):
        raise ValueError('invalid deliverable path')
    path = root / rel
    if path.resolve() != path or path.is_symlink():
        raise ValueError('deliverables must not follow symlinks')
    return path


def digest(path):
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError('deliverables must be regular files')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def files(jobdir, meta):
    manifest = jobdir / MANIFEST
    if manifest.is_symlink():
        raise ValueError('invalid deliverables manifest')
    rows = json.loads(manifest.read_text())
    if not isinstance(rows, list) or not rows:
        raise ValueError('deliverables manifest must list files')
    roots = [Path(root) for root in meta.get('writable_roots', ())]
    seen = set()
    for item in rows:
        root = jobdir if meta.get('needs_apply') else Path(item['root'])
        if not meta.get('needs_apply') and root not in roots:
            raise ValueError('file is outside the declared write roots')
        path = entry_path(root, item['path'])
        after, before = item['after'], item['before']
        target_key = item['path'] if meta.get('needs_apply') else path
        if (not isinstance(after, str) or not DIGEST.fullmatch(after)
                or (before is not None and (not isinstance(before, str) or not DIGEST.fullmatch(before)))
                or target_key in seen or before == after or digest(path) != after):
            raise ValueError('invalid, duplicate or unverified deliverable')
        seen.add(target_key)
        yield path, Path(item['path']), before, after


def require_evidence(jobdir, meta):
    try:
        return bool(list(files(jobdir, meta)))
    except (ValueError, OSError, TypeError, KeyError):
        return False


def instructions(meta):
    if not meta.get('write_contract'):
        return ''
    if meta.get('needs_apply'):
        mode = 'Work only in this job work directory. Stage files at their target-relative paths. The worker will mark success PARTIAL — needs apply.'
    else:
        mode = 'Write only inside these declared roots: ' + ', '.join(meta['writable_roots'])
    return ('\n\n' + mode + '\nIn ' + (meta.get('delivery_workdir') or meta['workdir']) + ', '
            f'write {MANIFEST} as a JSON array with one object per delivered file. '
            'Use path (relative to the target root), before (previous target SHA-256 or null for new files), '
            'and after (delivered SHA-256). For declared roots also supply root (absolute declared root). '
            'Use the original target to determine before. Raise missing access or conflicts in RESULT. '
            'Use SB-STATUS COMPLETE only when the substantive work and its checks are finished.\n')


def finish(jobdir, meta, status, text):
    if not meta.get('write_contract') or meta.get('applied') or status != 'done':
        return status, text
    if not require_evidence(jobdir, meta):
        reason = ('needs apply; ' if meta.get('needs_apply') else '') + 'missing or invalid file delivery evidence'
    elif meta.get('needs_apply'):
        reason = 'needs apply'
    else:
        return status, text
    meta['sb_status'] = {'label': 'PARTIAL', 'reason': reason}
    return 'blocked', text.rstrip() + f'\n\nSB-STATUS: PARTIAL — {reason}'


def salvage(jobdir, meta):
    """FX2 (22 Nov 2026): a stalled/timed-out attempt whose declared outputs verify against the manifest is PARTIAL,
    not failed (job 2b8900 wrote all its files, then went quiet). Returns the PARTIAL reason, or None."""
    if not meta.get('write_contract') or not require_evidence(jobdir, meta):
        return None
    return 'outputs delivered, final message missing' + ('; needs apply' if meta.get('needs_apply') else '')


def apply(store, jid, policy, target=None):
    if not re.fullmatch(r'\d{8}-\d{6}-[a-f0-9]{6}', jid):
        raise ValueError('invalid Switchboard job ID')
    with flocked(os.path.join(store.ledger.dir, 'apply.lock')):
        meta = store.read(jid)
        if meta.get('applied'):
            return
        if (meta.get('status') != 'blocked' or not meta.get('needs_apply')
                or (meta.get('sb_status') or {}).get('reason') != 'needs apply'):
            raise ValueError('job has no verified staged delivery waiting for apply')
        declared_target = meta.get('apply_target')
        if target and declared_target and Path(target) != Path(declared_target):
            raise ValueError('apply target differs from the submitter-specified target')
        if not (target or declared_target):
            raise ValueError('supply a reviewed destination with --target')
        root = allowed_root(target or declared_target, policy)
        job = Path(store.jdir(jid))
        work = job / 'work'
        entries = list(files(work, meta))
        pending = []
        deny = [Path(p).resolve() for p in (policy.get('writable_roots') or {}).get('deny', [])]
        for staged, rel, before, after in entries:
            dest = entry_path(root, rel)
            if any(dest.is_relative_to(path) for path in deny) or dest.is_relative_to(job):
                raise ValueError('protected apply destination')
            current = digest(dest)
            if current == after:  # retry after a previous partial apply
                continue
            if current != before:
                raise ValueError(f'target changed since staging: {rel}')
            backup = dest.with_name(dest.name + BACKUP)
            if backup.is_symlink() or (backup.exists() and digest(backup) != current):
                raise ValueError(f'backup collision: {rel}')
            pending.append((staged, dest, backup, current))
        for staged, dest, backup, current in pending:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if current is not None and not backup.exists():
                shutil.copy2(dest, backup)
            mode_from = dest if current is not None else staged
            mode = stat.S_IMODE(mode_from.stat().st_mode) & 0o777
            with tempfile.NamedTemporaryFile(prefix='.sb-apply-', dir=dest.parent, delete=False) as handle:
                with staged.open('rb') as stream:
                    shutil.copyfileobj(stream, handle)
                os.fchmod(handle.fileno(), mode)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(handle.name, dest)
        for _, rel, _, expected in entries:
            if digest(entry_path(root, rel)) != expected:
                raise ValueError(f'write verification failed: {rel}')
        result = job / 'RESULT.md'
        archived = result.with_name(result.name + BACKUP)
        if not archived.exists():
            shutil.copy2(result, archived)
        meta['applied'] = {'target': str(root), 'files': len(entries)}
        meta['sb_status'] = {'label': 'COMPLETE', 'reason': 'applied and verified'}
        store._finish(meta, 'done', archived.read_text().rstrip() +
                      f'\n\nSB-STATUS: COMPLETE — applied and verified {len(entries)} files')
