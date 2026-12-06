import json
from pathlib import Path

import pytest

from sb import delivery
from sb.core import Store


def staged(tmp_path):
    store = Store(str(tmp_path / 'sb'))
    target = tmp_path / 'target'
    target.mkdir()
    jid = store.submit('file', 'stage', extra={'write_contract': True, 'needs_apply': True,
                                              'apply_target': str(target)})
    work = Path(store.jdir(jid)) / 'work'
    policy = {'writable_roots': {'allowed_prefixes': [str(tmp_path)]}}
    return store, target, jid, work, policy


def manifest(work, path, before=None, root=None):
    actual = (root or work) / path
    row = dict(path=path, before=before, after=delivery.digest(actual))
    if root:
        row['root'] = str(root)
    (work / delivery.MANIFEST).write_text(json.dumps([row]))


def test_apply_backups_and_retains_original_result(tmp_path):
    store, target, jid, work, policy = staged(tmp_path)
    dest = target / 'output.txt'
    dest.write_text('original')
    (work / dest.name).write_text('patch')
    manifest(work, dest.name, delivery.digest(dest))
    status = store._finish(store.read(jid), 'done', 'SB-STATUS: COMPLETE — work verified')
    assert status == 'blocked'
    assert store.read(jid)['sb_status']['reason'] == 'needs apply'
    delivery.apply(store, jid, policy)
    delivery.apply(store, jid, policy)
    assert dest.read_text() == 'patch'
    assert dest.with_name(dest.name + delivery.BACKUP).read_text() == 'original'
    assert store.read(jid)['status'] == 'done'
    assert (work.parent / ('RESULT.md' + delivery.BACKUP)).is_file()


def test_conflict_does_not_write(tmp_path):
    store, target, jid, work, policy = staged(tmp_path)
    (work / 'new').write_text('patch')
    manifest(work, 'new')
    store._finish(store.read(jid), 'done', 'SB-STATUS: COMPLETE — staged')
    (target / 'new').write_text('concurrent')
    with pytest.raises(ValueError, match='target changed'):
        delivery.apply(store, jid, policy)
    assert (target / 'new').read_text() == 'concurrent'
    assert store.read(jid)['status'] == 'blocked'


def test_declared_root_requires_valid_file_evidence(tmp_path):
    _, target, _, work, _ = staged(tmp_path)
    meta = {'write_contract': True, 'writable_roots': [str(target)]}
    assert delivery.finish(work, meta, 'done', 'SB-STATUS: COMPLETE — claimed')[0] == 'blocked'
    (target / 'delivered').write_text('evidence')
    manifest(work, 'delivered', root=target)
    assert delivery.finish(work, meta, 'done', 'SB-STATUS: COMPLETE — verified')[0] == 'done'


def test_staged_symlink_and_parent_paths_are_refused(tmp_path):
    _, target, _, work, _ = staged(tmp_path)
    (target / 'safe').write_text('target')
    (work / 'redirect').symlink_to(target / 'safe')
    manifest(work, 'redirect')
    assert not delivery.require_evidence(work, {'needs_apply': True})
    with pytest.raises(ValueError, match='invalid deliverable path'):
        delivery.entry_path(work, '../redirect')
