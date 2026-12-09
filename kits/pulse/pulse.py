#!/usr/bin/env python3
"""Pulse: a heartbeat for declared schedules and promises. Standard library only, no AI in the loop.

You declare what should happen (a job every hour, a backup daily at 02:00, a report weekly on Monday, a promise due
on a date). Whatever does the work appends a receipt when it finishes. Pulse checks each item for a successful
receipt in its current window, flags the overdue or missing ones, and relays each flag once per dedupe window
(default 4 hours) through pluggable notifiers.

  pulse.py check   [--config pulse.json] [--dry-run] [--now ISO] [--sb-status]
  pulse.py receipt ITEM [--config pulse.json] [--fail] [--note TEXT] [--from-result RESULT.md]

Exit codes for `check`: 0 nothing flagged, 1 items flagged, 2 a notifier failed (those flags are retried next run).
"""
import argparse
import contextlib
import fcntl
import json
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

WEEKDAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
UNITS = {'m': 'minutes', 'h': 'hours', 'd': 'days'}
# Same contract as the switchboard's completion line: the LAST status line wins, only COMPLETE is success.
STATUS_RE = re.compile(r'^[\s>*_`#-]*(?:SB-)?STATUS:?[\s*_`]*(COMPLETE|PARTIAL|BLOCKED|FAILED)\b[\s*_`]*'
                       r'(?:[-:—–]+\s*)?(.*)$', re.I | re.M)


# ---- config and files
def load_config(path):
    """Read the config and resolve its file paths relative to the config file."""
    path = Path(path)
    cfg = json.loads(path.read_text())
    base = path.resolve().parent
    cfg['tz'] = ZoneInfo(cfg.get('timezone', 'UTC'))
    for key, default in (('receipts', 'state/receipts.jsonl'), ('state', 'state/pulse_state.json')):
        cfg[key] = base / cfg.get(key, default)
    cfg.setdefault('grace_minutes', 30)
    cfg.setdefault('dedupe_hours', 4)
    cfg.setdefault('items', [])
    cfg.setdefault('notifiers', [{'type': 'stdout'}])
    names = [i['name'] for i in cfg['items']]
    if len(names) != len(set(names)):
        raise ValueError('item names must be unique')
    return cfg


def timestamp(value, tz=timezone.utc):
    """ISO string or epoch seconds to an aware datetime. Naive strings are read in `tz`."""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    t = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return t if t.tzinfo else t.replace(tzinfo=tz)


def read_receipts(path):
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue  # a torn or hand-edited line must not stop the heartbeat
    return rows


