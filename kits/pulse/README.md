# pulse

A heartbeat for declared schedules and promises. You write down what should happen (a sync every hour, a backup daily
at 02:00, a report every Monday, a deliverable due on a date). Whatever does the work appends a one-line receipt when
it finishes. Pulse runs on a timer, checks that every item has a *successful* receipt inside its current window, flags
the ones that are overdue or missing, relays each flag once per dedupe window (4 hours by default) through pluggable
notifiers, and ends with a status line that says whether the fleet is keeping its promises. One file, Python standard
library only, no AI in the loop.

Author: **Lachie James** · [cyberfreedom.org](https://cyberfreedom.org) · License: MIT (see [LICENSE](LICENSE))

This is a generic rewrite of the heartbeat I run over my own agent fleet. The private roster, routing and the hooks
into my own tools are not included; the shape of the check is the same.

## Why

Cron tells you a job *started*. A log line tells you something *ran*. Neither tells you that the thing you were
promised arrived on time, and silence is indistinguishable from success. Pulse inverts that: the declaration is the
source of truth, and the absence of a successful receipt is the alert. Dedupe keeps a long outage from paging you every
run, and a resolved item forgets its dedupe entry so the next failure alerts immediately.

## Quickstart

Requires Python 3.9+ on Linux or macOS (uses `fcntl` file locks). Nothing to install.

```sh
cd kits/pulse
cp pulse.example.json pulse.json
python3 pulse.py receipt hourly-sync                 # the thing that does the work appends this when it finishes
python3 pulse.py check --sb-status                   # exit 1: three items have no successful receipt yet
python3 pulse.py check --sb-status                   # same flags within 4h: relayed=0, suppressed=3
printf 'did the backup\nSB-STATUS: COMPLETE — 3 volumes\n' > RESULT.md
python3 pulse.py receipt nightly-backup --from-result RESULT.md   # ok=true, note taken from the status line
python3 pulse.py check --dry-run                     # evaluate only, no notifiers, no state change
```

Run `check` from cron or a systemd timer every few minutes. Exit codes: `0` nothing flagged, `1` items flagged,
`2` a notifier failed (those flags are retried on the next run instead of being swallowed by the dedupe window).

## Configuration

`pulse.example.json` is the whole schema:

| key | meaning |
| --- | --- |
| `timezone` | IANA zone used for `daily`, `weekly` and naive `due` times (default `UTC`) |
| `receipts` | append-only JSON Lines file of receipts, relative to the config file |
| `state` | where the dedupe state lives; `state.lock` next to it stops two checks running at once |
| `grace_minutes` | how late a receipt may be before the item is flagged (default 30, per-item override allowed) |
| `dedupe_hours` | relay each flag at most once per this many hours (default 4) |
| `items[]` | one of `every` (`15m`, `1h`, `1d`), `daily` (`HH:MM`), `weekly` (`mon 09:00`) or `due` (ISO time), plus `name` and optional `owner` |
| `notifiers[]` | `{"type": "stdout"}` and `{"type": "webhook", "url": ..., "timeout": 10}`; `"enabled": false` keeps an example in the file without using it |

A receipt is one JSON line: `{"item": "nightly-backup", "ts": "2026-12-10T02:04:11+00:00", "ok": true, "note": ""}`.
`pulse.py receipt` writes it under a file lock, so concurrent writers never interleave. Only `ok: true` counts; a
failed receipt in the window produces a `failed` flag, no receipt produces `missing`, a late one `overdue`.

How windows are judged:

- `every`: a successful receipt within the last interval plus grace.
- `daily` and `weekly`: a successful receipt since the most recent slot; while the current slot is still inside its
  grace period, the previous slot is judged instead, so a job that is simply not due yet is never flagged.
- `due`: a promise. Flagged `overdue` from due time plus grace until any successful receipt arrives, however late.

### Notifiers

A notifier is a factory that takes its config block and returns `send(title, flags) -> bool`. Register your own with
the decorator and refer to it by name in the config:

```python
import pulse

@pulse.notifier('chat')
def chat_notifier(spec):
    def send(title, flags):
        ...  # post to your chat tool; return True only when it was accepted
        return True
    return send
```

Every notifier is called even if an earlier one fails; the dedupe entry is written only when all of them succeed. The
webhook notifier posts `{"title": ..., "items": [flag, ...]}` and sends item metadata only, never receipt notes.

## With the switchboard's SB-STATUS contract

The [switchboard](../../README.md) ends every job with one line, `SB-STATUS: COMPLETE | PARTIAL | BLOCKED | FAILED —
reason`, and treats anything but a verified `COMPLETE` as not done. Pulse speaks the same contract at both ends:

- **In.** `pulse.py receipt ITEM --from-result RESULT.md` reads the last status line of a job result. `COMPLETE`
  becomes `ok: true`; `PARTIAL`, `BLOCKED`, `FAILED` or no line at all become `ok: false` with the label as the note.
  Wire it into the switchboard's `reliability.notify_cmd` hook, or run it after `sb result ID --wait`, and a declared
  item is satisfied only by a job the contract actually verified.
- **Out.** `pulse.py check --sb-status` ends its own output with the same line: `COMPLETE` when every item has a
  current successful receipt, `PARTIAL` with the count of flagged items, `FAILED` when a notifier could not deliver.
  Run the check itself as a switchboard job, or under `sb-inline`, and the heartbeat is held to the contract it enforces.

Each flag carries a stable key (`item:status`), the owner, the moment it became due and a one-line reason, so a
notifier can file it as a promise or a lesson with the [contracts kit](../contracts/README.md) instead of
re-diagnosing it each run.

## Tests

```sh
python3 -m pytest -q kits/pulse/tests        # from the switchboard checkout
```

Fifteen offline tests cover overdue and missing detection for every window type, receipt matching, the dedupe window,
the notifier calls and the exit codes.

## What is not included

My roster of agents, the routing that decides who gets paged for what, the digest mode and the hooks into my own task
tracker. The config above is the complete public surface.
