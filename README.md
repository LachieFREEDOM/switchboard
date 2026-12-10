# switchboard

> Built for and running in production behind my Grok Bot agent fleet.

A subscription-first job router for agent fleets. An agent submits a task with one short command, goes away, and
comes back later for the result. The switchboard queues the job, picks a backend from the flat-rate CLIs you
already pay for (Codex, Claude Code, Grok Build (formerly Cursor), Antigravity, OpenCode), falls through to the next one when a
backend is out of capacity or fails, and ends every job with a status that was checked, not assumed.

Author: **LachieFREEDOM** · [cyberfreedom.org](https://cyberfreedom.org) · License: MIT

This is a cleaned copy of the router I run for my own agent fleet (Grok Bot agents on one host, with a second host
reachable over SSH). Private configuration, job history and the peer-agent consumer scripts are not included; see
[What is not included](#what-is-not-included).

## Works with / tested on

- **Callers:** any agent or script that can run a shell command can submit jobs with `sb submit` and read results with `sb result`.
- **Backends:** the flat-rate CLIs above; each one must be installed and signed in on the host before the router will pick it.
- **Tested on:** Debian GNU/Linux 13 (Linux 6.12, x86_64) with Python 3.13.5; 330 tests pass.
- **In use:** in daily use behind a Grok Bot agent fleet, with an OpenClaw agent on a Mac reached over SSH.

## Why

One operator runs several agents (Grok Bot instances plus CLI coding agents). Each agent turn that thinks hard on
metered, on-demand API usage costs real money, and most of the spend is a model re-reading its own history on every
step. The fix here is structural, not a prompt:

- An agent spends one short turn to submit a job (`sb submit`), then ends its turn.
- The heavy work (coding, research, long-context reading, file processing) runs inside a flat-rate subscription CLI
  that is already paid for, in a separate process, with its own deadline.
- Metered API backends are rejected by policy. Child processes get `*API_KEY*`, `*TOKEN*`, `*SECRET*` and `*PASSWORD*`
  variables stripped unless a job explicitly asks for a named secret that the policy allow-lists.
- Because those subscriptions have caps, the router tracks capacity (per backend, and per shared plan) and falls through
  to the next backend instead of failing.

The second problem it solves is silent failure. A CLI exiting 0 is not proof that the work was done. Every prompt ends
with a completion contract (below), and anything other than a verified COMPLETE raises an alert.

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
        adapter.run(): argv only (no shell) · stall watchdog · wall-clock deadline · process-tree kill
                          │
                          ▼
   RESULT.md + SB-STATUS line ──► completion.verdict() ──► done | blocked | failed | unverified
                          │                                          │
                          ▼                                          ▼
              ledger (state/ledger.jsonl)             never-silent alert (state/alerts.jsonl + notify_cmd)
```

Everything between "submit" and "result" is deterministic code. The only AI is inside the backend CLIs.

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
| `freeway/` | probes and ranks free models per job kind every night and routes `--public-text` jobs to the best one, falling back to subscriptions (see `freeway/README.md`) |

## Backends

| backend | what it drives | routed automatically |
|---|---|---|
| `codex` | OpenAI Codex CLI on a ChatGPT subscription login (an API-key login is refused) | yes |
| `claude` | Claude Code CLI on a Claude subscription login | yes |
| `grok` | **Grok Build** CLI (`grok --prompt-file ... --output-format streaming-json`), subscription login, medium reasoning effort | yes |
| `cursor_cli` | Grok Build agent CLI (`cursor-agent`, formerly Cursor) | yes (coding fallback) |
| `cursor_cloud` | Grok Build cloud agents (formerly Cursor cloud agents) for jobs with `--repo`. No API key on the host: the job stops at `awaiting_dispatch` with a launch spec, and a coordinating agent launches it with its own cloud-agent tool | yes, only with `--repo` |
| `agy` | Antigravity CLI (Gemini, long context) | yes (long context, research) |
| `opencode` | OpenCode with a free model from an allow-list; never a paid key | only for `--public-text` jobs: Freeway's pick or `--backend opencode` |
| `script` | a plain command (`--cmd`), no AI | first choice for `file` jobs that carry a command |
| `groq` | Groq free tier over HTTP, single shot, with a rate limiter | only for `--public-text` jobs: Freeway's pick or `--backend groq` |
| `studio_claude`, `studio_codex` | the same CLIs on a second host over SSH | only with `--studio`, and disabled until you enable them |

Default routes (`policy.example.json`):

| kind | order |
|---|---|
| `coding` | cursor_cloud (only with `--repo`) → codex → claude → grok → cursor_cli → agy |
| `research` | codex → claude → grok → agy |
| `long_context` | agy → claude → codex → grok |
| `file` | script → codex → claude → grok |
| `security` | codex only, in a read-only sandbox |

Free models are never in these routes. A job reaches one only when it is marked `--public-text`: either pinned by hand
or picked by Freeway, which puts the best free model for the job's kind ahead of the route above (see
[Freeway](#freeway)).

A backend is skipped when it is not installed, not signed in (read-only status probe, cached), blocked in the capacity
ledger after a quota/auth error, or over its daily job cap. `--backend X` pins one backend. Grok Build (formerly Cursor) and
the coordinating Grok Bot share one Grok plan in my setup, so `sb/pools.py` treats `grok`, `cursor_cli` and `cursor_cloud` as a
single pool: spending one lowers the headroom of the others ([docs/capacity-pools.md](docs/capacity-pools.md)).

Failure handling is in the worker, not the prompt:

- per-kind wall-clock deadline (`timeouts_minutes`) and a stall watchdog that kills the process tree after N minutes with
  no output and falls through to the next backend;
- quota and auth errors are parsed from CLI output and recorded as timed blocks in the ledger, so the next job does not
  try the same dead backend;
- a Claude turn-limit event ends the attempt immediately instead of waiting out the clock;
- `slot_wait`: after a short grace period for the first-choice backend, take the first eligible free slot;
- per-backend concurrency, a global concurrency cap, and a priority queue (`--priority high|normal|low`).

## Quickstart

Requirements: Linux, Python 3 (tested on 3.13), `git`, and whichever CLIs you want to route to
(`codex`, `claude`, `grok`, `cursor-agent`, `agy`, `opencode`), each signed in with a subscription login.
Nothing else is needed to try it: the `script` backend and the tests run offline.

```bash
git clone <this repo> switchboard && cd switchboard
cp policy.example.json policy.json        # optional; without it the *.example.json files are used
cp agents.example.json agents.json        # optional
export PATH="$PWD/bin:$PATH"

sb route --kind coding                    # preview the fallback order and why, no job created
ID=$(sb submit --kind research --prompt "Summarise the trade-offs of X" --from me)   # starts the worker if needed
sb status "$ID"                           # JSON: status, attempts, backend
sb result "$ID" --wait                    # prints RESULT.md; exit 0 done, 1 failed, 3 not finished
sb do "fix the failing test in ./repo"    # infers the kind with deterministic rules
sb submit --kind research --fanout 3 --prompt "..."   # same prompt on up to 3 backends with headroom, then merge
```

`sb` runs `bin/sb-ensure` first, which starts a supervisor and worker if they are not running
(`SB_NO_ENSURE=1` skips that). `bin/sb-login <backend>` starts a device-login for a CLI inside tmux and prints the URL;
you approve it in your own browser.

Smoke test (offline, no CLI, network or secret):

```bash
tools/smoke.sh        # queues a script job through the real CLI, runs it through the real worker, checks the verdict
```

Unit tests (278 at the time of writing, all offline, they use temporary roots and fake adapters). The router needs no
third-party packages; only the tests need `pytest`, pinned in `requirements-dev.txt`. Use a virtualenv (a system
Python that follows PEP 668 refuses a global `pip install`):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
PYTHONPATH=.:tests .venv/bin/python -m unittest discover -s tests
```

## The status contract

Every wrapped prompt ends with a mandatory footer asking the backend to finish with exactly one line:

```
SB-STATUS: COMPLETE | PARTIAL | BLOCKED | FAILED — <one-line reason>
```

`sb/completion.py` parses the last such line and maps it to the job status:

| line | job status |
|---|---|
| `COMPLETE` | `done` |
| `PARTIAL`, `BLOCKED` | `blocked` |
| `FAILED` | `failed` |
| missing (or text after it) | `unverified` |

Exit code 0 on its own is never `done`. Jobs that the contract cannot verify land in `unverified` and can only be moved
out by an explicit, logged owner action: `sb verify ID --status complete|partial|blocked|failed --by NAME --evidence F`.
`complete` is refused unless the evidence file itself ends in `SB-STATUS: COMPLETE`.

### Alerting and lessons

With `reliability.never_silent` on, any terminal status other than a verified `done` (`blocked`, `failed`,
`unverified`, `cancelled`, stalls, agent deadlines) writes a line to `state/alerts.jsonl` and `state/alerts.log` and
launches `reliability.notify_cmd` (a command template where `{id}` is the job id) detached, with per-job dedupe. The
hook is where you plug in chat, email or a lessons register. Each non-complete job also carries a root-cause
category from the regex classifier (`sandbox_write`, `wrong_workdir`, `connector_only`, `sandbox_network`, `secrets_auth`, `quota`,
`timeout_steplimit`, `worker_restart`, `agent_failure`, `other`, ...) so the same failure can be counted and tied to one lesson instead of being
re-diagnosed each time. `tools/job_audit.py` re-runs the classifier over the job history, and `tools/weekly_report.py`
produces a weekly review and *proposes* policy changes as a diff; it never applies them.

The lessons register itself (a small script that files a cause/fix/prevention entry per category) is not part of this repo.

### Inline work

If an operator decides to run a job directly instead of queueing it, `sb-inline start` and `sb-inline finish` write the
same records the queue would: the submission record, `RESULT.md`, the final `SB-STATUS` line, the alert and the ledger
entry. It adds no second record format.

```bash
ID=$(bin/sb-inline start --label my-job --prompt-file task.md --submitter me --kind coding)
# ... do the work yourself ...
bin/sb-inline finish "$ID" --status complete --reason "tests pass" --evidence-file evidence.txt
```

## Safety model

- **No shell interpolation.** Adapters build argv lists; the job prompt travels as a file or stdin, never in a command line.
- **Subscription only.** `forbidden_backends` and `forbidden_effort_values` in the policy are enforced at load time; the
  Codex and Grok auth probes reject API-key logins.
- **Secrets are opt-in per job.** `sb submit --secrets NAME` works only for names in `policy.secrets.injectable`. Values
  are fetched from Bitwarden Secrets Manager at run time, held in memory, injected into that one child process, and
  replaced with `[REDACTED:NAME]` in every saved output and worker log. Job records store names only. Remote, agent and
  cloud paths refuse secrets.
- **Write roots.** `policy.writable_roots` bounds where a job may write outside its own directory; file deliveries are
  staged with a hash manifest and only land through `sb apply`. `.git`, `.ssh`, `.aws` and similar names are protected.
- **Prompt guards.** The job footer tells the agent to stop at a stop condition, avoid blocking foreground servers and
  long sleep-polls, and to hand connector writes back to the caller instead of hunting for credentials.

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

`freeway/` keeps the switchboard's view of free models current and routes public-text jobs to them. Every night
`tools/freeway_nightly.py` probes each free model with one fixed public prompt per job kind (general, coding, research,
file), checks each reply with a regex, and ranks the models into a shortlist with a per-kind pick order. When `sb` gets
a job marked `--public-text` with no backend or model pinned, it tries the best free model for that kind, then the next
free pick, then the job's normal subscription route. A free failure, timeout, turn limit or a reply without
`SB-STATUS: COMPLETE` falls through automatically, and a shortlist older than 36 hours means no free attempt.

Ranking starts from what each provider's own public docs say about data retention and training:

| tier | meaning |
|---|---|
| `zdr` | the provider's docs say prompts are not retained and not used for training |
| `no_training` | the docs say prompts are not used for training, but some data is retained |
| `non_private` | anything else: logged, used for training, unclear, or not stated |

Every tier row carries the provider's doc URL and a short verbatim quote, and a weekly check fails when that quote
disappears, so a person re-reads the doc before the tier is trusted again. The score then adds the per-kind probe,
recent availability, latency, context length and the allow-list, with ties broken on model id.

The hard rules:

- public text only, and private data never goes to a free model: `--secrets`, Notion work and private workdirs or
  write roots are refused even with `--public-text`;
- paid-key and hand-pinned jobs are never touched;
- a `zdr` or `no_training` tier never clears private data for a free model;
- OpenCode first, Groq second;
- only allow-listed models are routable;
- no AI in the nightly path: the probe is a regex, the ranker is arithmetic.

Routing is off until `freeway.enabled` is `true` in `policy.json`; setting it back to `false` restores the previous
routing exactly. `sb freeway` shows the shortlist and its age, and `sb route --public-text ...` shows the pick and why.
See [`freeway/README.md`](freeway/README.md) for the data flow, eligibility checks and commands.

## Kits

Two small, standalone companions now live in their own repos. Each is standard library only, has its own README,
licence and tests, and speaks the same `SB-STATUS` contract as the router.

| kit | what it is |
|---|---|
| [contracts](https://github.com/LachieFREEDOM/contracts) | the three contracts that keep a fleet honest: a status line that must be present, a lessons register that reopens on recurrence, and an append-only promise ledger |
| [pulse](https://github.com/LachieFREEDOM/pulse) | a heartbeat for declared schedules and promises: checks for a successful receipt per item, flags overdue or missing ones, dedupes relays over a 4h window, pluggable notifiers |

## What is not included

- The peer-agent consumer scripts that `sb/agents.py` pins by SHA-256. Without your own consumers and pins, the agent
  bridges refuse to validate or send (they fail closed). The tests stub validation for live agents.
- Any real policy, secret, job history or log. The example policy is a starting point, not my live configuration.
- The lessons register and the notification script that `notify_cmd` would call.
- The Studio runners are written and unit-tested but disabled in the example policy; I have not shipped a verified
  live setup for your hosts.

## License

MIT, see [LICENSE](LICENSE). © 2026 LachieFREEDOM.
