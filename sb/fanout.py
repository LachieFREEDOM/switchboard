"""Research fan-out: pick N backends with headroom, concatenate their answers, optionally one free-model merge.

Headroom is daily-cap remaining and not blocked. The static route order breaks ties. script and cursor_cloud
are never fan-out targets. The merge pass uses the free opencode model and does not add a backend to any route.
"""
import time

SKIP = ("script", "cursor_cloud")
MERGE_BACKEND = "opencode"


def headroom(name, ledger, policy, now=None):
    """Jobs still allowed today. 0 when the backend is blocked or the daily cap is spent."""
    now = time.time() if now is None else now
    if ledger.blocked(name, now):
        return 0
    cap = (policy.get("daily_job_caps") or {}).get(name)
    if cap is None:
        return 10 ** 9
    return max(0, int(cap) - ledger.jobs_today(name, now))


def select(order, n, ledger, policy, now=None):
    """Up to n eligible backends, most headroom first, route order as the tie-break."""
    ranked = []
    for i, (b, skip) in enumerate(order):
        if skip or b in SKIP:
            continue
        h = headroom(b, ledger, policy, now)
        if h <= 0:
            continue
        ranked.append((-h, i, b))
    ranked.sort()
    return [b for _, _, b in ranked[:n]]


def concatenate(parts):
    """parts: [(backend, text), ...] in pick order."""
    chunks = []
    for b, text in parts:
        chunks.append(f"## {b}\n\n{(text or '').strip()}\n")
    return "\n".join(chunks).rstrip() + "\n"


def merge_prompt(body):
    return (
        "Merge these independent research notes into one answer. "
        "Keep the points they agree on, note real disagreements, and do not add facts that are not in the notes.\n\n"
        + body
    )
