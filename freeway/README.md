# Freeway

@LachieFREEDOM · CyberFreedom.org

Freeway ranks free models for jobs that are already pinned to a free model and carry public text only. It answers
one question: which free model should such a job get? Version 1 ranks only. Nothing in this folder routes a job.

## Hard rules

These rules are in the code comments too. A change that breaks one of them is a bug.

1. **Public text only.** Freeway is only for jobs already pinned to free with public text. Private data never goes
   to a free model.
2. **Paid-key and hand-pinned jobs are out of scope.** Freeway never touches a job that runs on a paid key or that
   someone pinned to a model by hand.
3. **A ZDR or no-training tier never clears private data.** The tier records what a provider says about retention
   and training. It does not make a free model safe for private data.
4. **OpenCode first, Groq second.** OpenCode is the default provider and Groq the secondary. `pick_order` in the
   shortlist puts the best OpenCode model first, then the best Groq model, then the rest by rank.
5. **The allow-list gates routing.** A model that is not on the allow-list can appear in the ranking but is never
   marked routable.
6. **No AI in the nightly path.** The probe checks a fixed answer with a regex. The ranker is arithmetic. The policy
   check is a fetch and a string match.

## Data flow

```
tools/free_models_watch.py  (existing nightly watcher, not duplicated here)
   -> state/free_models/current.json, changes.jsonl
freeway/probe.py   one fixed prompt per model -> probes.json (+ probes.jsonl history), context.json
freeway/rank.py    current.json + changes.jsonl + probes.jsonl + allow-list + context + free_data_policy.json
   -> shortlist.json, shortlist.md   (top 5 per tier)
freeway/check_policy.py   weekly: every policy row's doc URL still returns 200 and still contains its quote
```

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

`probe.py` sends one fixed public prompt to each model: `What is 17 + 25? Reply with only the number.` The reply
passes if it contains 42 and no other digits. The probe records whether the model ran, whether it passed, the
latency and an error class. It never stores the reply. Only scores reach any file.

Only OpenCode free models are probed, through the `opencode` CLI, which runs them without a key. Other providers'
models get a `not_probed` record. The probe reads no keys and uses free capacity only.

The probe is a step a person starts; nothing in this folder schedules it. OpenCode's Terms of Use forbid
"automatically or programmatically" extracting Output, wording aimed at scraping that could also be read to cover a
scripted request. See `TERMS_CHECK.md` and decide before running it nightly.

## Ranking

Score from 0 to 1:

| part | weight | source |
|---|---|---|
| availability | 0.35 | share of the last 7 nights the watcher listed the model, rebuilt from `changes.jsonl` |
| probe pass rate | 0.30 | probe history over the same 7 nights |
| latency | 0.15 | median latency of passing probes; 10 s scores 0.5 |
| context length | 0.10 | log scale, 8k tokens = 0, 1M tokens = 1 |
| allow-list | 0.10 | 1 if the model is on the allow-list |

Ties break on model id, so the same inputs always give the same shortlist. If there is no `changes.jsonl`, only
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

Tests: `python3 -m pytest tests/test_freeway.py`.

## Not in v1

- No routing hook. A later version may let `sb` pick the top routable model for a job already submitted as free
  with public text and no model named. That job still has to pass every rule above.
- Groq models are not in the watcher feed yet, so they are not ranked. The policy table already carries a Groq row
  so the tier is known when they arrive.
- Venice has no free API tier and Chutes lists no free models tonight, so neither is ranked.

See `TERMS_CHECK.md` for what each provider's terms say about publishing model names, scores and short doc quotes,
and about running the probe.
