"""Supervisor readiness gate (idea 9). No AI.
The worker counts as Ready only after N (default 3) consecutive clean checks; one unclean check resets the streak.
A check is clean when the heartbeat check passed (rc 0) and the queue check passed: the job store lists, and no more jobs
are running than policy concurrency allows (T-1045: busy-backend jobs must not over-admit).
  python3 -m sb.readiness reset STATUS PID N          worker just started: state "starting", streak 0
  python3 -m sb.readiness step STATUS PID HB_RC N     one check; writes STATUS (JSON) and prints the new state"""
import json, os, sys, time
from .fsutil import write_text_atomic


def queue_check(root):
    try:
        from .core import Store, load_policy
        st = Store(root); running = len(st.list("running")); queued = len(st.list("queued"))
        cap = load_policy(root).get("concurrency", 2)
    except Exception as e:
        return False, f"queue unreadable: {type(e).__name__}: {e}"
    if running > cap:
        return False, f"{running} running > concurrency {cap}"
    return True, f"{running} running, {queued} queued"


def step(prev, clean, n, pid, detail, now=None):
    streak = (prev.get("clean_streak", 0) + 1) if clean and prev.get("worker_pid") == pid else (1 if clean else 0)
    out = {"worker_pid": pid, "clean_streak": streak, "ready_after": n, "last_check": now or time.time(),
           "last_detail": detail, "state": "ready" if streak >= n else ("starting" if clean else "not_ready")}
    if not clean:
        out["last_failure"] = detail
    elif prev.get("worker_pid") == pid and prev.get("last_failure"):
        out["last_failure"] = prev["last_failure"]
    if out["state"] == "ready":
        out["ready_since"] = prev.get("ready_since") if prev.get("state") == "ready" else out["last_check"]
    return out


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def _save(path, st):
    write_text_atomic(path, json.dumps(st, indent=1) + "\n")


def main(argv, root=None):
    root = root or os.environ.get("SB_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if len(argv) == 5 and argv[1] == "reset":
        st = {"worker_pid": int(argv[3]), "clean_streak": 0, "ready_after": int(argv[4]), "state": "starting",
              "last_check": time.time(), "last_detail": "worker started"}
    elif len(argv) == 6 and argv[1] == "step":
        hb_ok = argv[4] == "0"; q_ok, q = queue_check(root)
        detail = ("heartbeat ok" if hb_ok else f"heartbeat check rc={argv[4]}") + "; " + q
        st = step(_load(argv[2]), hb_ok and q_ok, int(argv[5]), int(argv[3]), detail)
    else:
        print(__doc__, file=sys.stderr); return 2
    _save(argv[2], st)
    print(st["state"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
