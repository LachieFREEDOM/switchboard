# Capacity pools

The router treats subscriptions as shared pools, not as independent backends. Several tools can draw on the
same plan, so spending one can leave another with less than its own counters suggest.

In `sb/pools.py` the default grouping is:

| pool | backends |
|---|---|
| `x` | `grok` (Grok Build), `cursor_cli`, `cursor_cloud` — local accounting group |
| `chatgpt` | `codex`, `studio_codex` |
| `claude` | `claude`, `studio_claude` |
| `relay` | `agent:relay` (accounted separately until its provider pool is known) |

The `x` grouping models Lachie's deployment. `grok` uses the Grok Build executable, `cursor_cli` uses
`cursor-agent`, and `cursor_cloud` hands jobs to a coordinating agent for dispatch. The grouping describes
the router's accounting. Edit `POOLS` to match the subscriptions and limits in your setup.

## Routing principle

Pick the backend per job on task fit, required tools, observed quality and remaining capacity. There is no fixed
preference order beyond the per-kind routes in `policy.json`. Avoid draining any single pool. An explicit
`--backend` or `--agent` is always an override.

The router reads fresh `state/pool_headroom.json` snapshots. Each pool entry is
`{"pct_used": 75, "updated": "2026-11-14T00:00:00+00:00"}`. For pool `x` it also reads `state/x_usage.json` and, if
set, `capacity_pools.usage_snapshot_path` (same shape). Null, invalid or stale data is *unknown*, never reported as
a measured remaining quota. Snapshot freshness defaults to 24 hours. Observations are combined conservatively with
total daily jobs across hosts, using `capacity_pools.daily_job_budgets` as planning budgets (not provider quotas).
A quota cooldown on any member of a pool lowers the whole pool's headroom to zero.

Score: 60% headroom, 30% capability/task fit, 10% smoothed observed job success. Ties use a hash of task, kind and
backend, never a fixed backend order. Deterministic `script` jobs stay first because they consume no model pool.
Route explanations report the source of each headroom estimate (`sb route`). `--model` overrides and policy
`models` select CLI models; with no verified model setting, the logged-in CLI uses its subscription default.

## Second-host (Studio) runners

`studio_claude` and `studio_codex` run the same CLIs on a second machine over SSH. They are disabled by default
(`policy.studio_runners.*.enabled=false`) until you have verified SSH trust, a live subscription login and a smoke test.

- Configure with `SB_STUDIO_HOST`, `SB_STUDIO_USER`, `SB_STUDIO_CLAUDE`, `SB_STUDIO_CODEX` (all placeholders by default).
- SSH uses existing keys and strict host verification only; no agent forwarding, no env forwarding.
- Each runner has concurrency 1 and works in `~/.sb/studio-runs/<job>/` on the remote host.
- Claude runs with a restricted tool allowlist and protected-file deny rules, no MCP servers, no permission bypass.
  Codex runs in the read-only sandbox with no MCP servers; write or network tasks can be blocked and must be reported.
- Both receive mandatory limits: no mail writes, public posting, git push, service restarts or protected-file edits.

To activate: back up `policy.json`, run a tiny live call per CLI, then set `enabled` and `login_verified` to true for that
runner. Restart the worker only when the queue is idle.
