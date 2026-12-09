import json
import os
import sys
import importlib
import tempfile
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('LESSONS_STORE', str(tmp_path / 'lessons.jsonl'))
    monkeypatch.setenv('PROMISES_LEDGER', str(tmp_path / 'promises.jsonl'))
    monkeypatch.setenv('PROMISES_TZ', 'Australia/Melbourne')
    monkeypatch.delenv('PROMISES_FILER', raising=False)
    from contracts import lessons, promises, status
    importlib.reload(lessons); importlib.reload(promises)
    return lessons, promises, status, tmp_path


# ---- status contract
def test_status_parse_and_missing_is_not_done(env):
    _, _, status, _ = env
    assert status.verdict('work\nSTATUS: COMPLETE - all good') == ('ok', 'COMPLETE', 'all good')
    assert status.verdict('STATUS: PARTIAL - half')[0] == 'not_ok'
    assert status.verdict('I did it, trust me')[0] == 'unverified'
    assert status.parse('STATUS: FAILED - x\nSTATUS: COMPLETE - y') == ('COMPLETE', 'y')


def test_status_reads_switchboard_sb_status_line(env):
    _, _, status, _ = env
    assert status.verdict('done\nSB-STATUS: COMPLETE \u2014 tests pass') == ('ok', 'COMPLETE', 'tests pass')
    assert status.verdict('SB-STATUS: BLOCKED \u2014 could not write x')[:2] == ('not_ok', 'BLOCKED')


def test_status_cli_exit_codes(env, tmp_path):
    _, _, status, _ = env
    f = tmp_path / 'r.md'
    f.write_text('STATUS: BLOCKED - no access')
    assert status.main([str(f)]) == 1
    f.write_text('STATUS: COMPLETE - ok')
    assert status.main([str(f)]) == 0


# ---- lessons
def test_lesson_create_bump_fix_regress(env):
    lessons, _, _, _ = env
    alerts = []
    notify = lambda title, lines: alerts.append((title, lines))
    rec, ev = lessons.add('timeout', bot='a', ref='job-1', what='ran out of time', notifier=notify)
    assert ev == 'created' and rec['id'] == 'L-0001'
    _, ev = lessons.add('timeout', bot='a', ref='job-1', notifier=notify)
    assert ev == 'duplicate'
    rec, ev = lessons.add('timeout', bot='a', ref='job-2', notifier=notify)
    assert ev == 'bumped' and rec['recurrence'] == 2
    lessons.fix('L-0001', 'raised the limit', 'alert at 80%')
    assert alerts == []
    rec, ev = lessons.add('timeout', bot='a', ref='job-3', what='again', notifier=notify)
    assert ev == 'regressed' and rec['status'] == 'open' and rec['recurrence_after_fix'] == 1
    assert len(alerts) == 1 and 'did not hold' in alerts[0][0]


def test_lesson_subjects_are_separate_keys(env):
    lessons, _, _, _ = env
    n = lambda *_: None
    a, _ = lessons.add('quota', bot='x', ref='r1', subject='Provider  A', notifier=n)
    b, _ = lessons.add('quota', bot='x', ref='r2', subject='provider b', notifier=n)
    assert a['id'] != b['id']
    c, ev = lessons.add('quota', bot='x', ref='r3', subject='provider a', notifier=n)
    assert c['id'] == a['id'] and ev == 'bumped'


def test_lesson_store_is_append_only(env):
    lessons, _, _, tmp = env
    lessons.add('c', bot='x', ref='r1', notifier=lambda *_: None)
    lessons.fix('L-0001', 'fixed')
    lines = (tmp / 'lessons.jsonl').read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])['rev'] == 1 and json.loads(lines[1])['rev'] == 2


def test_lesson_requires_category_and_ref(env):
    lessons, _, _, _ = env
    with pytest.raises(ValueError):
        lessons.add('', bot='x', ref='r')
    with pytest.raises(ValueError):
        lessons.add('c', bot='x', ref='')


# ---- promises
def test_promise_add_is_idempotent_and_done(env):
    _, promises, _, _ = env
    a = promises.add('Ann', 'ship the report', '2026-12-10T17:00')
    b = promises.add('ann', 'ship the report', '2026-12-10T17:00')
    assert a['id'] == b['id'] and len(promises.read()) == 1
    row = promises.done(a['id'], evidence='report.pdf')
    assert row['done'] and row['evidence'] == 'report.pdf'


def test_promise_owner_scope_and_unknown(env):
    _, promises, _, _ = env
    p = promises.add('ann', 'x', '2026-12-10T17:00')
    with pytest.raises(ValueError):
        promises.done(p['id'], owner_scope='bob')
    with pytest.raises(ValueError):
        promises.done('nope')


def test_promise_redate_needs_note_and_keeps_history(env):
    _, promises, _, _ = env
    p = promises.add('ann', 'x', '2026-12-10T17:00')
    with pytest.raises(ValueError):
        promises.redate(p['id'], '2026-12-12T09:00', '  ')
    r = promises.redate(p['id'], '2026-12-12T09:00', 'waiting on parts', by='ann')
    assert r['redated']['old'].startswith('2026-12-10T17:00') and r['due'].startswith('2026-12-12T09:00')


def test_promise_overdue(env):
    _, promises, _, _ = env
    from datetime import datetime
    promises.add('ann', 'old', '2020-01-01T00:00')
    promises.add('ann', 'future', '2999-01-01T00:00')
    late = promises.overdue(promises.read(), datetime.now(promises.TZ))
    assert [r['what'] for r in late] == ['old']


def test_promise_filer_hook_called_and_ledger_survives_failure(env, tmp_path, monkeypatch):
    _, promises, _, _ = env
    log = tmp_path / 'calls.log'
    filer = tmp_path / 'filer.sh'
    filer.write_text(f'#!/bin/sh\necho "$@" >> {log}\necho \'{{"ticket": 7}}\'\n')
    filer.chmod(0o755)
    monkeypatch.setenv('PROMISES_FILER', str(filer))
    p = promises.add('ann', 'x', '2026-12-10T17:00')
    assert p['tracker'] == {'ticket': 7}
    promises.done(p['id'])
    assert log.read_text().splitlines()[0].startswith('add ') and log.read_text().splitlines()[1].startswith('done ')
    bad = tmp_path / 'bad.sh'
    bad.write_text('#!/bin/sh\nexit 1\n'); bad.chmod(0o755)
    monkeypatch.setenv('PROMISES_FILER', str(bad))
    with pytest.raises(Exception):
        promises.add('ann', 'y', '2026-12-11T17:00')
    assert any(r['what'] == 'y' for r in promises.read())  # durable before the tracker call
