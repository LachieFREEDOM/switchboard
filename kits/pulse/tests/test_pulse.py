import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import pulse  # noqa: E402

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)  # a Thursday


def write_config(tmp_path, items, **extra):
    cfg = dict(timezone='UTC', items=items, notifiers=[{'type': 'stdout'}], dedupe_hours=4)
    cfg.update(extra)
    path = tmp_path / 'pulse.json'
    path.write_text(json.dumps(cfg))
    return pulse.load_config(path)


def receipt(cfg, item, when, ok=True):
    pulse.append_receipt(cfg['receipts'], item, ok, now=when)


class Recorder:
    """A notifier that records every call and returns a configurable result."""

    def __init__(self, result=True):
        self.calls, self.result = [], result

    def __call__(self, title, flags):
        self.calls.append((title, [f['key'] for f in flags]))
        return self.result


# ---- overdue and missing detection
def test_interval_item_is_missing_without_receipt_and_fine_with_a_recent_one(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'sync', 'every': '1h'}])
    (flag,) = pulse.evaluate(cfg, [], NOW)
    assert (flag['name'], flag['status']) == ('sync', 'missing')
    receipt(cfg, 'sync', NOW - timedelta(minutes=50))
    assert pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']), NOW) == []


def test_interval_item_is_overdue_once_grace_has_passed(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'sync', 'every': '1h'}], grace_minutes=30)
    receipt(cfg, 'sync', NOW - timedelta(minutes=85))
    assert pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']), NOW) == []  # inside 1h + 30m grace
    receipt(cfg, 'other', NOW)
    (flag,) = pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']), NOW + timedelta(minutes=10))
    assert flag['status'] == 'overdue' and 'last success' in flag['text']


def test_daily_item_judges_the_previous_slot_while_the_current_one_is_in_grace(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'backup', 'daily': '02:00'}], grace_minutes=30)
    receipt(cfg, 'backup', datetime(2026, 12, 10, 2, 5, tzinfo=timezone.utc))
    assert pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']), NOW) == []
    # the next day at 02:10 the new slot is still in grace: yesterday's receipt keeps it green
    assert pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']),
                          datetime(2026, 12, 11, 2, 10, tzinfo=timezone.utc)) == []
    (flag,) = pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']),
                             datetime(2026, 12, 11, 2, 40, tzinfo=timezone.utc))
    assert flag['status'] == 'missing' and flag['since'] == '2026-12-11T02:00+00:00'


def test_weekly_item_and_per_item_grace(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'report', 'weekly': 'mon 09:00', 'grace_minutes': 120}])
    monday = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
    assert pulse.evaluate(cfg, [], monday + timedelta(minutes=119))[0]['since'] == '2026-11-30T09:00+00:00'
    assert pulse.evaluate(cfg, [], monday + timedelta(minutes=121))[0]['since'] == '2026-12-07T09:00+00:00'
    receipt(cfg, 'report', monday + timedelta(hours=1))
    assert pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']), NOW) == []


def test_promise_is_overdue_after_due_plus_grace_until_a_successful_receipt(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'ship', 'due': '2026-12-10T11:00', 'owner': 'ann'}], grace_minutes=30)
    assert pulse.evaluate(cfg, [], datetime(2026, 12, 10, 11, 20, tzinfo=timezone.utc)) == []
    (flag,) = pulse.evaluate(cfg, [], NOW)
    assert (flag['status'], flag['owner']) == ('overdue', 'ann')
    receipt(cfg, 'ship', NOW + timedelta(hours=1))  # late is still done
    assert pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']), NOW + timedelta(days=1)) == []


# ---- receipt matching
def test_only_a_successful_receipt_for_the_same_item_counts(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'backup', 'daily': '02:00'}])
    receipt(cfg, 'backup', NOW - timedelta(hours=1), ok=False)
    receipt(cfg, 'other-job', NOW - timedelta(hours=1), ok=True)
    (flag,) = pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']), NOW)
    assert flag['status'] == 'failed' and 'only failed receipts' in flag['text']
    receipt(cfg, 'backup', NOW - timedelta(minutes=30), ok=True)
    assert pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']), NOW) == []


def test_torn_or_malformed_receipt_rows_are_ignored(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'backup', 'daily': '02:00'}])
    cfg['receipts'].parent.mkdir(parents=True)
    cfg['receipts'].write_text('{"item": "backup", "ok": true}\n{not json\n'
                               '{"item": "backup", "ok": true, "ts": "yesterday"}\n'
                               '{"item": "backup", "ok": true, "ts": "2026-12-10T03:00:00+00:00"}\n')
    assert pulse.evaluate(cfg, pulse.read_receipts(cfg['receipts']), NOW) == []


def test_receipt_from_result_file_uses_the_status_contract(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'backup', 'daily': '02:00'}])
    result = tmp_path / 'RESULT.md'
    result.write_text('did things\n\nSB-STATUS: COMPLETE — 3 files synced\n')
    assert pulse.main(['receipt', 'backup', '--config', str(tmp_path / 'pulse.json'),
                       '--from-result', str(result)]) == 0
    result.write_text('SB-STATUS: BLOCKED — no access\n')
    pulse.main(['receipt', 'backup', '--config', str(tmp_path / 'pulse.json'), '--from-result', str(result)])
    result.write_text('all done, trust me\n')
    pulse.main(['receipt', 'backup', '--config', str(tmp_path / 'pulse.json'), '--from-result', str(result)])
    rows = pulse.read_receipts(cfg['receipts'])
    assert [(r['ok'], r['note']) for r in rows] == [(True, 'COMPLETE: 3 files synced'),
                                                   (False, 'BLOCKED: no access'),
                                                   (False, 'NO STATUS LINE:')]


