#!/usr/bin/env python3
"""Freeway nightly (no AI): probe every free model with the fixed per-kind prompts, then rank into
state/freeway/shortlist.json + .md. Schedule it once a night after tools/free_models_watch.py (which refreshes
state/free_models/current.json); the router treats a shortlist older than policy freeway.stale_hours as missing.
Reads no keys; only OpenCode free models are probed (keyless CLI). Public text only.
Usage: freeway_nightly.py [--skip-probe] [--timeout 90] [--jobs 4]"""
import argparse, os, subprocess, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
STATE = os.path.join(ROOT, "state", "freeway")
FM = os.path.join(ROOT, "state", "free_models")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--skip-probe", action="store_true", help="rank only (reuse tonight's probes.jsonl)")
    ap.add_argument("--timeout", type=int, default=90)
    ap.add_argument("--jobs", type=int, default=4)
    a = ap.parse_args(argv)
    os.makedirs(STATE, exist_ok=True)
    cur = os.path.join(FM, "current.json")
    if not os.path.exists(cur):
        print(f"freeway: {cur} missing (run tools/free_models_watch.py first)", file=sys.stderr)
        return 2
    if not a.skip_probe:
        rc = subprocess.run([PY, os.path.join(ROOT, "freeway", "probe.py"), "--current", cur,
                             "--out", os.path.join(STATE, "probes.json"), "--history", os.path.join(STATE, "probes.jsonl"),
                             "--context-out", os.path.join(STATE, "context.json"),
                             "--timeout", str(a.timeout), "--jobs", str(a.jobs)], cwd=ROOT).returncode
        if rc:
            print(f"freeway: probe exited {rc}; ranking with existing history", file=sys.stderr)
    rc = subprocess.run([PY, os.path.join(ROOT, "freeway", "rank.py"), "--current", cur,
                         "--changes", os.path.join(FM, "changes.jsonl"), "--probes", os.path.join(STATE, "probes.jsonl"),
                         "--context", os.path.join(STATE, "context.json"), "--allowlist", os.path.join(ROOT, "policy.json"),
                         "--out-dir", STATE], cwd=ROOT).returncode
    return rc


if __name__ == "__main__":
    sys.exit(main())
