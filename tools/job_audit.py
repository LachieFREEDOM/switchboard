#!/usr/bin/env python3
"""Classify every switchboard job by what its RESULT.md says, not meta.json status. No AI.

Outcome: complete / partial / blocked / failed / cancelled / stalled / open (queued/running/external, still in time).
Root cause for anything not complete: sb.completion.classify(). Also reports where the Coordinator regex
(blocked|stopped|sandbox|could not) hit a job this audit calls complete (false positives).

  python3 tools/job_audit.py [--root DIR] [--json out.json] [--md out.md]
"""
import argparse, collections, glob, json, os, re, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb import completion as C  # noqa: E402

COORD_RE = re.compile(r"blocked|stopped|sandbox|could not", re.I)
PARTIAL_RE = re.compile(r"\bPARTIAL\b|partially (done|complete)", re.I)


def _policy_file(root):
    for n in ("policy.json", "policy.example.json"):
        if os.path.exists(os.path.join(root, n)):
            return os.path.join(root, n)
    return os.path.join(root, "policy.json")


def read(p):
    try:
        with open(p, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def audit_job(d, policy, now):
    m = json.load(open(os.path.join(d, "meta.json")))
    res = read(os.path.join(d, "RESULT.md"))
    st = m.get("status")
    backend = m.get("backend_used") or m.get("agent_now") or (m.get("attempts") or [{}])[-1].get("backend") or "-"
    row = {"id": m["id"], "status": st, "backend": backend, "submitter": m.get("submitter"), "label": m.get("label"),
           "coordinator_regex": bool(COORD_RE.search(res)), "contract": None}
    if st == "cancelled":
        row["outcome"] = "cancelled"
    elif st == "failed":
        row["outcome"] = "failed"
    elif st in ("queued", "running", "dispatched", "awaiting_dispatch"):
        lim = int(m.get("timeout_min") or policy["timeouts_minutes"].get(m.get("kind"), 60)) * 60
        age = now - (m.get("started") or m.get("created") or now)
        stale = (st == "queued" and age > 1800) or (st != "queued" and age > lim + 600)
        row["outcome"] = "stalled" if stale else "open"
    elif st == "needs_studio":
        row["outcome"] = "blocked"
    else:  # done (and the new blocked/unverified statuses)
        label, _ = C.parse(res)
        if label:
            row["contract"] = label
            row["outcome"] = {"COMPLETE": "complete", "PARTIAL": "partial", "BLOCKED": "blocked", "FAILED": "failed"}[label]
        elif backend == "script":
            row["outcome"] = "complete"
        elif C.looks_blocked(res):
            row["outcome"] = "partial" if PARTIAL_RE.search(res[:1500] + res[-1200:]) else "blocked"
        else:
            row["outcome"] = "complete"
    if row["outcome"] not in ("complete", "open"):
        row["category"] = "cancelled_by_user" if row["outcome"] == "cancelled" and not res.strip("Cancelled. \n") == "" and \
            res.strip().startswith("Cancelled") else C.classify(res, m)
        if row["outcome"] == "stalled":
            row["category"] = "stalled_job"
    row["false_positive"] = row["coordinator_regex"] and row["outcome"] == "complete" and st == "done"
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.environ.get("SB_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument("--json"); ap.add_argument("--md")
    a = ap.parse_args()
    policy = json.load(open(_policy_file(a.root)))
    now = time.time(); rows = []
    for d in sorted(glob.glob(os.path.join(a.root, "jobs", "2*"))):
        try:
            rows.append(audit_job(d, policy, now))
        except (OSError, ValueError, KeyError) as e:
            rows.append({"id": os.path.basename(d), "status": "?", "outcome": "unreadable", "category": "meta_unreadable",
                         "backend": "-", "coordinator_regex": False, "false_positive": False, "error": str(e)[:80]})
    out = collections.Counter(r["outcome"] for r in rows)
    by_status = collections.Counter((r["status"], r["outcome"]) for r in rows)
    cats = collections.defaultdict(list)
    for r in rows:
        if r.get("category"):
            cats[r["category"]].append(r)
    lines = [f"# Switchboard job audit ({len(rows)} jobs, {time.strftime('%d %b %Y %H:%M')})", "",
             "## Outcomes", "", "| outcome | jobs |", "|---|---|"] + [f"| {k} | {v} |" for k, v in out.most_common()]
    lines += ["", "## meta status vs real outcome", "", "| meta status | outcome | jobs |", "|---|---|---|"]
    lines += [f"| {s} | {o} | {v} |" for (s, o), v in sorted(by_status.items(), key=lambda x: -x[1])]
    fp = [r for r in rows if r["false_positive"]]
    nx = [r for r in rows if r["coordinator_regex"] and r["status"] == "done"]
    lines += ["", f"Coordinator regex hits on done jobs: {len(nx)}; judged complete (false positives): {len(fp)}; "
              f"judged partial/blocked: {len(nx) - len(fp)}", ""]
    lines += ["## Root causes (non-complete jobs)", "", "| category | total | by outcome | by backend | examples |", "|---|---|---|---|---|"]
    for cat, rs in sorted(cats.items(), key=lambda x: -len(x[1])):
        oc = ", ".join(f"{k} {v}" for k, v in collections.Counter(r["outcome"] for r in rs).most_common())
        bc = ", ".join(f"{k} {v}" for k, v in collections.Counter(r["backend"] for r in rs).most_common(5))
        ex = ", ".join(r["id"] for r in rs[-3:])
        lines += [f"| {cat} | {len(rs)} | {oc} | {bc} | {ex} |"]
    done_bad = collections.Counter(r["backend"] for r in rows if r["status"] == "done" and r["outcome"] in ("blocked", "partial"))
    done_all = collections.Counter(r["backend"] for r in rows if r["status"] == "done")
    lines += ["", "## 'done' jobs that were really blocked/partial, by backend", "", "| backend | blocked+partial | of done | rate |", "|---|---|---|---|"]
    lines += [f"| {b} | {n} | {done_all[b]} | {100 * n // max(done_all[b], 1)}% |" for b, n in done_bad.most_common()]
    md = "\n".join(lines) + "\n"
    if a.md:
        open(a.md, "w").write(md)
    if a.json:
        json.dump({"rows": rows, "categories": {c: {"count": len(rs), "examples": [r["id"] for r in rs[-5:]],
                                                    "by_backend": dict(collections.Counter(r["backend"] for r in rs))}
                                                for c, rs in cats.items()}}, open(a.json, "w"), indent=1)
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
