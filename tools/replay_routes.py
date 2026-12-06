#!/usr/bin/env python3
"""Replay past jobs: static routes vs scorecard routing (roadmap step 8). No AI, no model calls, changes nothing.

For every finished, auto-routed CLI job (not forced with --backend/--agent/--studio, not handed to an agent):
- eligible = the backends that were eligible when the job ran (meta.plan.order), else the static chain;
- static pick = the first eligible; scorecard pick = sb.scorecard.rank() with a scorecard built ONLY from jobs created
  before this one (causal: no peeking at the job's own outcome or later jobs);
- expected success of a pick = that backend x kind's smoothed success over the whole history;
- observed = the real outcome when the pick was actually tried in that job (often only the static pick was).

  tools/replay_routes.py [--json] [--since YYYY-MM-DD]
"""
import argparse, datetime as dt, json, os, statistics, sys
def _policy_file(root):
    for n in ("policy.json", "policy.example.json"):
        if os.path.exists(os.path.join(root, n)):
            return os.path.join(root, n)
    return os.path.join(root, "policy.json")


ROOT = os.environ.get("SB_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb import scorecard as SC  # noqa: E402


def exp_success(card, b, kind):
    s = card.get(f"{b}|{kind}")
    return (s["ok"] + 1) / (s["n"] + 2) if s else 0.5


def replay(jobs, routes, since=None):
    full = SC.build(jobs)
    rows = []
    for m in sorted(jobs, key=lambda m: m.get("created", 0)):
        if since and m.get("created", 0) < since:
            continue
        if m.get("status") not in ("done", "failed") or m.get("backend") or m.get("agent") or m.get("studio"):
            continue
        if m.get("agent_now") or (m.get("plan") or {}).get("agent"):
            continue
        tried = {a["backend"]: bool(a.get("ok")) for a in m.get("attempts") or [] if not str(a.get("backend", "")).startswith("agent:")}
        if not tried:
            continue
        elig = [b for b in ((m.get("plan") or {}).get("order") or routes.get(m["kind"], [])) if b not in SC.PINNED]
        if not elig:
            continue
        static = elig[0]
        sc = SC.rank(elig, m["kind"], SC.build(jobs, before=m["created"]))[0]
        rows.append({"id": m["id"], "kind": m["kind"], "static": static, "scorecard": sc,
                     "exp_static": round(exp_success(full, static, m["kind"]), 3), "exp_scorecard": round(exp_success(full, sc, m["kind"]), 3),
                     "obs_static": tried.get(static), "obs_scorecard": tried.get(sc),
                     "p50_static": (full.get(f"{static}|{m['kind']}") or {}).get("p50_s"),
                     "p50_scorecard": (full.get(f"{sc}|{m['kind']}") or {}).get("p50_s")})
    n = len(rows)
    mean = lambda k: round(statistics.mean(r[k] for r in rows), 3) if rows else None
    obs = lambda k: [r[k] for r in rows if r[k] is not None]
    med = lambda k: (statistics.median([r[k] for r in rows if r[k] is not None]) if any(r[k] is not None for r in rows) else None)
    summ = {"jobs": n, "same_pick": sum(r["static"] == r["scorecard"] for r in rows),
            "expected_success_static": mean("exp_static"), "expected_success_scorecard": mean("exp_scorecard"),
            "observed_static": f"{sum(obs('obs_static'))}/{len(obs('obs_static'))}",
            "observed_scorecard": f"{sum(obs('obs_scorecard'))}/{len(obs('obs_scorecard'))}",
            "median_p50_s_static": med("p50_static"), "median_p50_s_scorecard": med("p50_scorecard")}
    summ["verdict"] = ("scorecard >= static" if n and summ["expected_success_scorecard"] >= summ["expected_success_static"]
                       else "scorecard < static" if n else "no replayable jobs")
    return summ, rows


def fmt(summ, rows):
    L = [f"Replay: {summ['jobs']} auto-routed CLI jobs; scorecard picks the same backend in {summ['same_pick']}."]
    L.append(f"  expected success  static {summ['expected_success_static']}  scorecard {summ['expected_success_scorecard']}")
    L.append(f"  observed (pick was tried)  static {summ['observed_static']}  scorecard {summ['observed_scorecard']}")
    L.append(f"  median p50 latency of pick  static {summ['median_p50_s_static']} s  scorecard {summ['median_p50_s_scorecard']} s")
    L.append(f"  verdict: {summ['verdict']}")
    diff = [r for r in rows if r["static"] != r["scorecard"]]
    if diff:
        L.append("  jobs where the pick differs:")
        L += [f"    {r['id']} {r['kind']:<12} static {r['static']} ({r['exp_static']}) -> scorecard {r['scorecard']} ({r['exp_scorecard']})" for r in diff]
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="static routes vs scorecard routing on past jobs (read-only)")
    ap.add_argument("--root", default=ROOT); ap.add_argument("--json", action="store_true"); ap.add_argument("--since")
    a = ap.parse_args(argv)
    routes = json.load(open(_policy_file(a.root)))["routes"]
    since = dt.datetime.fromisoformat(a.since).timestamp() if a.since else None
    summ, rows = replay(SC.load_jobs(a.root), routes, since)
    print(json.dumps({"summary": summ, "rows": rows}, indent=1) if a.json else fmt(summ, rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
