#!/usr/bin/env python3
"""Cron entry (every 10 min): read-only capacity probe, see sb/probe.py. Prints the state table (no secrets)."""
import fcntl, os, sys
ROOT = os.environ.get("SB_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb import probe as P
from sb.core import load_policy

if __name__ == "__main__":
    os.makedirs(os.path.join(ROOT, "state"), exist_ok=True)
    with open(os.path.join(ROOT, "state", "probe.run.lock"), "a") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another probe is running"); sys.exit(0)
        P.probe(ROOT, load_policy(ROOT))
        print(P.fmt_table(P.load(ROOT)))
