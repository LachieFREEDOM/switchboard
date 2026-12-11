# Freeway

@LachieFREEDOM · CyberFreedom.org

Freeway ranks free models by job kind and can prepend eligible picks to Switchboard's route. V1 ranked models.
V2 can route eligible jobs. The optional nightly command probes supported models with fixed public prompts and
writes a shortlist.

## Public-text routing

The submitter must use a public prompt and a workdir whose accessible files are suitable for the backend.
`--public-text` is the submitter's declaration. Freeway checks job metadata and known paths. It cannot
inspect all prompt contents or the data and tools available to the backend. OpenCode uses automatic tool
permissions, so the operator must configure its filesystem and tool access.

Automatic routing excludes jobs with named secrets or Notion metadata and blocks known private paths. A pinned
OpenCode or Groq job follows the adapter's public-text, secret and path guards. The Notion metadata check is
specific to automatic Freeway routing. Data-policy tiers describe provider statements about retention and training.

Freeway leaves pinned, agent, studio, script and fan-out jobs on their existing routes. It requires an allow-list
entry for every automatic pick. The ranker places the highest-ranked OpenCode candidate first, the highest-ranked
Groq candidate second when present, then the rest by score. The router checks eligibility before the worker tries
an available backend.

## Data flow

```
tools/free_models_watch.py  (scheduled by the operator)
   -> state/free_models/current.json, changes.jsonl
freeway/probe.py   one fixed prompt per model and job kind -> probes.json (+ probes.jsonl history), context.json
freeway/rank.py    current.json + changes.jsonl + probes.jsonl + allow-list + context + free_data_policy.json
   -> shortlist.json, shortlist.md   (top 5 per tier, plus by_kind pick order for general, coding, research, file)
tools/freeway_nightly.py   optional probe + rank after the watcher
freeway/router.py  per job: the free picks it may try, in order, or the reason it gets none
sb (route + worker)   eligible free picks first, then the normal route
freeway/check_policy.py   on demand: check whether each policy row's URL still contains its quote
```

## Routing

Routing is off until `policy.json` has `"freeway": {"enabled": true}`. Set it after the first nightly run has written
a shortlist. Setting it back to `false` removes automatic Freeway picks.

A job is eligible only when all of these hold:

- it was submitted with `--public-text`;
- no `--backend` or `--model` was given, and it is not an agent, studio, script (`--cmd`) or fan-out job;
- it carries no `--secrets` and is not Notion work;
- its workdir, write roots and apply target all pass the private-path guard (`writable_roots.deny`,
  `free_models.private_paths`);
- its kind is listed in `freeway.kinds` (`coding`, `research`, `long_context` and `file` by default; `long_context`
  uses the research probe). `security` jobs never go free.

For an eligible job the router reads `by_kind[<kind>].picks` from the shortlist and keeps a model only if it is on the
allow-list and, by default, passed that kind's probe (`freeway.require_probe_pass`). It uses the shortlist's
pick order: OpenCode first, Groq second, then by score. A shortlist older than `freeway.stale_hours` (36 by default) or missing means no free attempt, and the job's
route says why. `sb route --kind file --public-text --prompt "..."` shows the pick and the reasons; `sb freeway`
shows the shortlist, its age and the per-kind picks.