# ---- dedupe window
def test_a_flag_is_relayed_once_per_dedupe_window_and_again_after_it(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'backup', 'daily': '02:00'}], dedupe_hours=4)
    rec = Recorder()
    first = pulse.run(cfg, now=NOW, notifiers=[rec])
    assert (first['flagged'], first['relayed'], first['suppressed']) == (1, 1, 0)
    again = pulse.run(cfg, now=NOW + timedelta(hours=3, minutes=59), notifiers=[rec])
    assert (again['flagged'], again['relayed'], again['suppressed']) == (1, 0, 1)
    later = pulse.run(cfg, now=NOW + timedelta(hours=4), notifiers=[rec])
    assert (later['relayed'], later['suppressed']) == (1, 0)
    assert len(rec.calls) == 2


def test_resolved_item_forgets_its_dedupe_entry_so_a_new_failure_alerts_at_once(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'sync', 'every': '1h'}])
    rec = Recorder()
    pulse.run(cfg, now=NOW, notifiers=[rec])
    receipt(cfg, 'sync', NOW + timedelta(minutes=5))
    assert pulse.run(cfg, now=NOW + timedelta(minutes=10), notifiers=[rec])['flagged'] == 0
    assert pulse.load_state(cfg['state'])['sent'] == {}
    assert pulse.run(cfg, now=NOW + timedelta(hours=2), notifiers=[rec])['relayed'] == 1


# ---- notifiers
def test_every_notifier_is_called_with_fresh_flags_and_a_failure_is_retried_next_run(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'backup', 'daily': '02:00'}, {'name': 'sync', 'every': '1h'}])
    good, bad = Recorder(True), Recorder(False)
    summary = pulse.run(cfg, now=NOW, notifiers=[good, bad])
    assert summary['delivery'] == 'failed' and summary['relayed'] == 0
    assert good.calls == [('Pulse: 2 item(s) overdue or missing', ['backup:missing', 'sync:missing'])]
    assert bad.calls == good.calls
    bad.result = True
    retry = pulse.run(cfg, now=NOW + timedelta(minutes=5), notifiers=[good, bad])
    assert (retry['delivery'], retry['relayed']) == ('ok', 2)
    assert pulse.status_line(summary).startswith('SB-STATUS: FAILED')
    assert pulse.status_line(retry) == 'SB-STATUS: PARTIAL — 2 item(s) overdue or missing'


def test_stdout_notifier_prints_each_flag_and_webhook_posts_json(tmp_path, capsys, monkeypatch):
    cfg = write_config(tmp_path, [{'name': 'backup', 'daily': '02:00', 'owner': 'ops'}])
    flags = pulse.evaluate(cfg, [], NOW)
    assert pulse.stdout_notifier({'type': 'stdout'})('Pulse: 1 item(s)', flags) is True
    out = capsys.readouterr().out
    assert 'Pulse: 1 item(s)' in out and '[missing] backup (ops)' in out

    posted = {}

    class FakeResponse:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout):
        posted.update(url=req.full_url, body=json.loads(req.data), timeout=timeout)
        return FakeResponse()

    monkeypatch.setattr(pulse.urllib.request, 'urlopen', fake_urlopen)
    send = pulse.webhook_notifier({'type': 'webhook', 'url': 'https://hooks.example.com/pulse', 'timeout': 3})
    assert send('Pulse: 1 item(s)', flags) is True
    assert posted['url'] == 'https://hooks.example.com/pulse' and posted['timeout'] == 3
    assert posted['body']['items'][0]['key'] == 'backup:missing'


def test_disabled_notifiers_are_skipped_and_dry_run_touches_nothing(tmp_path):
    cfg = write_config(tmp_path, [{'name': 'backup', 'daily': '02:00'}],
                       notifiers=[{'type': 'stdout', 'enabled': False}, {'type': 'webhook', 'url': 'x', 'enabled': False}])
    assert pulse.build_notifiers(cfg) == []
    summary = pulse.run(cfg, now=NOW, dry_run=True)
    assert summary['flagged'] == 1 and summary['delivery'] == 'none'
    assert not cfg['state'].exists()


def test_cli_check_exit_codes_and_sb_status_line(tmp_path, capsys):
    write_config(tmp_path, [{'name': 'backup', 'daily': '02:00'}])
    config = str(tmp_path / 'pulse.json')
    assert pulse.main(['check', '--config', config, '--now', '2026-12-10T12:00', '--sb-status']) == 1
    out = capsys.readouterr().out
    assert 'flagged=1 relayed=1 suppressed=0 delivery=ok' in out
    assert out.rstrip().splitlines()[-1] == 'SB-STATUS: PARTIAL — 1 item(s) overdue or missing'
    assert pulse.main(['receipt', 'backup', '--config', config]) == 0
    assert pulse.main(['check', '--config', config, '--sb-status']) == 0
    assert capsys.readouterr().out.rstrip().endswith(
        'SB-STATUS: COMPLETE — every declared item has a current successful receipt')


def test_unknown_item_and_duplicate_names_are_rejected(tmp_path):
    write_config(tmp_path, [{'name': 'backup', 'daily': '02:00'}])
    with pytest.raises(SystemExit):
        pulse.main(['receipt', 'nope', '--config', str(tmp_path / 'pulse.json')])
    with pytest.raises(ValueError):
        write_config(tmp_path, [{'name': 'a', 'every': '1h'}, {'name': 'a', 'every': '2h'}])
