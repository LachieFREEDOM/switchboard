# Freeway

@LachieFREEDOM · CyberFreedom.org

Freeway keeps the switchboard's view of free models current and routes public-text jobs to them. Every night it
probes each free model with one fixed public prompt per job kind and ranks them into a shortlist. When `sb` gets a job
marked `--public-text` with nothing pinned, it tries the best free model for that job's kind first, then the next free
pick, then the job's normal subscription route. Version 1 ranked only; version 2 routes.

## Hard rules

These rules are in the code comments too. A change that breaks one of them is a bug.

1. **Public text only.** Freeway only routes a job its submitter marked `--public-text`. Private data never goes to a
   free model: a job with `--secrets`, Notion work, or a private workdir or write root is refused even with
   `--public-text`.
2. **Paid-key and hand-pinned jobs are out of scope.** Freeway never touches a job that runs on a paid key or that
   someone pinned to a backend or model by hand. Agent, studio, script and fan-out jobs keep their own routes too.
3. **A ZDR or no-training tier never clears private data.** The tier records what a provider says about retention
   and training. It does not make a free model safe for private data.
4. **OpenCode first, Groq second.** OpenCode is the default provider and Groq the secondary. `pick_order` in the
   shortlist puts the best OpenCode model first, then the best Groq model, then the rest by rank.
5. **The allow-list gates routing.** A model that is not on the allow-list can appear in the ranking but is never
   marked routable.
6. **No AI in the nightly path.** The probe checks a fixed answer with a regex. The ranker is arithmetic. The policy
   check is a fetch and a string match. The router is a pure function over the shortlist and the policy.

## Data flow

```
tools/free_models_watch.py  (existing nightly watcher, not duplicated here)
   -> state/free_models/current.json, changes.jsonl
freeway/probe.py   one fixed prompt per model and job kind -> probes.json (+ probes.jsonl history), context.json
freeway/rank.py    current.json + changes.jsonl + probes.jsonl + allow-list + context + free_data_policy.json
   -> shortlist.json, shortlist.md   (top 5 per tier, plus by_kind pick order for general, coding, research, file)
tools/freeway_nightly.py   probe + rank in one step, once a night after the watcher
freeway/router.py  per job: the free picks it may try, in order, or the reason it gets none
sb (route + worker)   free picks first, then the normal route; every free failure falls through
freeway/check_policy.py   weekly: every policy row's doc URL still returns 200 and still contains its quote
```

## Routing

Routing is off until `policy.json` has `"freeway": {"enabled": true}`. Set it after the first nightly run has written
a shortlist. Setting it back to `false` restores the previous routing exactly; the worker reloads policy edits.

A job is eligible only when all of these hold:

- it was submitted with `--public-text`;
- no `--backend` or `--model` was given, and it is not an agent, studio, script (`--cmd`) or fan-out job;
- it carries no `--secrets` and is not Notion work;
- its workdir, write roots and apply target all pass the private-path guard (`writable_roots.deny`,
  `free_models.private_paths`);
- its kind is listed in `freeway.kinds` (`coding`, `research`, `long_context` and `file` by default; `long_context`
  uses the research probe). `security` jobs never go free.

For an eligible job the router reads `by_kind[<kind>].picks` from the shortlist and keeps a model only if it is on the
allow-list and passed that kind's probe. The order is the shortlist's pick order: OpenCode first, Groq second, then by
score. A shortlist older than `freeway.stale_hours` (36 by default) or missing means no free attempt, and the job's
route says why. `sb route --kind file --public-text --prompt "..."` shows the pick and the reasons; `sb freeway`
shows the shortlist, its age and the per-kind picks.

In the worker, a free attempt gets the shorter of the job deadline and `freeway.attempt_timeout_minutes` (10). It
counts as done only when the reply ends with `SB-STATUS: COMPLETE`. A failure, timeout, turn limit, or a reply with any
other status (or none) falls through to the next free pick, up to `freeway.max_free_attempts` (2), and then to the
job's normal subscription route. Model text from a failed free attempt is not used to classify the failure, so it
cannot block a backend. The job record keeps each free attempt's model and `freeway_used` when one succeeded.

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
provider's own terms say. The weekly check fails when a quote disappears from its page, so a person re-reads the doc
before the tier is trusted again.

## Probe

`probe.py` sends one fixed public prompt per job kind to each model, and a regex checks each reply:

| kind | prompt id | asks | passes when |
|---|---|---|---|
| general | `add-17-25-v1` | `What is 17 + 25? Reply with only the number.` | 42 and no other digits |
| coding | `py-len-v1` | what `len('freeway')` evaluates to in Python 3 | 7 and no other digits |
| research | `passage-count-v1` | a count read from a short made-up passage | 31 and no other digits |
| file | `json-echo-v1` | echo a small JSON object exactly | that object, optionally in a json code fence |

The probe records whether the model ran, whether it passed, the latency and an error class. It never stores the
reply. Only scores reach any file.

Only OpenCode free models are probed, through the `opencode` CLI, which runs them without a key. Other providers'
models get a `not_probed` record. The probe reads no keys and uses free capacity only.

`tools/freeway_nightly.py` runs the probe and the ranker in one step; schedule it once a night after the watcher
(cron or any scheduler). OpenCode's Terms of Use forbid "automatically or programmatically" extracting Output, wording
aimed at scraping that could also be read to cover a scripted request. The probe stores no Output. See
`TERMS_CHECK.md` and decide for your own setup before scheduling it.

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

Standard library only. Python 3.10 or later.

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

```
python3 freeway/rank.py --current freeway/fixtures/current.sample.json \
    --changes freeway/fixtures/changes.sample.jsonl --probes freeway/fixtures/probes.sample.jsonl \
    --allowlist freeway/fixtures/allowlist.sample.json --context freeway/fixtures/context.sample.json --out-dir /tmp/fw
```

Or both at once, from the repository root: `python3 tools/freeway_nightly.py` (`--skip-probe` re-ranks only).

Tests: `python3 -m pytest tests/test_freeway.py tests/test_freeway_routing.py`.

## Not yet

- Groq models are not in the watcher feed and the probe reads no keys, so Groq is never probed and never appears in
  a shortlist. The router and the pick order already handle a Groq pick when one arrives.
- No free model is trusted with private data, and a provider's ZDR, no-training or TEE claim does not change that.
- Venice has no free API tier and Chutes lists no free models tonight, so neither is ranked.

See `TERMS_CHECK.md` for what each provider's terms say about publishing model names, scores and short doc quotes,
and about running the probe.
