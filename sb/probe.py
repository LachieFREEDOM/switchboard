"""Capacity probe (roadmap step 6). Read-only, no model calls: every 10 min (cron) each backend's own status command is
run once and combined with the ledger into one state per backend:

  ok | low | blocked | disabled   (+ reset_at, reason, plan, daily window)

- disabled: the CLI reports a ToS / eligibility suspension (agy 17 Oct: "Eligibility check failed: PERMISSION_DENIED ...
  disabled ... for violation of Terms of Service"), or the ledger already holds a `disabled` block. The backend gets a
  long `disabled` ledger block, so route() skips it everywhere, and ONE alert is raised on the transition. Only
  `sb unblock BACKEND` (an owner action) clears it; the next probe re-disables it if the CLI still refuses.
- blocked: not signed in, an active quota/auth block in the ledger (reset = its blocked_until), or daily cap reached
  (reset = local midnight).
- low: >= LOW_FRAC of the daily job cap used today (reset = local midnight).
The CLIs do not expose 5-hour/weekly plan windows read-only, so `window` is the ledger's daily-cap headroom; `plan`
is filled where the status command names it (claude subscriptionType, codex ChatGPT login, grok.com).

Also merges the sign-in checks: the probe refreshes state/auth.json (the route() cache), and clears a stale `auth`
block once the CLI reports signed in again. Writes: state/backends.json (atomic, unique temp) and an append-only
state/probe_history.jsonl (for the weekly report)."""
import json, os, re, time, datetime as dt
from . import backends as B
from .fsutil import write_json_atomic, flocked
from .ledger import Ledger, TOS_RE

LOW_FRAC = 0.8
DISABLED_FOR_S = 3650 * 86400  # effectively until an owner runs `sb unblock`
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _midnight(now):
    d = dt.datetime.fromtimestamp(now).astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return (d + dt.timedelta(days=1)).timestamp()


def _plan(name, detail):
    d = (detail or "").lower()
    m = re.search(r'"subscriptiontype":\s*"([^"]+)"', d)
    if m:
        return m.group(1)
    if "logged in using chatgpt" in d:
        return "chatgpt"
    if "grok.com" in d:
        return "grok.com"
    return None


def classify(name, signed, detail, block, cap, used, now):
    """Pure: -> (state, reset_at, reason)."""
    if TOS_RE.search(detail or "") or (block or {}).get("kind") == "disabled":
        why = (block or {}).get("reason") if (block or {}).get("kind") == "disabled" else detail
        return "disabled", None, f"ToS/eligibility: {(why or '')[:160]}"
    if not signed:
        return "blocked", None, f"not signed in: {(detail or '')[:120]}"
    if block:
        return "blocked", block["blocked_until"], f"{block.get('kind')}: {(block.get('reason') or '')[:120]}"
    if cap is not None and used >= cap:
        return "blocked", _midnight(now), f"daily cap {cap} reached"
    if cap is not None and cap > 0 and used >= LOW_FRAC * cap:
        return "low", _midnight(now), f"{used}/{cap} daily jobs used"
    return "ok", None, ""


def probe(root, policy, adapters=None, now=None, alert_fn=None):
    """One pass over every adapter. Returns {backend: record}."""
    from .deadline import alert as _alert
    adapters = adapters or B.ADAPTERS; now = now or time.time(); alert_fn = alert_fn or _alert
    sd = os.path.join(root, "state"); os.makedirs(sd, exist_ok=True)
    L = Ledger(sd); out_p = os.path.join(sd, "backends.json")
    try:
        prev = json.load(open(out_p)).get("backends", {})
    except (OSError, ValueError):
        prev = {}
    caps = policy.get("daily_job_caps", {}); res = {}
    for name, ad in adapters.items():
        try:
            signed, detail = ad.signed_in(os.path.join(sd, "auth.json"), now=now, force=True)
        except Exception as e:  # a broken CLI must not stop the probe
            signed, detail = False, f"probe error: {type(e).__name__}: {e}"
        detail = EMAIL_RE.sub("<email>", " ".join(str(detail).split()))[:200]
        plan = _plan(name, detail)
        if signed and not plan and getattr(ad, "plan_in_status", False) and ad.binary and B.which(ad.binary):
            plan = _plan(name, B._probe([B.which(ad.binary)] + ad.auth_argv[1:], ad.extra_env())[1])  # parsed, never stored
        blk = L.blocked(name, now)
        if signed and blk and blk.get("kind") == "auth" and not TOS_RE.search(detail):
            L.clear(name); blk = None  # signed in again: the old auth block is stale
        cap = caps.get(name); used = L.jobs_today(name, now)
        state, reset, why = classify(name, signed, detail, blk, cap, used, now)
        if state == "disabled" and not (blk and blk.get("kind") == "disabled"):
            L.block(name, now + DISABLED_FOR_S, why, "disabled", now=now)
        if state == "disabled" and (prev.get(name) or {}).get("state") != "disabled":
            alert_fn(root, "DISABLED", "-", f"backend {name} disabled ({why}); routing to it stopped. "
                     f"Owner action needed; `sb unblock {name}` after it is resolved")
        res[name] = {"state": state, "signed_in": bool(signed), "plan": plan, "reset_at": reset,
                     "reason": why, "window": {"daily_cap": cap, "used_today": used,
                                               "remaining": None if cap is None else max(0, cap - used),
                                               "resets_at": _midnight(now)},
                     "detail": detail[:160]}
    with flocked(out_p + ".lock"):
        write_json_atomic(out_p, {"probed_at": now, "backends": res}, indent=1, sort_keys=True)
        with open(os.path.join(sd, "probe_history.jsonl"), "a") as f:
            f.write(json.dumps({"ts": round(now, 1), "states": {b: r["state"] for b, r in res.items()}}) + "\n")
    return res


def load(root):
    try:
        return json.load(open(os.path.join(root, "state", "backends.json")))
    except (OSError, ValueError):
        return None


def fmt_table(snap):
    if not snap:
        return "no probe yet (run tools/capacity_probe.py)"
    f = lambda t: dt.datetime.fromtimestamp(t).strftime("%a %H:%M") if t else "-"
    lines = [f"backends (probed {f(snap['probed_at'])}):"]
    for b, r in sorted(snap["backends"].items()):
        w = r["window"]; win = f"{w['used_today']}/{w['daily_cap']}" if w["daily_cap"] is not None else f"{w['used_today']}/-"
        lines.append(f"  {b:<13} {r['state'].upper():<9} reset {f(r['reset_at']):<10} plan {r.get('plan') or '-':<9} "
                     f"today {win:<8} {r['reason'][:90]}")
    return "\n".join(lines)
