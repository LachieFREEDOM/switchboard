#!/usr/bin/env python3
"""No-AI guard (RSI, 2026-10-14, after job 20261014-180943-b4f543).
1) providers: alias for the capacity probe (sb/probe.py, cron every 10 min); reports the research-route backends.
2) stale: REMOVED 2026-10-17. Stale agent jobs are handled by sb/deadline.py only (run by the worker every 5 min).
Writes <root>/state/guard_status.json and appends failures to state/alerts.log. Exit 1 on any failure."""
import sys, os, json, time, glob, datetime as dt
ROOT = os.environ.get("SB_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
from sb import backends as B
from sb.core import load_policy
pol = load_policy(ROOT); now = time.time(); fails = []; report = {"at": dt.datetime.now().isoformat(timespec="seconds")}
mode = sys.argv[1] if len(sys.argv) > 1 else "all"
if mode == "stale":  # old cron entry: a no-op so it cannot double-alert
    print("stale mode removed: sb/deadline.py (worker) is the one stale-job check"); sys.exit(0)
if mode in ("all", "providers"):  # 2026-10-17: one sign-in check, the capacity probe (sb/probe.py); this is a compat alias
    from sb import probe as P
    snap = P.probe(ROOT, pol); prov = {}
    for b in pol["routes"]["research"]:
        r = snap.get(b, {}); prov[b] = {"ok": r.get("state") in ("ok", "low"), "detail": r.get("reason", "")[:200]}
        if not prov[b]["ok"]: fails.append(f"research provider {b} {r.get('state')}: {r.get('reason', '')[:150]}")
    report["providers"] = prov
    if not any(v["ok"] for v in prov.values()): fails.append("NO research provider passes")
report["fails"] = fails
os.makedirs(f"{ROOT}/state", exist_ok=True)
from sb.fsutil import write_json_atomic
write_json_atomic(f"{ROOT}/state/guard_status.json", report, indent=1)
if fails:
    with open(f"{ROOT}/state/alerts.log", "a") as f:
        for x in fails: f.write(f"{report['at']} ALERT {x}\n")
print(json.dumps(report, indent=1)); sys.exit(1 if fails else 0)
