#!/usr/bin/env python3
"""Weekly switchboard review (review section 6). Hardcoded rules, no AI.

Reads jobs/*/meta.json (+ RESULT.md), state/ledger.jsonl, state/probe_history.jsonl, state/backends.json,
state/capacity.json, logs/supervisor.log and logs/worker.log, and writes reports/sb-week-YYYY-WW.md plus .json.
Proposed policy changes are printed as a diff and NEVER applied.

  tools/weekly_report.py               # the ISO week containing today
  tools/weekly_report.py --last        # the previous ISO week (Monday cron)
  tools/weekly_report.py --week 2026-42
"""
import argparse, collections, copy, datetime as dt, difflib, glob, hashlib, json, os, re, statistics, sys

def _policy_file(root):
    for n in ("policy.json", "policy.example.json"):
        if os.path.exists(os.path.join(root, n)):
            return os.path.join(root, n)
    return os.path.join(root, "policy.json")


ROOT = os.environ.get("SB_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb.ledger import QUOTA_RE, AUTH_RE, TOS_RE  # noqa: E402
from sb.fsutil import write_text_atomic  # noqa: E402

CAUSES = ("crash", "agent_no_reply", "agent_failed", "disabled", "quota", "auth", "timeout", "empty_output", "superseded", "other")
LOW_SUCCESS, MIN_N, CAP_DAYS = 0.70, 5, 3
EMPTY_HB_S = 10 ** 8  # "stale 1792137092s" = an empty/partial heartbeat read, not a real stall


def week_bounds(year, week):
    start = dt.datetime.fromisocalendar(year, week, 1).astimezone()
    return start.timestamp(), (start + dt.timedelta(days=7)).timestamp()


def pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs); k = (len(xs) - 1) * q; f = int(k)
    return round(xs[f] + (xs[min(f + 1, len(xs) - 1)] - xs[f]) * (k - f), 1)


def load_jobs(root):
    out = []
    for p in glob.glob(os.path.join(root, "jobs", "*", "meta.json")):
        try:
            m = json.load(open(p))
        except (OSError, ValueError):
            continue
        d = os.path.dirname(p)
        try:
            m["_result"] = open(os.path.join(d, "RESULT.md"), errors="replace").read()[:20000]
        except OSError:
            m["_result"] = ""
        try:
            m["_phash"] = hashlib.sha256(open(os.path.join(d, "prompt.md"), "rb").read()).hexdigest()[:16]
        except OSError:
            m["_phash"] = None
        out.append(m)
    return out


def sub(m):
    return (m.get("submitter") or "-").lower()


def forced(m):
    return bool(m.get("backend") or m.get("agent") or m.get("studio"))


def cause(m):
    t = (m.get("_result") or "") + "\n" + "\n".join(a.get("detail") or "" for a in m.get("attempts") or [])
    if re.match(r"\s*superseded", m.get("_result") or "", re.I):
        return "superseded"
    if re.search(r"worker crash|worker error|adapter exception|traceback", t, re.I):
        return "crash"
    if re.search(r"FAILED by switchboard deadline|no reply", t, re.I):
        return "agent_no_reply"
    if m.get("agent_now") and m["agent_now"] != "cursor_cloud":
        return "agent_failed"  # the agent answered: blocked or failed
    if TOS_RE.search(t):
        return "disabled"
    if QUOTA_RE.search(t):
        return "quota"
    if AUTH_RE.search(t):
        return "auth"
    if re.search(r"timeout", t, re.I):
        return "timeout"
    if re.search(r"empty output", t, re.I):
        return "empty_output"
    return "other"


def success_rate(jobs):
    fin = [m for m in jobs if m["status"] in ("done", "failed")]
    return (round(sum(m["status"] == "done" for m in fin) / len(fin), 3) if fin else None), len(fin)


def log_lines(path, t0, t1):
    out = []
    try:
        for line in open(path, errors="replace"):
            m = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})", line)
            if not m:
                continue
            ts = dt.datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}").astimezone().timestamp()
            if t0 <= ts < t1:
                out.append(line.rstrip("\n"))
    except OSError:
        pass
    return out


