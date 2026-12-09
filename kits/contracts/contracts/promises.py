#!/usr/bin/env python3
"""Promises ledger: append-only record of every "I'll do X by Y" an agent or human makes. No AI.

Naive due times mean the timezone in PROMISES_TZ (default UTC). The ledger event is durable before any optional
tracker call is made, so a tracker outage cannot lose a promise. Retry a filing by repeating `add` or `done`.

Store: state/promises.jsonl (override with PROMISES_LEDGER). Each line is an event; the last values per id win.
Optional tracker hook: set PROMISES_FILER to an executable. It is called as
  $PROMISES_FILER add  <id> <owner> <due> <what> <ref>   -> prints a JSON object (your tracker reference)
  $PROMISES_FILER done <id> <tracker-ref-json>
and its JSON output is stored on the ledger row. Leave it unset for a ledger-only setup.

  promises.py add --owner NAME --what "..." --due 2026-12-10T17:00 [--ref REF]
  promises.py done ID [--evidence "what proves it"] [--owner-scope NAME]
  promises.py redate ID --due DATETIME --note "why the new date is realistic" [--by NAME]
  promises.py list [--overdue]
"""
import argparse
import fcntl
import hashlib
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

LEDGER = Path(os.environ.get('PROMISES_LEDGER', 'state/promises.jsonl'))
TZ = ZoneInfo(os.environ.get('PROMISES_TZ', 'UTC'))


def timestamp(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, TZ)
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return dt.replace(tzinfo=TZ) if dt.tzinfo is None else dt.astimezone(TZ)


def read(ledger=None):
    ledger = ledger or LEDGER
    rows = {}
    if not Path(ledger).exists():
        return []
    with open(ledger) as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            rows.setdefault(event['id'], {}).update(event)
    return list(rows.values())


def append(ledger, row):
    Path(ledger).parent.mkdir(parents=True, exist_ok=True)
    with open(ledger, 'a') as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def lock(ledger):
    Path(ledger).parent.mkdir(parents=True, exist_ok=True)
    stream = open(str(ledger) + '.lock', 'a')
    fcntl.flock(stream, fcntl.LOCK_EX)
    return stream


def _filer(*args):
    """Call the optional tracker hook. Returns parsed JSON, or None when no hook is configured."""
    filer = os.environ.get('PROMISES_FILER')
    if not filer:
        return None
    out = subprocess.run([filer, *map(str, args)], check=True, capture_output=True, text=True, timeout=90).stdout
    return json.loads(out) if out.strip() else {}


def add(owner, what, due, ref=None, ledger=None, *, local_only=False):
    ledger = ledger or LEDGER
    what = what.strip()
    if not owner.strip() or not what:
        raise ValueError('owner and what must be nonempty')
    due = timestamp(due).isoformat()
    # The id is a hash of owner+what+due, so repeating the same add is idempotent.
    pid = hashlib.sha256(json.dumps([owner.strip().casefold(), what, due]).encode()).hexdigest()[:20]
    with lock(ledger):
        row = next((r for r in read(ledger) if r['id'] == pid), None)
        if row is None:
            row = dict(id=pid, owner=owner, what=what, due=due, ref=ref, done=False,
                       created=datetime.now(TZ).isoformat())
            append(ledger, row)
        if not local_only and not row.get('tracker'):
            filed = _filer('add', pid, row['owner'], row['due'], row['what'], row.get('ref') or '')
            if filed is not None:
                append(ledger, dict(id=pid, tracker=filed))
                row['tracker'] = filed
        return row


def done(pid, ledger=None, local_only=False, *, evidence=None, owner_scope=None):
    ledger = ledger or LEDGER
    with lock(ledger):
        row = next((r for r in read(ledger) if r['id'] == pid), None)
        if row is None:
            raise ValueError(f'Unknown promise: {pid}')
        if owner_scope and row.get('owner', '').casefold() != owner_scope.casefold():
            raise ValueError(f'{pid} is outside owner scope {owner_scope}')
        if not row.get('done'):
            event = dict(id=pid, done=True, completed=datetime.now(TZ).isoformat())
            if evidence:
                event['evidence'] = evidence
            append(ledger, event)
            row.update(event)
        if not local_only and not row.get('tracker_done'):
            if _filer('done', pid, json.dumps(row.get('tracker') or {})) is not None:
                append(ledger, dict(id=pid, tracker_done=True))
                row['tracker_done'] = True
        return row


def redate(pid, due, note, ledger=None, by=None):
    """Append-only re-date: one event moves the due time, keeps the owner, records why."""
    ledger = ledger or LEDGER
    if not (note or '').strip():
        raise ValueError('redate needs a note (why the new date is realistic)')
    new = timestamp(due).isoformat()
    with lock(ledger):
        row = next((r for r in read(ledger) if r['id'] == pid), None)
        if row is None:
            raise ValueError(f'Unknown promise: {pid}')
        if row.get('done'):
            raise ValueError(f'{pid} is already done')
        event = dict(id=pid, due=new, redated=dict(old=row['due'], at=datetime.now(TZ).isoformat(),
                                                    note=note.strip()[:300], by=by))
        append(ledger, event)
        return dict(row, **event)


def overdue(rows, now):
    return [r for r in rows if not r.get('done') and timestamp(r['due']) < now]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    sub = parser.add_subparsers(dest='command', required=True)
    a = sub.add_parser('add')
    for field in ('owner', 'what', 'due'):
        a.add_argument('--' + field, required=True)
    a.add_argument('--ref')
    a.add_argument('--local-only', action='store_true')
    d = sub.add_parser('done'); d.add_argument('id')
    d.add_argument('--local-only', action='store_true')
    d.add_argument('--owner-scope')
    d.add_argument('--evidence')
    rd = sub.add_parser('redate'); rd.add_argument('id'); rd.add_argument('--due', required=True)
    rd.add_argument('--note', required=True); rd.add_argument('--by')
    ls = sub.add_parser('list'); ls.add_argument('--overdue', action='store_true')
    args = parser.parse_args(argv)
    if args.command == 'add':
        print(json.dumps(add(args.owner, args.what, args.due, args.ref, local_only=args.local_only)))
    elif args.command == 'done':
        print(json.dumps(done(args.id, local_only=args.local_only, evidence=args.evidence, owner_scope=args.owner_scope)))
    elif args.command == 'redate':
        print(json.dumps(redate(args.id, args.due, args.note, by=args.by)))
    else:
        rows = read()
        print(json.dumps(overdue(rows, datetime.now(TZ)) if args.overdue else rows, indent=2))


if __name__ == '__main__':
    main()