def append_receipt(path, item, ok, note='', now=None):
    """One JSON line per finished run. Append-only and locked, so concurrent writers never interleave."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dict(item=item, ts=(now or datetime.now(timezone.utc)).isoformat(timespec='seconds'), ok=bool(ok),
               note=note)
    with path.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(row) + '\n')
    return row


def load_state(path):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else {}


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(state, indent=2) + '\n')
    temp.replace(path)


@contextlib.contextmanager
def state_lock(path):
    """One check at a time; a second run exits instead of queueing behind the first."""
    lock = Path(str(path) + '.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


# ---- windows: when should the latest successful receipt have arrived?
def duration(text):
    m = re.fullmatch(r'(\d+)\s*([mhd])', str(text).strip().lower())
    if not m:
        raise ValueError(f'bad duration {text!r}; use e.g. 15m, 1h, 1d')
    return timedelta(**{UNITS[m.group(2)]: int(m.group(1))})


def last_slot(item, now, tz):
    """The most recent moment the item was due, at or before `now`. None for an interval item with no anchor."""
    local = now.astimezone(tz)
    if 'due' in item:
        return timestamp(item['due'], tz)
    if 'daily' in item:
        hh, mm = map(int, item['daily'].split(':'))
        slot = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return slot if slot <= local else slot - timedelta(days=1)
    if 'weekly' in item:
        day, clock = item['weekly'].lower().split()
        hh, mm = map(int, clock.split(':'))
        slot = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        slot -= timedelta(days=(local.weekday() - WEEKDAYS.index(day[:3])) % 7)
        return slot if slot <= local else slot - timedelta(days=7)
    if 'every' in item:
        return now - duration(item['every'])
    raise ValueError(f"item {item.get('name')!r} needs one of: every, daily, weekly, due")


def check_item(item, receipts, now, tz, grace):
    """None when the item is fine, otherwise a flag dict. A receipt counts only if ok is true and it falls in the window."""
    slot = last_slot(item, now, tz)
    grace = timedelta(minutes=item.get('grace_minutes', grace))
    if 'due' not in item and 'every' not in item and now < slot + grace:
        slot = last_slot(item, slot - timedelta(seconds=1), tz)  # current run still has time; judge the previous slot
    good, bad = receipt_times(receipts, item['name'], tz)
    if 'due' in item:
        if good or now < slot + grace:
            return None
        return flag(item, 'overdue', slot, f"promise due {slot.isoformat(timespec='minutes')} has no successful receipt")
    if 'every' in item:
        since = slot - grace
        if any(t >= since for t in good):
            return None
        last = max(good, default=None)
        status = 'missing' if last is None else 'overdue'
        text = 'no successful receipt yet' if last is None else f"last success {last.isoformat(timespec='minutes')}"
        return flag(item, status, since, f"expected every {item['every']}; {text}")
    if any(t >= slot for t in good):
        return None
    failed = any(t >= slot for t in bad)
    return flag(item, 'failed' if failed else 'missing', slot,
                f"{'only failed receipts' if failed else 'no receipt'} since {slot.isoformat(timespec='minutes')}")


def receipt_times(receipts, name, tz):
    """(successful, failed) receipt times for one item. Rows with a bad or missing timestamp are ignored."""
    good, bad = [], []
    for r in receipts:
        if r.get('item') != name or r.get('ok') not in (True, False):
            continue
        try:
            t = timestamp(r['ts'], tz)
        except (KeyError, TypeError, ValueError):
            continue
        (good if r['ok'] else bad).append(t)
    return good, bad


def flag(item, status, since, text):
    return dict(key=f"{item['name']}:{status}", name=item['name'], status=status, owner=item.get('owner', ''),
                since=since.isoformat(timespec='minutes'), text=text)


def evaluate(cfg, receipts, now):
    return [f for f in (check_item(i, receipts, now, cfg['tz'], cfg['grace_minutes']) for i in cfg['items']) if f]


# ---- notifiers: callables (title, flags) -> bool. Register your own with @notifier('name').
NOTIFIERS = {}


def notifier(name):
    def register(factory):
        NOTIFIERS[name] = factory
        return factory
    return register


@notifier('stdout')
def stdout_notifier(spec):
    def send(title, flags):
        print(title)
        for f in flags:
            print(f"  [{f['status']}] {f['name']}{' (' + f['owner'] + ')' if f['owner'] else ''}: {f['text']}")
        return True
    return send


@notifier('webhook')
def webhook_notifier(spec):
    """POST {"title", "items"} as JSON. Only item metadata is sent, never receipt notes."""
    def send(title, flags):
        body = json.dumps(dict(title=title, items=flags)).encode()
        req = urllib.request.Request(spec['url'], data=body, headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=spec.get('timeout', 10)) as resp:
                return 200 <= resp.status < 300
        except OSError:
            return False
    return send


def build_notifiers(cfg):
    return [NOTIFIERS[s['type']](s) for s in cfg['notifiers'] if s.get('enabled', True)]


# ---- the heartbeat
def run(cfg, now=None, notifiers=None, dry_run=False):
    """Evaluate every item, relay new flags once per dedupe window, and return a summary dict."""
    now = now or datetime.now(timezone.utc)
    notifiers = build_notifiers(cfg) if notifiers is None else notifiers
    flags = evaluate(cfg, read_receipts(cfg['receipts']), now)
    state = load_state(cfg['state'])
    sent = state.get('sent', {})
    window = timedelta(hours=cfg['dedupe_hours']).total_seconds()
    fresh = [f for f in flags if now.timestamp() - sent.get(f['key'], 0) >= window]
    summary = dict(at=now.isoformat(timespec='seconds'), flagged=len(flags), relayed=0,
                   suppressed=len(flags) - len(fresh), delivery='none', flags=flags)
    if fresh and not dry_run:
        title = f'Pulse: {len(fresh)} item(s) overdue or missing'
        ok = all([send(title, fresh) for send in notifiers])  # call every notifier even if one fails
        summary['delivery'] = 'ok' if ok else 'failed'
        if ok:  # a failed delivery is retried next run instead of being swallowed by the window
            sent.update({f['key']: now.timestamp() for f in fresh})
            summary['relayed'] = len(fresh)
    open_keys = {f['key'] for f in flags}
    if not dry_run:  # a resolved item forgets its dedupe entry, so a new failure alerts at once
        save_state(cfg['state'], dict(sent={k: v for k, v in sent.items() if k in open_keys},
                                      last_check=summary['at']))
    return summary


def status_line(summary):
    if summary['delivery'] == 'failed':
        return 'SB-STATUS: FAILED — a notifier failed; flags will be retried'
    if summary['flagged']:
        return f"SB-STATUS: PARTIAL — {summary['flagged']} item(s) overdue or missing"
    return 'SB-STATUS: COMPLETE — every declared item has a current successful receipt'


def parse_status(text):
    found = list(STATUS_RE.finditer(text or ''))
    return (found[-1].group(1).upper(), found[-1].group(2).strip()) if found else (None, None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    chk = sub.add_parser('check', help='evaluate items and relay new flags')
    chk.add_argument('--dry-run', action='store_true', help='evaluate only: no notifiers, no state change')
    chk.add_argument('--now', help='evaluate as of this ISO time (testing)')
    chk.add_argument('--sb-status', action='store_true', help='end output with an SB-STATUS line')
    rec = sub.add_parser('receipt', help='record that an item ran')
    rec.add_argument('item')
    rec.add_argument('--fail', action='store_true')
    rec.add_argument('--note', default='')
    rec.add_argument('--from-result', type=Path, help='derive ok/note from the last (SB-)STATUS line in a result file')
    for p in (chk, rec):
        p.add_argument('--config', type=Path, default=Path('pulse.json'))
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if args.cmd == 'receipt':
        if args.item not in {i['name'] for i in cfg['items']}:
            parser.error(f'unknown item {args.item!r}')
        ok, note = not args.fail, args.note
        if args.from_result:
            label, reason = parse_status(args.from_result.read_text())
            ok, note = label == 'COMPLETE', f"{label or 'NO STATUS LINE'}: {reason or ''}".strip()
        print(json.dumps(append_receipt(cfg['receipts'], args.item, ok, note)))
        return 0
    now = timestamp(args.now, cfg['tz']) if args.now else None
    try:
        with state_lock(cfg['state']):
            summary = run(cfg, now=now, dry_run=args.dry_run)
    except BlockingIOError:
        print('Pulse: another check holds the lock; nothing done')
        return 0
    print(f"flagged={summary['flagged']} relayed={summary['relayed']} suppressed={summary['suppressed']} "
          f"delivery={summary['delivery']}")
    if args.sb_status:
        print(status_line(summary))
    return 2 if summary['delivery'] == 'failed' else int(bool(summary['flagged']))


if __name__ == '__main__':
    sys.exit(main())