def build(root, year, week):
    t0, t1 = week_bounds(year, week); p0, _ = week_bounds(*(dt.date.fromtimestamp(t0 - 86400).isocalendar()[:2]))
    pol = json.load(open(_policy_file(root)))
    alljobs = load_jobs(root)
    jobs = sorted([m for m in alljobs if t0 <= m.get("created", 0) < t1], key=lambda m: m["created"])
    prev = [m for m in alljobs if p0 <= m.get("created", 0) < t0]
    day = lambda ts: dt.datetime.fromtimestamp(ts).strftime("%a %d %b")
    R = {"week": f"{year}-{week:02d}", "from": dt.datetime.fromtimestamp(t0).isoformat(), "to": dt.datetime.fromtimestamp(t1).isoformat(),
         "generated": dt.datetime.now().isoformat(timespec="seconds"), "jobs": len(jobs)}
    # 1. Volume
    R["volume"] = {"by_day": dict(collections.Counter(day(m["created"]) for m in jobs)),
                   "by_kind": dict(collections.Counter(m["kind"] for m in jobs)),
                   "by_submitter": dict(collections.Counter(sub(m) for m in jobs)),
                   "forced": sum(forced(m) for m in jobs), "auto_routed": sum(not forced(m) for m in jobs)}
    # 2. Outcomes
    sr, n = success_rate(jobs); psr, pn = success_rate(prev)
    fails = [m for m in jobs if m["status"] == "failed"]
    R["outcomes"] = {"by_status": dict(collections.Counter(m["status"] for m in jobs)),
                     "success_rate_excl_cancelled": sr, "finished": n, "last_week_success_rate": psr, "last_week_finished": pn,
                     "change_pts": round((sr - psr) * 100, 1) if sr is not None and psr is not None else None,
                     "failures_by_cause": {c: [m["id"] for m in fails if cause(m) == c] for c in CAUSES if any(cause(m) == c for m in fails)}}
    # 3. Backend x kind (from per-job attempts; skipped backends are not attempts)
    bk = collections.defaultdict(lambda: {"attempts": 0, "ok": 0, "secs": [], "tokens": 0, "fallback_hits": 0})
    for m in jobs:
        tried = [a for a in m.get("attempts") or [] if not str(a.get("backend", "")).startswith("agent:")]
        for i, a in enumerate(tried):
            r = bk[(a["backend"], m["kind"])]; r["attempts"] += 1; r["tokens"] += int(a.get("tokens") or 0)
            if a.get("ok"):
                r["ok"] += 1; r["secs"].append(float(a.get("seconds") or 0))
                if i > 0:
                    r["fallback_hits"] += 1
    ledger = []
    try:
        for line in open(os.path.join(root, "state", "ledger.jsonl")):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            ts = e.get("ts", 0)
            if isinstance(ts, str):  # a few early hand-written lines use ISO time
                try:
                    ts = dt.datetime.fromisoformat(ts).astimezone().timestamp()
                except ValueError:
                    continue
            if isinstance(ts, (int, float)) and t0 <= ts < t1:
                e["ts"] = ts; ledger.append(e)
    except OSError:
        pass
    starts = collections.Counter((e.get("backend"), day(e["ts"])) for e in ledger if e.get("event") == "start")
    caps = pol.get("daily_job_caps", {})
    cap_use = {}
    for b in sorted({b for b, _ in starts}):
        per_day = {d: c for (bb, d), c in starts.items() if bb == b}
        cap = caps.get(b)
        cap_use[b] = {"cap": cap, "max_day": max(per_day.values()), "days_at_cap": sum(c >= cap for c in per_day.values()) if cap else 0,
                      "starts": sum(per_day.values())}
    R["backend_kind"] = [{"backend": b, "kind": k, "attempts": r["attempts"], "success": round(r["ok"] / r["attempts"], 3),
                          "p50_s": pct(r["secs"], .5), "p90_s": pct(r["secs"], .9), "tokens": r["tokens"],
                          "fallback_hits": r["fallback_hits"]} for (b, k), r in sorted(bk.items())]
    R["cap_usage"] = cap_use
    # 4. Capacity
    hist = []
    try:
        hist = [json.loads(l) for l in open(os.path.join(root, "state", "probe_history.jsonl"))]
    except (OSError, ValueError):
        pass
    hist = [h for h in hist if t0 <= h["ts"] < t1]
    hours = collections.defaultdict(lambda: collections.Counter())
    for h, nxt in zip(hist, hist[1:] + [None]):
        span = min((nxt["ts"] if nxt else min(t1, h["ts"] + 600)) - h["ts"], 900) / 3600
        for b, s in h["states"].items():
            if s in ("blocked", "disabled"):
                hours[b][s] += span
    try:
        snap = json.load(open(os.path.join(root, "state", "backends.json")))
    except (OSError, ValueError):
        snap = None
    try:
        blocks = json.load(open(os.path.join(root, "state", "capacity.json")))
    except (OSError, ValueError):
        blocks = {}
    auth_alerts = collections.Counter(m.group(1) for l in log_lines(os.path.join(root, "state", "alerts.log"), t0, t1)
                                      for m in [re.search(r"provider (\w+) not authenticated|backend (\w+) disabled", l)] if m and m.group(1))
    R["capacity"] = {"probe_samples": len(hist),
                     "hours_blocked_or_disabled": {b: {k: round(v, 1) for k, v in c.items()} for b, c in hours.items()},
                     "sign_in_alerts_before_probe": dict(auth_alerts),
                     "current_blocks": {b: {"kind": v.get("kind"), "until": dt.datetime.fromtimestamp(v["blocked_until"]).isoformat(timespec="minutes"),
                                            "reason": (v.get("reason") or "")[:120]} for b, v in blocks.items()},
                     "last_probe": {"at": dt.datetime.fromtimestamp(snap["probed_at"]).isoformat(timespec="minutes"),
                                    "states": {b: r["state"] for b, r in snap["backends"].items()}} if snap else None}
    # 5. Agents
    ag = collections.defaultdict(lambda: {"dispatches": 0, "replies": 0, "reply_s": [], "chases": 0, "deadline_fails": 0})
    for m in jobs:
        if not m.get("agent_now"):
            continue
        r = ag[m["agent_now"]]; r["dispatches"] += 1; r["chases"] += bool(m.get("chase"))
        dl = "FAILED by switchboard deadline" in (m.get("_result") or "")
        r["deadline_fails"] += dl
        if m["status"] in ("done", "failed") and not dl and m.get("finished"):
            r["replies"] += 1; r["reply_s"].append(m["finished"] - (m.get("dispatched_at") or m["created"]))
    R["agents"] = {a: {"dispatches": r["dispatches"], "replies": r["replies"], "reply_p50_min": (round(pct(r["reply_s"], .5) / 60, 1) if r["reply_s"] else None),
                       "chases": r["chases"], "deadline_fails": r["deadline_fails"]} for a, r in sorted(ag.items())}
    # 6. Stability
    sup = log_lines(os.path.join(root, "logs", "supervisor.log"), t0, t1)
    kills = [int(m.group(1)) for l in sup for m in [re.search(r"heartbeat stale \((\d+)s\)", l)] if m]
    wl = log_lines(os.path.join(root, "logs", "worker.log"), t0, t1)
    groups = collections.defaultdict(list)  # same prompt sent on purpose to different forced backends is not a duplicate
    for m in jobs:
        wd = m.get("workdir") or ""
        groups[(sub(m), m["_phash"], "" if "/jobs/" in wd else wd, m.get("backend"), m.get("agent"), m.get("model"))].append(m)
    dups = []
    for g in groups.values():
        for a, b in zip(g, g[1:]):
            if b["created"] - a["created"] < 600 and a["_phash"]:
                dups.append([a["id"], b["id"]])
    R["stability"] = {"supervisor_starts": sum("supervisor start" in l for l in sup), "worker_starts": sum("worker start pid" in l for l in sup),
                      "watchdog_kills": len(kills), "kills_empty_heartbeat": sum(k >= EMPTY_HB_S for k in kills),
                      "kills_real_stall": sum(k < EMPTY_HB_S for k in kills), "recovered_jobs": sum(1 for m in jobs if m.get("recovered")),
                      "recoveries": sum(int(m.get("recovered") or 0) for m in jobs),
                      "worker_exceptions": sum(bool(re.search(r"crashed|failed:|Traceback", l)) for l in wl),
                      "duplicate_submits": dups}
    # 7. Adoption
    R["adoption"] = {s: {"jobs": c, "success_rate": success_rate([m for m in jobs if sub(m) == s])[0]}
                     for s, c in collections.Counter(sub(m) for m in jobs).most_common()}
    # 8. Proposed rules (never applied)
    newpol = copy.deepcopy(pol); props = []
    for row in R["backend_kind"]:
        chain = newpol["routes"].get(row["kind"], [])
        if row["attempts"] >= MIN_N and row["success"] < LOW_SUCCESS and row["backend"] in chain:
            i = chain.index(row["backend"])
            if i < len(chain) - 1:
                chain[i], chain[i + 1] = chain[i + 1], chain[i]
                props.append(f"routes.{row['kind']}: move {row['backend']} down one place (success {row['success']:.0%}, n={row['attempts']})")
    for b, u in cap_use.items():
        if u["days_at_cap"] >= CAP_DAYS:
            props.append(f"daily_job_caps.{b}: cap {u['cap']} hit on {u['days_at_cap']} days; raise it or flag (not changed in the diff)")
    diff = "".join(difflib.unified_diff(json.dumps(pol["routes"], indent=1).splitlines(True), json.dumps(newpol["routes"], indent=1).splitlines(True),
                                        "policy.json routes (current)", "policy.json routes (proposed)"))
    R["proposals"] = {"rules": props, "routes_diff": diff, "applied": False}
    return R


