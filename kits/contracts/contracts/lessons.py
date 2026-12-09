#!/usr/bin/env python3
"""Lessons register: one append-only store of what went wrong, why, how it was fixed and how it is prevented. No AI.

Store: state/lessons.jsonl (override with LESSONS_STORE). Every change appends the full lesson record again (rev+1);
the last line per id is current. Nothing is ever rewritten or deleted.
  {id, rev, at, first_at, ref, refs[], bot, category, subject, what, root_cause, fix, prevention, status open|fixed,
   recurrence, fixed_at, recurrence_after_fix}

A lesson is keyed by category plus an optional normalised subject (lowercase, collapsed whitespace). The same category
with different subjects are separate lessons. A recurrence on a lesson marked fixed reopens it and raises an alert
through the notifier hook: the fix did not hold. The default notifier prints to stderr; pass your own to page someone.

  lessons.py add --bot NAME --ref REF --category CAT [--subject '...'] --what ... [--cause --fix --prevention]
  lessons.py list [--status open|fixed] [--category C] [--json]
  lessons.py fix L-0003 --fix "what changed" [--cause "..."] [--prevention "..."]
  lessons.py stats [--json]
  lessons.py backfill-subjects --mapping FILE [--dry-run]
"""
import argparse, collections, fcntl, json, os, sys, time
from datetime import datetime

HERE = os.getcwd()  # the store lives in ./state of the directory you run from
STORE = os.environ.get('LESSONS_STORE', os.path.join(HERE, 'state', 'lessons.jsonl'))
FIELDS = ('what', 'root_cause', 'fix', 'prevention')
MAX_REFS = 25

def iso(t=None):
    return datetime.fromtimestamp(t or time.time()).astimezone().isoformat(timespec='seconds')


def load(path=None):
    """Current lessons {id: record} (last line per id wins). Skips unreadable lines rather than failing."""
    cur = {}
    p = path or STORE
    if not os.path.exists(p):
        return cur
    with open(p) as f:
        for line in f:
            try:
                r = json.loads(line)
                cur[r['id']] = r
            except (ValueError, KeyError, TypeError):
                continue
    return cur


def _append(rec, path=None):
    p = path or STORE
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'a') as f:
        f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + '\n')


def _locked(path=None):
    p = (path or STORE) + '.lock'
    os.makedirs(os.path.dirname(p), exist_ok=True)
    lk = open(p, 'a'); fcntl.flock(lk, fcntl.LOCK_EX)
    return lk


def norm_subject(s):
    """Lowercase and collapse whitespace so 'Hindsight  Codex' matches 'hindsight codex'."""
    return ' '.join((s or '').casefold().split())


def by_key(cur, category, subject=''):
    want = norm_subject(subject)
    for r in cur.values():
        if r.get('category') == category and norm_subject(r.get('subject') or '') == want:
            return r
    return None


def by_category(cur, category):
    """First lesson in this category with a blank subject (legacy). Prefer by_key when a subject is known."""
    return by_key(cur, category, '')


