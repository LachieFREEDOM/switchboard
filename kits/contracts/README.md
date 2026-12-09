# contracts

Three small contracts that keep an agent fleet honest. Standard library only, no AI in the loop, append-only files you
can read with `cat`.

Author: **Lachie James** · [cyberfreedom.org](https://cyberfreedom.org) · License: MIT

These are cleaned copies of the contracts I run for my own agent fleet, built to sit next to the
[switchboard](https://github.com/LachieFREEDOM/switchboard) job router. Private configuration, live data and the
connectors to my own tools are not included.

## The three contracts

| Contract | Rule | Module |
| --- | --- | --- |
| Status | Every task ends with one line: `STATUS: COMPLETE`, `PARTIAL`, `BLOCKED` or `FAILED`. A missing line counts as not done. | `contracts/status.py` |
| Lessons | Every problem gets an entry with cause, fix and prevention. If a lesson marked fixed happens again, the repeat is its own alert. | `contracts/lessons.py` |
| Promises | Every "I'll do X by Y" is written down the moment it is said, with an owner and a due time, and closed with evidence. | `contracts/promises.py` |

## Why

Agents say "done" when they have not done it, forget what they promised, and repeat last month's mistake. Prompts do
not fix that. A file format and three commands do: the record is written before anything else happens, it can only be
appended to, and the check that something was actually finished is a script, not a model's opinion.

## Quickstart

Requires Python 3.9+ on Linux or macOS (uses `fcntl` file locks). Nothing to install.

```sh
cd kits/contracts

# Status: exit 0 only for COMPLETE; a result with no status line exits 1 ("unverified")
echo "STATUS: PARTIAL - 3 of 5 files done" | python3 -m contracts.status -
echo "SB-STATUS: COMPLETE - all tests pass" | python3 -m contracts.status -

# Lessons: store defaults to ./state/lessons.jsonl (override with LESSONS_STORE)
python3 -m contracts.lessons add --bot builder --ref job-12 --category timeout --what "ran out of wall time"
python3 -m contracts.lessons fix L-0001 --fix "raised the limit" --prevention "alert at 80% of the limit"
python3 -m contracts.lessons add --bot builder --ref job-19 --category timeout --what "again"   # reopens L-0001 and alerts
python3 -m contracts.lessons stats

# Promises: ledger defaults to ./state/promises.jsonl (override with PROMISES_LEDGER, timezone with PROMISES_TZ)
ID=$(python3 -m contracts.promises add --owner ann --what "ship the report" --due 2026-12-10T17:00 | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
python3 -m contracts.promises list --overdue
python3 -m contracts.promises done "$ID" --evidence "report.pdf"
```

### Lessons details

- A lesson is keyed by `category` plus an optional `subject`, so unrelated problems in one category stay separate.
- Every change appends the full record again with `rev+1`. Nothing is rewritten or deleted.
- A recurrence on a lesson marked `fixed` reopens it and calls the notifier. The default notifier prints to stderr;
  pass `notifier=fn(title, lines)` to `lessons.add` to page a person or a chat channel.

### Promises details

- The id is a hash of owner, text and due time, so repeating an `add` never duplicates.
- `redate` moves a due time but must carry a note saying why the new date is realistic, and keeps the old one.
- Optional tracker hook: set `PROMISES_FILER` to an executable and it is called as `add <id> <owner> <due> <what> <ref>`
  and `done <id> <tracker-ref-json>`; its JSON output is stored on the ledger row. The ledger line is written first, so
  a tracker outage cannot lose a promise. Leave it unset for a ledger-only setup.

## With the switchboard's SB-STATUS contract

The [switchboard](../../README.md) job router ends every job with `SB-STATUS: COMPLETE | PARTIAL | BLOCKED | FAILED —
reason` and maps it to `done`, `blocked`, `failed` or `unverified`. `contracts/status.py` is that contract with the
prefix made optional: it reads `STATUS:` and `SB-STATUS:` lines alike, the last line wins, only `COMPLETE` is success,
and no line at all is `unverified`, never `ok`. So a switchboard `RESULT.md` can be checked outside the router with
`python3 -m contracts.status RESULT.md`, and anything that produces a plain `STATUS:` line can be handed to the router
unchanged.

The other two contracts are where the router's non-complete verdicts go. The switchboard's `reliability.notify_cmd`
hook fires for every `blocked`, `failed` or `unverified` job with a root-cause category; point it at a script that calls
`contracts.lessons add --category <that category>` and the same failure is counted against one lesson instead of being
re-diagnosed. A `PARTIAL` result that says "will finish X by Y" is a promise: write it with `contracts.promises add` the
moment it is said, and the [pulse kit](../pulse/README.md) can flag it when Y passes without a receipt.

## Tests

```sh
python3 -m pytest -q kits/contracts/tests        # from the switchboard checkout
```

## What is not included

My live lessons register, promise ledger and the connectors that mirror them into my own tools. Those are private; the
formats are fully described above.