def render(R):
    o = R["outcomes"]; s = R["stability"]
    L = [f"# Switchboard week {R['week']}", f"{R['from'][:10]} to {R['to'][:10]} · {R['jobs']} jobs · generated {R['generated']} (no AI)", "",
         "## 1. Volume", f"- By day: " + ", ".join(f"{k} {v}" for k, v in R["volume"]["by_day"].items()),
         f"- By kind: " + ", ".join(f"{k} {v}" for k, v in sorted(R["volume"]["by_kind"].items(), key=lambda x: -x[1])),
         f"- By submitter: " + ", ".join(f"{k} {v}" for k, v in sorted(R["volume"]["by_submitter"].items(), key=lambda x: -x[1])),
         f"- Forced {R['volume']['forced']}, auto-routed {R['volume']['auto_routed']}", "",
         "## 2. Outcomes", "- " + ", ".join(f"{k} {v}" for k, v in o["by_status"].items()),
         f"- Success (excl. cancelled): {o['success_rate_excl_cancelled']:.0%} of {o['finished']}" if o["success_rate_excl_cancelled"] is not None else "- Success: n/a",
         f"- Last week: " + (f"{o['last_week_success_rate']:.0%} of {o['last_week_finished']} (change {o['change_pts']:+} pts)" if o["last_week_success_rate"] is not None else "no finished jobs"),
         "- Failures by cause: " + (", ".join(f"{c} {len(ids)}" for c, ids in o["failures_by_cause"].items()) or "none"), "",
         "## 3. Backend x kind", "| backend | kind | attempts | success | p50 s | p90 s | tokens | fallback hits |", "|---|---|---|---|---|---|---|---|"]
    L += [f"| {r['backend']} | {r['kind']} | {r['attempts']} | {r['success']:.0%} | {r['p50_s'] if r['p50_s'] is not None else '-'} | "
          f"{r['p90_s'] if r['p90_s'] is not None else '-'} | {r['tokens']} | {r['fallback_hits']} |" for r in R["backend_kind"]]
    L += ["", "Cap usage (ledger starts): " + "; ".join(f"{b} max {u['max_day']}/day of {u['cap']} ({u['days_at_cap']} days at cap)" for b, u in R["cap_usage"].items()), "",
          "## 4. Capacity", f"- Probe samples this week: {R['capacity']['probe_samples']} (probe started 17 Oct 2026)"]
    L += [f"- {b}: " + ", ".join(f"{k} {v} h" for k, v in c.items()) for b, c in R["capacity"]["hours_blocked_or_disabled"].items()]
    if R["capacity"]["sign_in_alerts_before_probe"]:
        L.append("- Sign-in/disable alerts: " + ", ".join(f"{b} {n}" for b, n in R["capacity"]["sign_in_alerts_before_probe"].items()))
    L += [f"- Current block: {b} {v['kind']} until {v['until']} ({v['reason']})" for b, v in R["capacity"]["current_blocks"].items()] or ["- No current blocks"]
    if R["capacity"]["last_probe"]:
        lp = R["capacity"]["last_probe"]; L.append(f"- Last probe {lp['at']}: " + ", ".join(f"{b} {s_}" for b, s_ in sorted(lp["states"].items())))
    L += ["", "## 5. Agents", "| agent | dispatches | replies | reply p50 min | chases | deadline fails |", "|---|---|---|---|---|---|"]
    L += [f"| {a} | {r['dispatches']} | {r['replies']} | {r['reply_p50_min'] if r['reply_p50_min'] is not None else '-'} | {r['chases']} | {r['deadline_fails']} |" for a, r in R["agents"].items()]
    L += ["", "## 6. Stability",
          f"- Supervisor starts {s['supervisor_starts']}, worker starts {s['worker_starts']}",
          f"- Watchdog kills {s['watchdog_kills']}: empty heartbeat {s['kills_empty_heartbeat']}, real stall {s['kills_real_stall']}",
          f"- Recovered jobs {s['recovered_jobs']} ({s['recoveries']} requeues); worker exceptions logged {s['worker_exceptions']}",
          f"- Duplicate submits (same submitter+prompt+workdir within 10 min): {len(s['duplicate_submits'])}" + (" — " + ", ".join("/".join(p) for p in s["duplicate_submits"]) if s["duplicate_submits"] else ""),
          "", "## 7. Adoption"]
    L += [f"- {b}: {r['jobs']} jobs" + (f", {r['success_rate']:.0%} success" if r["success_rate"] is not None else "") for b, r in R["adoption"].items()]
    L += ["", "## 8. Proposed rules (not applied)", f"Rules: success < {LOW_SUCCESS:.0%} with n ≥ {MIN_N} moves a backend down one place; a cap hit on ≥ {CAP_DAYS} days is flagged."]
    L += [f"- {p}" for p in R["proposals"]["rules"]] or ["- none"]
    if R["proposals"]["routes_diff"]:
        L += ["", "```diff", R["proposals"]["routes_diff"].rstrip(), "```"]
    return "\n".join(L) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--week", help="YYYY-WW (ISO week)"); ap.add_argument("--last", action="store_true")
    ap.add_argument("--root", default=ROOT); ap.add_argument("--out", help="output dir (default ROOT/reports)")
    a = ap.parse_args(argv)
    if a.week:
        y, w = map(int, a.week.split("-"))
    else:
        d = dt.date.today() - dt.timedelta(days=7 if a.last else 0); y, w = d.isocalendar()[:2]
    R = build(a.root, y, w)
    out = a.out or os.path.join(a.root, "reports"); os.makedirs(out, exist_ok=True)
    base = os.path.join(out, f"sb-week-{y}-{w:02d}")
    write_text_atomic(base + ".json", json.dumps(R, indent=1, default=str))
    write_text_atomic(base + ".md", render(R))
    print(base + ".md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
