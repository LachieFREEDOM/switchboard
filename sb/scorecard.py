"""Learned scorecard (roadmap step 8): success, p50/p90 latency, tokens and acceptance per backend x kind, built only
from job history (jobs/*/meta.json). No AI.

Routing use is behind policy flag `scorecard_routing` (default off). When on, route() keeps the pinned backends
(cursor_cloud, script) first, then orders the other ELIGIBLE backends of the static chain by score; skipped backends
keep their skip reason. A forced --backend is never reordered. Nothing is added to or removed from a chain.

score = smoothed success x smoothed acceptance (Laplace +1/+2). Conservative: starting from the static order, two
adjacent eligible backends swap only when BOTH have >= MIN_N attempts for this kind and the later one scores higher
(ties: lower p50 latency, then more daily-cap headroom). Thin data never overrides the static order.
Acceptance is a proxy (there is no explicit owner feedback yet): a done job counts as accepted unless the same
submitter re-sent the same prompt (same forced backend or none) after it finished, within 24 h, or the job was later
marked superseded.
"""
import hashlib, json, os, time
from .fsutil import write_json_atomic

PINNED = ("cursor_cloud", "script")
MIN_N = 5  # a backend x kind needs this many attempts before it may overtake (or be overtaken by) another
RESEND_S = 86400
CACHE_S = 3600


def pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs); k = (len(xs) - 1) * q; f = int(k); c = min(f + 1, len(xs) - 1)
    return round(xs[f] + (xs[c] - xs[f]) * (k - f), 1)


def load_jobs(root):
    out = []
    jd = os.path.join(root, "jobs")
    for jid in sorted(os.listdir(jd)) if os.path.isdir(jd) else []:
        d = os.path.join(jd, jid)
        try:
            m = json.load(open(os.path.join(d, "meta.json")))
        except (OSError, ValueError):
            continue
        try:
            m["_phash"] = hashlib.sha256(open(os.path.join(d, "prompt.md"), "rb").read()).hexdigest()[:16]
        except OSError:
            m["_phash"] = None
        try:
            m["_superseded"] = open(os.path.join(d, "RESULT.md"), errors="replace").read(40).lstrip().lower().startswith("superseded")
        except OSError:
            m["_superseded"] = False
        out.append(m)
    return out


def _accepted(m, by_key):
    if m.get("_superseded"):
        return False
    key = ((m.get("submitter") or "").lower(), m.get("_phash"))
    fin = m.get("finished") or m["created"]
    return not any(o["id"] != m["id"] and o.get("backend") == m.get("backend") and 0 < o["created"] - fin < RESEND_S
                   for o in by_key.get(key, []))


def build(jobs, before=None):
    """{'backend|kind': stats} from CLI attempts of jobs created before `before` (all if None)."""
    js = [m for m in jobs if before is None or m.get("created", 0) < before]
    by_key = {}
    for m in js:
        by_key.setdefault(((m.get("submitter") or "").lower(), m.get("_phash")), []).append(m)
    acc = {}
    for m in js:
        for a in m.get("attempts") or []:
            b = str(a.get("backend") or "")
            if not b or b.startswith("agent:") or b == "cursor_cloud":
                continue
            r = acc.setdefault(f"{b}|{m['kind']}", {"n": 0, "ok": 0, "secs": [], "tokens": [], "acc_n": 0, "acc_ok": 0})
            r["n"] += 1
            if a.get("ok"):
                r["ok"] += 1; r["secs"].append(float(a.get("seconds") or 0))
                if a.get("tokens"):
                    r["tokens"].append(int(a["tokens"]))
                if m.get("status") == "done" and m.get("backend_used") == b:
                    r["acc_n"] += 1; r["acc_ok"] += _accepted(m, by_key)
    out = {}
    for k, r in acc.items():
        succ = (r["ok"] + 1) / (r["n"] + 2); accept = (r["acc_ok"] + 1) / (r["acc_n"] + 2)
        out[k] = {"n": r["n"], "ok": r["ok"], "success": round(r["ok"] / r["n"], 3), "p50_s": pct(r["secs"], .5),
                  "p90_s": pct(r["secs"], .9), "tokens_avg": round(sum(r["tokens"]) / len(r["tokens"])) if r["tokens"] else None,
                  "accepted": r["acc_ok"], "acceptance_n": r["acc_n"], "score": round(succ * accept, 4)}
    return out


def _key(card, b, kind, headroom):
    s = card.get(f"{b}|{kind}")
    if not s or s["n"] < MIN_N:
        return None
    return (s["score"], -(s["p50_s"] if s["p50_s"] is not None else float("inf")), headroom.get(b, 0))


def rank(eligible, kind, card, headroom=None):
    """Order eligible backend names: pinned first (static order), then the static order with adjacent swaps where
    both backends have enough history and the later one is better (stable bubble pass)."""
    headroom = headroom or {}
    pinned = [b for b in eligible if b in PINNED]
    rest = [b for b in eligible if b not in PINNED]
    changed = True
    while changed:
        changed = False
        for i in range(len(rest) - 1):
            ka, kb = _key(card, rest[i], kind, headroom), _key(card, rest[i + 1], kind, headroom)
            if ka is not None and kb is not None and kb > ka:
                rest[i], rest[i + 1] = rest[i + 1], rest[i]; changed = True
    return pinned + rest


def load(root, now=None, max_age=CACHE_S):
    """Cached scorecard (state/scorecard.json, generated, atomic); rebuilt when older than max_age."""
    now = now or time.time(); p = os.path.join(root, "state", "scorecard.json")
    try:
        c = json.load(open(p))
        if now - c["built"] < max_age:
            return c["card"]
    except (OSError, ValueError, KeyError):
        pass
    card = build(load_jobs(root))
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        write_json_atomic(p, {"built": now, "card": card}, indent=1, sort_keys=True)
    except OSError:
        pass
    return card


def reorder(order, meta, policy, ledger, root, now=None):
    """Apply scorecard ranking to route()'s [(backend, skip)] list. Only called when policy.scorecard_routing is on."""
    if meta.get("backend"):
        return order
    eligible = [b for b, why in order if not why]
    caps = policy.get("daily_job_caps", {})
    head = {b: (caps[b] - ledger.jobs_today(b, now)) if caps.get(b) is not None else 0 for b in eligible}
    ranked = rank(eligible, meta["kind"], load(root, now), head)
    return [(b, None) for b in ranked] + [(b, why) for b, why in order if why]