In the worker, a free attempt gets the shorter of the job deadline and `freeway.attempt_timeout_minutes` (10). It
requires a final footer that parses as `COMPLETE` under the [Switchboard status contract](../README.md#the-status-contract).
A failure, timeout, turn limit or invalid completion footer normally falls through to the next eligible pick, up to
`freeway.max_free_attempts` (2), and then to the normal route. With `salvage_stalls` enabled (the default in
`policy.example.json`), the worker can salvage valid declared output already staged by a timed-out or turn-limited
attempt and return `blocked` (`PARTIAL`) without falling back to a subscription backend. When a successful adapter
call lacks a valid `COMPLETE` footer, the worker discards the model text before classifying the failure. The job record
keeps the model for each free attempt and marks a successful pick with `freeway_used`.

## Tiers

`free_data_policy.json` is kept by hand. Each row has the provider, the model ids, the tier, the provider's doc URL,
a short verbatim quote from that doc (under 50 words) and the date it was checked.

| tier | meaning |
|---|---|
| `zdr` | the provider's own docs say prompts are not retained and not used for training |
| `no_training` | the provider's own docs say prompts are not used for training, but some data is retained |
| `non_private` | anything else: logged for improvement, used for training, unclear, or not stated |

Rows come only from the providers' own public docs, terms and privacy pages. A model with no row is
`non_private`. If a doc is ambiguous, the row is `non_private` and its `note` says why. For an OpenRouter `:free`
endpoint the note names the upstream provider that serves it (from OpenRouter's public endpoints API) and what that
provider's own terms say. Run `check_policy.py` to detect quotes that disappear from their pages. The on-demand
checker reports drift for manual review. Routing uses the checks described above.

## Probe

`probe.py` sends one fixed public prompt per job kind to each model, and a regex checks each reply:

| kind | prompt id | asks | passes when |
|---|---|---|---|
| general | `add-17-25-v1` | `What is 17 + 25? Reply with only the number.` | 42 and no other digits |
| coding | `py-len-v1` | what `len('freeway')` evaluates to in Python 3 | 7 and no other digits |
| research | `passage-count-v1` | a count read from a short made-up passage | 31 and no other digits |
| file | `json-echo-v1` | echo a small JSON object exactly | that object, optionally in a json code fence |

The probe records whether the model ran and passed, the latency and an error class. It discards raw replies.
The stock probe sends live requests to OpenCode free models through the `opencode` CLI and can fetch provider
metadata. Other providers get a `not_probed` record. Scoring and ranking use deterministic rules.

`tools/freeway_nightly.py` runs the probe and ranker in one step. Operators supply any recurring schedule.
The [terms check](TERMS_CHECK.md#opencode-zen-opencode-console-models) records wording that may apply to
scripted requests.

## Ranking

Score from 0 to 1, computed overall and again per job kind (the probe part then uses that kind's probe):

| part | weight | source |
|---|---|---|
| availability | 0.35 | share of the last 7 nights the watcher listed the model, rebuilt from `changes.jsonl` |
| probe pass rate | 0.30 | probe history over the same 7 nights |
| latency | 0.15 | median latency of passing probes; 10 s scores 0.5 |
| context length | 0.10 | log scale, 8k tokens = 0, 1M tokens = 1 |
| allow-list | 0.10 | 1 if the model is on the allow-list |

Ties break on model id, so the same inputs always give the same shortlist and the same per-kind pick order. If there is no `changes.jsonl`, only
tonight is known and availability is 1/1 for every listed model.

## How to run

The tools use the standard library. The examples were tested on Python 3.13.5.

```
python3 freeway/probe.py --current state/free_models/current.json --out probes.json \
    --history state/freeway/probes.jsonl --context-out state/freeway/context.json
python3 freeway/rank.py --current state/free_models/current.json --changes state/free_models/changes.jsonl \
    --probes state/freeway/probes.jsonl --context state/freeway/context.json \
    --allowlist policy.json --out-dir state/freeway
python3 freeway/check_policy.py
```

`--allowlist` takes a JSON list of model ids or a policy file with a `free_models` section (see
`policy.example.json`). The `private_ok` list is ignored. To try it without network access, use the sample files in
`freeway/fixtures/`:

```bash
(
    set -e
    demo=$(mktemp -d)
    trap 'rm -rf "$demo"' EXIT
    python3 freeway/rank.py --current freeway/fixtures/current.sample.json \
        --changes freeway/fixtures/changes.sample.jsonl --probes freeway/fixtures/probes.sample.jsonl \
        --allowlist freeway/fixtures/allowlist.sample.json --context freeway/fixtures/context.sample.json \
        --out-dir "$demo"
    python3 - "$demo" <<'PY_ROUTE'
import json
from pathlib import Path
import sys

from freeway.router import for_job
from sb.backends import FREE_BACKENDS, free_model_refusal

root = Path(sys.argv[1])
policy = json.loads(Path("freeway/fixtures/allowlist.sample.json").read_text())
policy["freeway"] = {"enabled": True, "shortlist": "shortlist.json"}
job = {"kind": "file", "public_text": True, "workdir": str(root)}
plan = for_job(job, policy, root, free_model_refusal, FREE_BACKENDS)
print(plan["reasons"][0])
PY_ROUTE
)
```

The route preview shows the synthetic `opencode/alpha-free` model with a passing file probe. It uses the router
with fixture data and makes no model request.

For live runs, `python3 tools/freeway_nightly.py` combines probing and ranking after the watcher has populated
`state/free_models/current.json`. Configure a local policy. Use `--skip-probe` to re-rank existing data.

Tests run with `python3 -m pytest tests/test_freeway.py tests/test_freeway_routing.py`.

## Groq

The stock watcher and OpenCode-only prober do not supply a qualifying Groq pick. The router can use a separately
supplied shortlist entry if it meets the routing checks, and the Groq adapter requires its own key and capacity.

See `TERMS_CHECK.md` for what each provider's terms say about publishing model names, scores and short doc quotes,
and about running the probe.
