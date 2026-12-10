#!/usr/bin/env python3
"""Freeway router: which free models an eligible job may try, in order. Pure functions, no network, no AI.

A job is eligible only when it is marked public text, has no pinned backend or model, is not an agent, studio, script
or fan-out job, carries no injected secrets, and every path it touches passes the switchboard's private-path guard
(sb.backends.free_model_refusal). Anything else gets no free pick and the job keeps its normal route. A ZDR or
no-training tier never changes any of that: tiers describe what a provider says about retention, nothing more.

Picks come from shortlist.json written by rank.py: by_kind[<kind>].picks, already restricted to allow-listed models
in pick order (OpenCode first, Groq second, then by score). The router re-checks the allow-list, drops models that
never passed that kind's probe, and refuses the whole shortlist when it is older than `stale_hours` or missing.
"""
import datetime, json, os

STALE_HOURS = 36
KIND_MAP = {"coding": "coding", "research": "research", "long_context": "research", "file": "file"}
DEFAULTS = {"enabled": False, "shortlist": "state/freeway/shortlist.json", "stale_hours": STALE_HOURS,
            "kinds": ["coding", "research", "long_context", "file"], "max_free_attempts": 2,
            "attempt_timeout_minutes": 10, "require_probe_pass": True}
PINNED_KEYS = ("backend", "model", "agent", "studio", "cmd", "fanout")  # any of these set: Freeway stays out


def settings(policy):
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in (policy.get("freeway") or {}).items() if not k.startswith("_")})
    return cfg


def load_shortlist(path):
    """Parsed shortlist or None when the file is missing or unreadable."""
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def age_hours(shortlist, now=None):
    stamp = (shortlist or {}).get("ranked_at") or (shortlist or {}).get("generated_at")
    if not stamp:
        return None
    try:
        t = datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if t.tzinfo is None:
        t = t.replace(tzinfo=datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    return (now - t).total_seconds() / 3600.0


def _passes(entry):
    try:
        return int(str(entry.get("probe_pass", "0/0")).split("/")[0]) > 0
    except ValueError:
        return False


def allowlist(policy):
    fm = policy.get("free_models") or {}
    return {m for k, v in fm.items() if not k.startswith("_") and k != "private_ok" and isinstance(v, list) for m in v}


def picks(shortlist, kind, policy, now=None):
    """({"picks": [{"backend", "model", "score", "probe_pass"}], "reasons": [str], "kind": probe kind}).
    An empty picks list always comes with a reason, so `sb route` can say why no free model was offered."""
    cfg = settings(policy)
    reasons = []
    if kind not in cfg["kinds"]:
        return {"picks": [], "reasons": [f"Freeway: kind {kind} is not in policy freeway.kinds"], "kind": None}
    fkind = KIND_MAP.get(kind)
    if shortlist is None:
        return {"picks": [], "reasons": ["Freeway: no shortlist file (run freeway/probe.py then freeway/rank.py); "
                                        "free models skipped"], "kind": fkind}
    age = age_hours(shortlist, now)
    if age is None or age > float(cfg["stale_hours"]):
        return {"picks": [], "reasons": [f"Freeway: shortlist is stale ({'unknown age' if age is None else f'{age:.1f} h old'}, "
                                        f"limit {cfg['stale_hours']} h); free models skipped"], "kind": fkind}
    allow = allowlist(policy)
    out = []
    for e in ((shortlist.get("by_kind") or {}).get(fkind) or {}).get("picks") or []:
        m = e.get("model") or ""
        backend = e.get("provider") or m.split("/")[0]
        if m not in allow:
            reasons.append(f"Freeway: {m} is not allow-listed in policy free_models; skipped")
            continue
        if cfg["require_probe_pass"] and not _passes(e):
            reasons.append(f"Freeway: {m} never passed the {fkind} probe; skipped")
            continue
        out.append({"backend": backend, "model": m, "score": e.get("score"), "probe_pass": e.get("probe_pass")})
    if not out:
        reasons.append(f"Freeway: no routable free model for kind {fkind}; normal route only")
    else:
        reasons.insert(0, "Freeway pick for kind %s (shortlist %.1f h old): %s" % (
            fkind, age, ", ".join(f"{p['backend']} {p['model']} ({p['score']}, probe {p['probe_pass']})" for p in out)))
    return {"picks": out, "reasons": reasons, "kind": fkind}


def for_job(meta, policy, root, refusal_fn, free_backends, now=None):
    """Freeway plan for one switchboard job, or None when Freeway must stay out (disabled, not public text, pinned,
    agent/studio/script/fan-out). refusal_fn(job, policy, backend) is sb.backends.free_model_refusal: secrets and
    private paths refuse every free model, --public-text or not.
    Result: {"models": {backend: [model, ...]}, "order": [backend, ...], "reasons": [...], "picks": [...]}."""
    cfg = settings(policy)
    if not cfg.get("enabled") or not meta.get("public_text"):
        return None
    if any(meta.get(k) for k in PINNED_KEYS):
        return None
    if meta.get("secrets"):
        return {"models": {}, "order": [], "picks": [], "reasons": ["Freeway: --secrets job; free models never allowed"]}
    if meta.get("requires_notion") or meta.get("offline_notion"):
        return {"models": {}, "order": [], "picks": [],
                "reasons": ["Freeway: Notion job; private data never goes to a free model"]}
    path = cfg["shortlist"]
    if not os.path.isabs(path):
        path = os.path.join(root, path)
    res = picks(load_shortlist(path), meta.get("kind"), policy, now)
    models, order, kept = {}, [], []
    for p in res["picks"]:
        b = p["backend"]
        if b not in free_backends:
            res["reasons"].append(f"Freeway: {p['model']} has no free backend adapter ({b}); skipped")
            continue
        reason = refusal_fn(dict(meta, backend=b, model=p["model"]), policy, b)
        if reason:
            # Private path, secrets or allow-list refusal: it applies to every free model, so stop here.
            return {"models": {}, "order": [], "picks": [], "reasons": [f"Freeway: refused, {reason}"]}
        models.setdefault(b, []).append(p["model"])
        if b not in order:
            order.append(b)
        kept.append(p)
    res.update(models=models, order=order, picks=kept)
    return res