def add(category, *, bot, ref, what='', root_cause='', fix='', prevention='', status='open', count=1, refs=None,
        at=None, path=None, notifier=None, subject=''):
    """Create or bump the lesson for this category and subject. Returns (record, event) where event is created|bumped|regressed.
    regressed = recurrence on a lesson marked fixed: reopened and the notifier is called (notifier(title, lines)).
    subject is optional; blank keeps one lesson per category."""
    if not category or not ref:
        raise ValueError('category and ref are required')
    lk = _locked(path)
    try:
        cur = load(path)
        subj = norm_subject(subject)
        old = by_key(cur, category, subj)
        now = at or iso()
        if old is None:
            n = 1 + max([int(i.split('-')[1]) for i in cur if i.startswith('L-')] or [0])
            rec = {'id': f'L-{n:04d}', 'rev': 1, 'at': now, 'first_at': now, 'ref': ref,
                   'refs': list(dict.fromkeys((refs or []) + [ref]))[-MAX_REFS:], 'bot': bot, 'category': category,
                   'subject': subj,
                   'what': what, 'root_cause': root_cause, 'fix': fix, 'prevention': prevention, 'status': status,
                   'recurrence': count, 'fixed_at': now if status == 'fixed' else None, 'recurrence_after_fix': 0}
            event = 'created'
        else:
            if ref in old.get('refs', []):
                return old, 'duplicate'
            rec = dict(old, rev=old.get('rev', 1) + 1, at=now, ref=ref, bot=bot or old.get('bot'),
                       subject=old.get('subject', subj),
                       recurrence=old.get('recurrence', 1) + count,
                       refs=(old.get('refs', []) + [ref])[-MAX_REFS:])
            for k, v in (('what', what), ('root_cause', root_cause)):
                if v and not old.get(k):
                    rec[k] = v
            event = 'bumped'
            if old.get('status') == 'fixed':
                rec['recurrence_after_fix'] = old.get('recurrence_after_fix', 0) + count
                rec['status'] = 'open'
                rec['what'] = (f'REGRESSED after fix of {old.get("fixed_at")}: {what or ""}').strip()
                event = 'regressed'
        _append(rec, path)
    finally:
        lk.close()
    if event == 'regressed':
        (notifier or _notify_default)(f'lesson {rec["id"]} {category}: the fix did not hold',
                                    [f'{rec["id"]} ({category}) recurred after it was marked fixed at {old.get("fixed_at")}',
                                     f'fix was: {(old.get("fix") or "-")[:200]}', f'new ref: {ref}',
                                     f'recurrence after fix: {rec["recurrence_after_fix"]}',
                                     f'python3 {os.path.abspath(__file__)} list --category {category}'])
    return rec, event


def backfill_subjects(mapping, path=None, *, dry_run=False, at=None, log=None):
    """Additively stamp subject keys on existing lessons; never rewrites or deletes history.

    mapping: {lesson_id: subject}. Only mapped lessons get a new revision carrying the normalised subject, so a
    future add() with that same subject matches and a genuine repeat still regresses. Every other current lesson
    without a subject keeps category-only matching and is reported in 'ambiguous' with a warning. Returns a summary.
    """
    log = log or (lambda msg: print(msg, file=sys.stderr))
    lk = _locked(path)
    try:
        cur = load(path)
        now = at or iso()
        planned, unchanged, unknown = {}, [], []
        for lid, subject in sorted(mapping.items()):
            if lid not in cur:
                unknown.append(lid)
                continue
            subj = norm_subject(subject)
            if not subj:
                unknown.append(lid)
                continue
            old = cur[lid]
            if norm_subject(old.get('subject') or '') == subj:
                unchanged.append(lid)
                continue
            cat = old.get('category')
            for oid, other in cur.items():
                if oid != lid and other.get('category') == cat and norm_subject(other.get('subject') or '') == subj:
                    raise ValueError(f'mapping would collide with {oid} on category {cat!r} subject {subj!r}')
            key = (cat, subj)
            if key in planned and planned[key] != lid:
                raise ValueError(f'mapping gives {planned[key]} and {lid} the same category+subject key')
            planned[key] = lid
        if not dry_run:
            for (category, subject), lid in sorted(planned.items(), key=lambda kv: kv[1]):
                old = cur[lid]
                rec = dict(old, rev=old.get('rev', 1) + 1, at=now, subject=subject, subject_backfilled_at=now)
                _append(rec, path)
        updated = sorted(planned.values())
        ambiguous = sorted(lid for lid, r in cur.items()
                           if not norm_subject(r.get('subject') or '') and lid not in updated)
        if ambiguous:
            shown = ', '.join(ambiguous)
            log(f'warning: {len(ambiguous)} lesson(s) keep category-only matching (no unambiguous subject; '
                f'backfill them explicitly if needed): {shown}')
        return {'updated': updated, 'unchanged': unchanged, 'unknown': unknown, 'ambiguous': ambiguous}
    finally:
        lk.close()


