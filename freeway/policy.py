"""Data-policy tiers for free models, read from the hand-kept free_data_policy.json.

A model gets a tier only from a sourced row: a provider doc URL, a short verbatim quote and the date it was checked.
Any model without a row is non_private. A ZDR or no-training tier says what the provider claims; it never clears
private data for a free model (public text only, always).
"""
import json, os

TIERS = ("zdr", "no_training", "non_private")
DEFAULT_TIER = "non_private"
DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "free_data_policy.json")
REQUIRED = ("provider", "model_ids", "tier", "doc_url", "quote", "checked_on")


def load(path=DEFAULT_PATH):
    with open(path) as f:
        rows = json.load(f)["rows"]
    for r in rows:
        missing = [k for k in REQUIRED if not r.get(k)]
        if missing:
            raise ValueError(f"policy row {r.get('model_ids')} missing {missing}")
        if r["tier"] not in TIERS:
            raise ValueError(f"policy row {r['model_ids']} has unknown tier {r['tier']!r}")
        if len(r["quote"].split()) >= 50:
            raise ValueError(f"policy row {r['model_ids']} quote is 50 words or more")
    return rows


def lookup(model_id, rows):
    """(tier, row) for an exact model id. No row, no tier: unknown models are non_private."""
    for r in rows:
        if model_id in r["model_ids"]:
            return r["tier"], r
    return DEFAULT_TIER, None
