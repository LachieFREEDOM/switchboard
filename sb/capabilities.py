"""Deterministic capability selection: keyword rules over registry.json. No AI.

plan(meta, prompt, policy, ledger) -> {
  agent: {name, reason} | None,          # chosen agent backend (dispatch) if any
  order: [(backend, skip_reason|None)],  # CLI fallback chain after affinity reordering
  caps: {backend: [{name, hits, inject}]},  # top capabilities per backend (injected into the prompt)
  suggestions: [str], reasons: [str] }
"""
import json, os, re

MAX_CAPS = 3


def load_registry(root):
    from .paths import config_file
    path = config_file(root, "registry")
    with open(path) as f:
        entries = json.load(f)["entries"]
    from .agents import load_agents
    for a in load_agents(root).values():  # agents.json: one entry per agent/harness
        e = dict(a); e["available"] = a.get("status") == "live"; e["backend"] = "agent:" + a["name"]
        entries.append(e)
    return entries


def hits(entry, text):
    out = []
    for k in entry.get("keywords") or []:
        if re.search(r"(?<![a-z0-9])" + re.escape(k.lower()) + r"(?![a-z0-9])", text):
            out.append(k)
    return out


def _agent_cfg(policy):
    return policy.get("agents") or {}


def choose_agent(meta, text, reg, policy, ledger):
    """Returns ({name, reason} | None, [suggestions]). Rules, in order:
    1. --agent NAME forces that agent (must be status live).
    2. --studio proposes RELAY, then plan compares it with the direct Studio CLIs.
    3. --no-agents, or agents.send_enabled false -> no auto agent (suggestions only).
    4. An agent with auto=true whose kinds include the job kind and whose keyword hits >= its deep_score_min
       (policy agents.<name>.deep_score_min, default 3) is chosen unless the ledger blocks it (capacity error cooldown)
       or an optional agents.<name>.daily_cap is used up.
    Agents with auto=false (specialist agents) are only suggested. Planned agents are never routable."""
    cfg = _agent_cfg(policy); sugg = []
    byname = {e["name"]: e for e in reg if e["type"] in ("agent", "harness")}
    if meta.get("agent"):
        n = meta["agent"]
        if n not in byname:
            raise ValueError(f"unknown agent {n}; known: {', '.join(byname)}")
        if not byname[n].get("available"):
            raise ValueError(f"agent {n} is {byname[n].get('status')}: {byname[n].get('bridge', {}).get('needs', 'bridge not built')}")
        return {"name": n, "reason": "forced with --agent"}, sugg
    if meta.get("studio") and not meta.get("backend"):
        return {"name": "relay", "reason": "--studio: eligible for Studio files/services; compared on task fit and pool headroom"}, sugg
    if meta.get("backend"):
        return None, sugg
    for n, e in byname.items():
        h = hits(e, text)
        if h and e.get("available") and e.get("auto") is False:
            sugg.append(f"{n} matches ({', '.join(h)}): consider --agent {n} ({e['when_to_use']})")
    for n, e in byname.items():
        if not (e.get("available") and e.get("auto") and meta["kind"] in (e.get("kinds") or [])):
            continue
        h = hits(e, text); acfg = cfg.get(n, {}); need = int(acfg.get("deep_score_min", 3))
        if len(h) < need:
            if h:
                sugg.append(f"{n}: {len(h)} signal(s) < {need}; CLIs are enough")
            continue
        blk = ledger.blocked("agent:" + n)
        cap = acfg.get("daily_cap"); used = ledger.jobs_today("agent:" + n)
        if meta.get("no_agents"):
            sugg.append(f"{n} matches ({', '.join(h)}) but --no-agents was given")
        elif not cfg.get("send_enabled"):
            sugg.append(f"{n} matches ({', '.join(h)}) but agent sending is disabled; --agent {n} builds the envelope only")
        elif blk:
            sugg.append(f"{n} matches but is cooling down after a capacity error until {blk.get('until_local', blk.get('blocked_until'))}; using CLIs")
        elif cap is not None and used >= int(cap):
            sugg.append(f"{n} matches but its daily cap {cap} is used; using CLIs")
        else:
            return {"name": n, "reason": f"{e['when_to_use']} ({len(h)} signals: {', '.join(h)}); {used} sent today"}, sugg
    return None, sugg


def plan(meta, prompt, policy, ledger, route_fn, root, check_auth=True):
    reg = load_registry(root)
    text = (prompt or "").lower()
    reasons = []
    agent, sugg = choose_agent(meta, text, reg, policy, ledger)
    order = route_fn(meta, policy, ledger, check_auth=check_auth)
    caps_all = [e for e in reg if e.get("available") and e["type"] in ("skill", "plugin", "mcp", "tool")
                and e.get("cost_class") != "metered" and e.get("inject")]
    matched = []
    for e in caps_all:
        h = hits(e, text)
        if h:
            matched.append((e, h))
    caps = {}
    for b, _ in order:
        lst = [{"name": e["name"], "hits": h, "inject": e["inject"], "score": len(h)} for e, h in matched if b in (e.get("for_backends") or [])]
        lst.sort(key=lambda c: (-c["score"], c["name"]))
        caps[b] = lst[:MAX_CAPS]
    for e, h in matched:
        if e.get("for_backends") == [] and e.get("available"):
            sugg.append(f"bot-side capability {e['name']} matches ({', '.join(h)}): {e['when_to_use']} [{e['runs_on']}]")
    from . import pools
    affinities = {b: sum(c['score'] for c in cs if not c['name'].startswith('tool:')) for b,cs in caps.items()}
    order, pool_reasons = pools.reorder(order, meta, policy, ledger, prompt, affinities)
    reasons.extend(pool_reasons)
    if meta.get("freeway"):  # Freeway free picks stay first; its reasons explain the pick (or why none)
        from .core import freeway_front
        order = freeway_front(order, meta)
        reasons.extend(meta["freeway"].get("reasons") or [])
    if meta.get('studio') and not meta.get('backend') and not meta.get('agent'):
        candidates = [(b,w) for b,w in order if not w]
        relay_block = ledger.blocked('agent:relay')
        if relay_block:
            agent = None
        if not relay_block and agent:
            candidates.append(('agent:relay', None))
        ranked, _ = pools.reorder(candidates, meta, policy, ledger, prompt, affinities)
        if ranked and ranked[0][0] != 'agent:relay':
            agent = None
        reasons.append('Studio selection uses task fit, quality and shared pool headroom; no fixed preference order.')
    if agent:
        reasons.insert(0, f"agent {agent['name']}: {agent['reason']}")
    return {"agent": agent, "order": order, "caps": caps, "suggestions": sugg, "reasons": reasons}


def caps_block(caps):
    if not caps:
        return ""
    lines = "\n".join(f"- {c['inject']}" for c in caps)
    return "\n\nCapabilities selected by the switchboard for this job (use them where they fit; skip if not relevant):\n" + lines + "\n"
