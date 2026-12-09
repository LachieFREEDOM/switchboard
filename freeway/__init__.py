"""Freeway: rank free models for jobs that are already pinned to free and carry public text only.

v1 ranks only. Nothing here routes a job. Inputs are the free-model watcher's output (tools/free_models_watch.py),
the hand-kept policy table (free_data_policy.json), nightly probe scores and an allow-list.

Hard rules (also in README.md; every script in this package keeps them):
- Public text only. Freeway is only for jobs already pinned to free with public text.
- It never touches jobs on a paid key or jobs pinned to a model by hand.
- A ZDR or no-training tier never clears private data. Private data never goes to a free model.
- OpenCode is the default provider, Groq the secondary.
- The allow-list gates routing: a model off the allow-list may be ranked but is never routable.
- No AI in the nightly path: the probe checks a fixed answer by regex and the ranker is arithmetic.
"""