def fix(lesson_id, fix_text, prevention=None, path=None, *, root_cause=None):
    lk = _locked(path)
    try:
        cur = load(path)
        if lesson_id not in cur:
            raise KeyError(lesson_id)
        old = cur[lesson_id]
        rec = dict(old, rev=old.get('rev', 1) + 1, at=iso(), status='fixed', fix=fix_text, fixed_at=iso(),
                   prevention=prevention or old.get('prevention', ''))
        if root_cause is not None:
            rec['root_cause'] = root_cause
        _append(rec, path)
        return rec
    finally:
        lk.close()


def _notify_default(title, lines):
    """Default notifier: print to stderr. Replace via add(..., notifier=fn) to page a human or a chat channel."""
    print('\n'.join([f'ALERT: {title}'] + [f'  - {l}' for l in lines]), file=sys.stderr)


def stats(cur):
    c = collections.Counter(); o = collections.Counter()
    for r in cur.values():
        c[r['category']] += r.get('recurrence', 1); o[r['status']] += 1
    return {'lessons': len(cur), 'by_status': dict(o), 'occurrences_by_category': dict(c.most_common()),
            'regressed': [r['id'] for r in cur.values() if r.get('recurrence_after_fix')]}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sp = ap.add_subparsers(dest='cmd', required=True)
    a_add = sp.add_parser('add')
    for k in ('bot', 'ref', 'category'):
        a_add.add_argument('--' + k, required=True)
    a_add.add_argument('--what', default=''); a_add.add_argument('--cause', default='')
    a_add.add_argument('--fix', default=''); a_add.add_argument('--prevention', default='')
    a_add.add_argument('--subject', default='', help='optional subject; with category, this is the dedupe key')
    a_add.add_argument('--status', default='open', choices=['open', 'fixed'])
    a_bf = sp.add_parser('backfill-subjects'); a_bf.add_argument('--mapping', required=True)
    a_bf.add_argument('--dry-run', action='store_true'); a_bf.add_argument('--log', default='')
    a_ls = sp.add_parser('list'); a_ls.add_argument('--status'); a_ls.add_argument('--category'); a_ls.add_argument('--json', action='store_true')
    a_fx = sp.add_parser('fix'); a_fx.add_argument('id'); a_fx.add_argument('--fix', required=True); a_fx.add_argument('--prevention')
    a_fx.add_argument('--cause', help='update the root cause on this lesson ID')
    a_st = sp.add_parser('stats'); a_st.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    if a.cmd == 'add':
        rec, ev = add(a.category, bot=a.bot, ref=a.ref, what=a.what, root_cause=a.cause, fix=a.fix,
                      prevention=a.prevention, status=a.status, subject=a.subject)
        print(f'{ev} {rec["id"]} {rec["category"]} subject={rec.get("subject") or "-"} '
              f'recurrence={rec["recurrence"]} status={rec["status"]}')
    elif a.cmd == 'backfill-subjects':
        mapping = json.load(open(a.mapping))
        if not isinstance(mapping, dict):
            raise SystemExit('mapping must be a JSON object of {lesson_id: subject}')
        fh = open(a.log, 'a') if a.log else None
        try:
            def _log(msg):
                print(msg)
                if fh:
                    fh.write(msg + '\n'); fh.flush()
            summary = backfill_subjects(mapping, dry_run=a.dry_run, log=_log)
        finally:
            if fh:
                fh.close()
        print(json.dumps(dict(summary, dry_run=a.dry_run), indent=1))
    elif a.cmd == 'list':
        rs = [r for r in sorted(load().values(), key=lambda r: r['id'])
              if (not a.status or r['status'] == a.status) and (not a.category or r['category'] == a.category)]
        if a.json:
            print(json.dumps(rs, indent=1, ensure_ascii=False))
        for r in [] if a.json else rs:
            print(f'{r["id"]} [{r["status"]}] {r["category"]} x{r.get("recurrence", 1)} last {r.get("ref")} — {(r.get("what") or "")[:100]}')
    elif a.cmd == 'fix':
        r = fix(a.id, a.fix, a.prevention, root_cause=a.cause); print(f'fixed {r["id"]} {r["category"]}')
    elif a.cmd == 'stats':
        s = stats(load())
        print(json.dumps(s, indent=1) if a.json else '\n'.join(f'{k}: {v}' for k, v in s.items()))
    return 0


if __name__ == '__main__':
    sys.exit(main())
