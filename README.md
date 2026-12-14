# switchboard

Switchboard queues jobs for subscription CLIs, chooses a backend under a routing policy, and records the outcome.
It has a native Grok Build adapter that drives the `grok` executable and parses its streaming JSON. The public
evidence is a **tested adapter and author-reported use**. [Offline tests](tests/test_switchboard.py) exercise the
stream parser and worker fallback with simulated output. Lachie reports using Switchboard behind Grok Bot, which submits
work to the router. The `cursor-agent` CLI and Cursor cloud handoff are separate adapters.

Author: **LachieFREEDOM** · [cyberfreedom.org](https://cyberfreedom.org) · License: MIT


![Switchboard + Contracts + Pulse — run multiple AI agents on one subscription without burning your quota](docs/images/umbrella-hero.jpg)

## Visual Walkthrough — Switchboard & Freeway

![Single queue, routing policy, and concurrency control](docs/images/umbrella-queue.jpg)

### Freeway (Free-Tier Routing for Public Tasks)

| Stop burning paid quota on public work | How Freeway routes tasks |
|---|---|
| ![Freeway overview](docs/images/freeway-hero.jpg) | ![Freeway routing pipeline](docs/images/freeway-route.jpg) |

| Privacy guardrails | Tooling & CLI integration |
|---|---|
| ![Freeway privacy guard](docs/images/freeway-guard.jpg) | ![Freeway tools overview](docs/images/freeway-tools.jpg) |

*Part of the CyberFreedom agent-ops stack alongside [contracts](https://github.com/LachieFREEDOM/contracts), [pulse](https://github.com/LachieFREEDOM/pulse), [capacity-governor](https://github.com/LachieFREEDOM/capacity-governor), [sprint](https://github.com/LachieFREEDOM/sprint), and [skills](https://github.com/LachieFREEDOM/skills).*

## Quickstart

On Linux with Bash, Git and Python 3.11 or later (tested on Debian 13 x86-64 with Python 3.13.5):

```bash
git clone https://github.com/LachieFREEDOM/switchboard.git
cd switchboard
bash tools/smoke.sh
```

The no-account smoke queues a script job through the real CLI, runs it through the worker, and checks the recorded
backend and completion footer. It needs no model CLI, login or network after cloning. Expect these lines among the output:

```text
status: done backend: script
SB-STATUS: COMPLETE — printed one line
SMOKE OK
```

### Optional live CLI flow

Install and sign in to the CLI you want to use. This example uses Grok Build with a public prompt:

```bash
export PATH="$PWD/bin:$PATH"
sb route --kind research --backend grok --no-agents --prompt "What is 17 + 25?"
ID=$(sb submit --kind research --backend grok --no-agents --prompt "What is 17 + 25?" --from me)
sb status "$ID"
sb result "$ID" --wait
```

`sb` calls `bin/sb-ensure` to start the supervisor and worker when needed. Set `SB_NO_ENSURE=1` to skip startup.
`bin/sb-login BACKEND` can start a device login inside tmux for a supported CLI. Approve it in your browser.

| `sb result` exit | meaning |
|---|---|
| 0 | job is `done` and has a result |
| 1 | result exists for a terminal job with another status |
| 2 | job ID was not found |
| 3 | job is unfinished or its result file is absent |
| 4 | external dispatch or reply is pending and a handoff result exists |

### Tests

Install the pinned test requirements in a virtual environment. Switchboard runs on the standard library.

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements-dev.txt
python3 -m pytest
bash tools/smoke.sh
```

The full pytest suite and no-account smoke were verified locally on Python 3.13.5. CI runs on every push: [![CI](https://github.com/LachieFREEDOM/switchboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LachieFREEDOM/switchboard/actions/workflows/ci.yml)

## Why

A caller submits a job with `sb submit` and returns later for its result. The worker gives each attempt a deadline
and can fall back when a backend fails or has no capacity. It tracks caps per backend and headroom per configured
pool. The default automatic routes are subscription-first. Operators can explicitly pin configured HTTP providers
that use API keys. The example policy also allows opt-in free routes through [Freeway](#freeway).

The worker can parse a completion footer, check claimed artifact paths, and alert on selected terminal failures.
These checks provide a record of the outcome and available file evidence.

## Architecture

```
 agent / human                                   host
 ─────────────                                   ────
 sb submit|do ──► jobs/<id>/{prompt.md, meta.json}   (atomic JSON, flock'd dedupe)
                          │
                          ▼
                 worker (sb/core.py) ── heartbeat ──► supervisor (bin/sb-supervise, readiness gate)
                          │
        route(kind, policy, ledger, pools) ── skips: not installed · not signed in · blocked in ledger · over daily cap
                          │
     ┌──────────┬─────────┼───────────┬───────────┬─────────┬────────┐
     ▼          ▼         ▼           ▼           ▼         ▼        ▼
   codex      claude     grok     cursor_cli     agy     opencode  script   (+ cursor_cloud, groq, studio_*, agents)
                          │
        adapter.run(): CLI process, HTTP call or external handoff, depending on backend
                          │
                          ▼
   RESULT.md + SB-STATUS line ──► completion.verdict() ──► done | blocked | failed | unverified
                          │                                          │
                          ▼                                          ▼
              ledger (state/ledger.jsonl)             never-silent alert (state/alerts.jsonl + notify_cmd)
```

Switchboard handles queueing, route rules and status parsing in code. Jobs can send prompts and results through
local CLIs, HTTP providers or coordinating agents.

| module | role |
|---|---|
| `sb/cli.py` | the `sb` command: `submit`, `do`, `status`, `result`/`get`, `wait`, `cancel`, `route`, `capacity`, `health`, `apply`, `verify`, `complete`, `dispatch`, `ping` |
| `sb/core.py` | job store, routing, worker loop, fallback chain, priority queue, never-silent alerts |
| `sb/backends.py` | one adapter per backend (argv builder, auth probe, output parser) and the prompt footer |
| `sb/providers.py` | the provider interface (protocol) and the one registry every backend registers with; see [docs/providers.md](docs/providers.md) |
| `sb/http_provider.py` | generic OpenAI-compatible HTTP provider, configured entirely from the policy `providers` block |
| `sb/completion.py` | the `SB-STATUS` contract, verdicts, and the regex root-cause classifier |
| `sb/ledger.py`, `sb/pools.py`, `sb/scorecard.py` | capacity ledger, shared-plan pools and headroom scoring, optional learned scorecard |
| `sb/capabilities.py`, `registry.json` | keyword rules that attach the right skills/tools to a prompt (no model in the loop) |
| `sb/classify.py` | `sb do`: deterministic task classification |
| `sb/job_secrets.py` | per-job secret injection from Bitwarden Secrets Manager, with output redaction |
| `sb/delivery.py` | staged file deliveries and `sb apply`, restricted to allow-listed write roots |
| `sb/agents.py`, `sb/deadline.py` | optional agent bridges (envelopes, pinned consumers) and agent-job deadlines |
| `sb/inline.py` | `sb-inline`: write the same job records for work an operator chose to run outside the queue |
| `sb/studio.py` | optional second-host runners (Claude Code and Codex over SSH, disabled by default) |
| `guards/`, `tools/` | capacity probe guard, weekly report, route replay, job audit, free-model watcher |
| `freeway/` | ranks free models from watcher and probe data and can add eligible picks to the front of a public-text job's route (see `freeway/README.md`) |

## Backends

| backend | what it drives | routed automatically |
|---|---|---|
| `codex` | OpenAI Codex CLI on a ChatGPT subscription login (an API-key login is refused) | yes |
| `claude` | Claude Code CLI on a Claude subscription login | yes |
| `grok` | **Grok Build** CLI (`grok --prompt-file ... --output-format streaming-json`), subscription login, medium reasoning effort | yes |
| `cursor_cli` | Cursor agent CLI (`cursor-agent`) | yes (coding fallback) |
| `cursor_cloud` | Cursor cloud agents for jobs with `--repo`. No API key on the host: the job stops at `awaiting_dispatch` with a launch spec, and a coordinating agent launches it with its own cloud-agent tool | yes, only with `--repo` |
| `agy` | Antigravity CLI (Gemini, long context) | yes (long context, research) |
| `opencode` | OpenCode with a free model from an allow-list; never a paid key | optional Freeway pick for `--public-text` jobs; explicit pin also supported |
| `script` | a plain command (`--cmd`), no AI | first choice for `file` jobs that carry a command |
| `groq` | Groq free tier over HTTP, single shot, with a rate limiter | optional Freeway pick for `--public-text` jobs; explicit pin also supported |
| `studio_claude`, `studio_codex` | the same CLIs on a second host over SSH | only with `--studio`, and disabled until you enable them |

Base routes from `policy.example.json`:

| kind | order |
|---|---|
| `coding` | cursor_cloud (only with `--repo`) → codex → claude → grok → cursor_cli → agy |
| `research` | codex → claude → grok → agy |
| `long_context` | agy → claude → codex → grok |
| `file` | script → codex → claude → grok |
| `security` | codex only, in a read-only sandbox |

Pool scoring, slot selection, Freeway and explicit overrides can change the effective order. A backend can be
skipped if it is unavailable, lacks a supported login, is blocked in the capacity ledger, or has reached a cap.
`--backend X` selects a backend explicitly, including configured pinned-only HTTP providers.

The default `x` capacity pool groups `grok`, `cursor_cli` and `cursor_cloud` for accounting in Lachie's deployment.
Operators can change that local grouping to match their plans. See [Capacity pools](docs/capacity-pools.md).

Failure handling is in the worker, not the prompt:

- per-kind wall-clock deadline (`timeouts_minutes`) and a stall watchdog that kills the process tree after N minutes with
  no output and falls through to the next backend;
- quota and auth errors are parsed from CLI output and recorded as timed blocks in the ledger, so the next job does not
  try the same dead backend;
- a Claude turn-limit event ends the attempt immediately instead of waiting out the clock;
- `slot_wait`: after a short grace period for the first-choice backend, take the first eligible free slot;
- per-backend concurrency, a global concurrency cap, and a priority queue (`--priority high|normal|low`).

## The status contract

With `reliability.completion_contract` enabled, wrapped prompts ask for a final nonblank line in the canonical
format. Pick one of `COMPLETE`, `PARTIAL`, `BLOCKED` or `FAILED`, followed by an em dash and a one-line reason.

```text
SB-STATUS: COMPLETE — checks passed
```

The canonical parser is [`sb/completion.py`](sb/completion.py). It matches only the final nonblank line.
It rejects footers split across lines and a plain `STATUS:` prefix. The parser
also tolerates legacy case, Markdown decoration, separators and omitted reasons. Producers should emit the format
above. [The shared fixture](tests/fixtures/status_contract.txt) exercises representative results.

| Footer label | parser verdict |
|---|---|
| `COMPLETE` | `done` |
| `PARTIAL`, `BLOCKED` | `blocked` |
| `FAILED` | `failed` |
| absent or followed by nonblank text | `unverified` |

The parser checks the backend's reported status. The worker also considers exit failures, cancellation and file
delivery. With artifact checks enabled, it checks that recognized claimed paths exist and were recently modified,
and records sizes and file hashes. These checks cover status and file evidence. Judge task correctness using the
result and the relevant tests. A successful script can receive a worker-generated `COMPLETE`, and
`reliability.status_every_path` can add non-success footers. An owner can verify a result explicitly with
`sb verify ID --status complete|partial|blocked|failed --by NAME --evidence FILE`. A `complete` override requires
evidence with a final footer that parses as `COMPLETE`.

### Alerting and receipts

With `reliability.never_silent` enabled, blocked, failed, unverified and cancelled jobs use the best-effort alert
path. `notify_cmd` is an optional detached command with `{id}` substituted as the job ID. It can also run on
successful jobs with `reliability.done_wake` enabled. For an integration, read the finalized job metadata, use its
status and classifier category, and map the job to a schedule item. See the [offline Pulse receipt and hook
example](docs/receipts.md).

`tools/job_audit.py` can re-run the classifier over job history. `tools/weekly_report.py` proposes policy edits as a diff.

### Inline work

If an operator decides to run a job directly instead of queueing it, `sb-inline start` and `sb-inline finish` write the
same records the queue would: the submission record, `RESULT.md`, the final `SB-STATUS` line, the alert and the ledger
entry. It adds no second record format.

```bash
ID=$(bin/sb-inline start --label my-job --prompt-file task.md --submitter me --kind coding)
# ... do the work yourself ...
bin/sb-inline finish "$ID" --status complete --reason "tests pass" --evidence-file evidence.txt
```

## Routing and delivery controls

- **Execution.** Most CLI adapters build argument lists, with the prompt supplied as a file or input. The
  `script` adapter intentionally runs the submitted command through Bash. Tool permissions and isolation depend
  on the selected adapter and host.
- **Backend policy.** Automatic base routes reject forbidden and pinned-only backends when loading policy.
  Codex and Grok auth probes reject API-key logins. Operators can explicitly pin a configured key-backed HTTP
  provider; Freeway can add eligible free picks when enabled.
- **Named secrets.** Local child-process adapters scrub inherited variables matching sensitive name
  patterns. Jobs can opt in to allow-listed names resolved from Bitwarden at runtime. The router redacts resolved
  values in its saved outputs and logs. Remote, agent and cloud routes refuse job secrets.
- **Write roots.** The policy participates in write preflight and constrains declared and staged delivery.
  `sb apply` checks the manifest and protects names such as `.git`, `.ssh` and `.aws`. The backend and host must
  enforce filesystem access for the running child.
- **Prompt guards.** The job footer gives the backend stop conditions, server and polling guidance, and instructions
  for handing connector writes back to the caller.

## Configuration

| file | purpose |
|---|---|
| `policy.example.json` | routes, timeouts, caps, concurrency, cooldowns, reliability flags, write roots, free-model allow-lists |
| `agents.example.json` | optional agent/harness registry; adding an agent is an entry, not code |
| `registry.json` | capability registry, generated by `tools/build_registry.py` (edit the script, then re-run it) |
| `requirements-dev.txt`, `requirements-optional.txt` | pinned pip dependencies: pytest for the tests; the Bitwarden SDK only for the secret-store helpers |
| `secrets.env.example` | optional token file for CLIs that need one (git-ignored when copied to `secrets.env`) |

Real `policy.json`, `agents.json`, `secrets.env`, `jobs/`, `state/` and `logs/` are git-ignored. Useful environment
variables: `SB_ROOT` (default: the checkout), `SB_WORKSPACE` (default `/workspace`), `SB_TZ` (default `UTC`),
`SB_BSM_PYTHON`, `SB_STUDIO_HOST`, `SB_STUDIO_USER`, `SB_PEER_DIR`/`SB_PEER_SHA256`, `SB_RELAY_DIR`/`SB_RELAY_SHA256`.

## Freeway

Enable `freeway.enabled` to let eligible, unpinned `--public-text` jobs try ranked free picks before the base
route. The router checks the shortlist age (36 hours by default), the allow-list and, by default, a passing
per-kind probe. Backend availability, slots and cooldowns also affect which attempts run. A free attempt that
fails or lacks a final `COMPLETE` footer normally falls through to the remaining eligible picks or the normal route.
With `salvage_stalls` enabled (the default in `policy.example.json`), the worker can salvage valid declared output
already staged by a timed-out or turn-limited attempt and return `blocked` (`PARTIAL`) without falling back to a
subscription backend.

The submitter must use public prompts and a workdir whose accessible files are suitable for the backend.
The flag expresses that declaration. The router checks named secrets and known private paths, and automatic
Freeway routing also excludes jobs marked with Notion metadata. OpenCode runs with automatic tool permissions.
Configure isolation for the files and tools available to it.

The optional nightly command runs fixed-answer OpenCode liveness prompts and ranks models from the resulting scores.
Only OpenCode has a stock prober. The router supports eligible Groq picks supplied separately. The optional policy
checker flags missing quotes in manually maintained provider tier records when invoked. Routing uses its own
eligibility checks, and provider retention tiers never grant permission to send private data.

`sb freeway` shows the shortlist and its age. See the [Freeway guide](freeway/README.md) for the offline
fixture-to-route demo and scheduling details.

## Kits

Two small, standalone companions now live in their own repos. Each is standard library only, has its own README,
licence and tests. Integrations should use the final `SB-STATUS` footer above or Switchboard's finalized job metadata.

| kit | what it is |
|---|---|
| [contracts](https://github.com/LachieFREEDOM/contracts) | the three contracts that keep a fleet honest: a status line that must be present, a lessons register that reopens on recurrence, and an append-only promise ledger |
| [pulse](https://github.com/LachieFREEDOM/pulse) | a heartbeat for declared schedules and promises: checks for a successful receipt per item, flags overdue or missing ones, dedupes relays over a 4h window, pluggable notifiers |

## Upstream work

Lachie reported and reproduced a silent Hindsight auto-retain failure and tested a proposed patch. The Hindsight
maintainer authored the merged fix. [Report](https://github.com/hindsightai/hindsight/issues/4828) ·
[Merged fix](https://github.com/hindsightai/hindsight/pull/5517)

## What is not included

- The peer-agent consumer scripts that `sb/agents.py` pins by SHA-256. Without your own consumers and pins, the agent
  bridges refuse to validate or send (they fail closed). The tests stub validation for live agents.
- Any real policy, secret, job history or log. The example policy is a starting point, not my live configuration.
- The lessons register and the notification script that `notify_cmd` would call.
- The Studio runners are written and unit-tested but disabled in the example policy; I have not shipped a verified
  live setup for your hosts.

## License

MIT, see [LICENSE](LICENSE). © 2026 LachieFREEDOM.
