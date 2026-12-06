"""Hermetic test policy (19 Nov 2026). The live policy.json turns on reliability.completion_contract / never_silent and a
notify_cmd that launches /path/to/notify_hook.py, so a temp job in a test would be marked unverified and
alert the real fleet. Tests load this fixture instead: the live policy with those hooks off and notify_cmd stubbed empty.
Tests of the contract itself (test_completion_contract.py) set reliability explicitly. Live policy.json is never written."""
import json, os

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RELIABILITY = {"completion_contract": False, "never_silent": False, "notify_cmd": [],
               # 22 Nov 2026 autonomy fixes FX1/FX2/FX5/FX6: staged flags stay off here so existing tests keep the old
               # semantics after deploy; tests/test_autonomy_fixes.py turns each one on explicitly.
               "done_wake": False, "track_pickup": False, "salvage_stalls": False, "pinned_fallback": False,
               "artifact_check": False, "status_every_path": False}


def policy():
    with open(os.path.join(ROOT_DIR, "policy.example.json")) as f:
        p = json.load(f)
    p["reliability"] = dict(p.get("reliability") or {}, **RELIABILITY)
    # Queue and retain tests opt in explicitly. Other fixtures run immediately and offline.
    p["hindsight_retain"] = dict(p.get("hindsight_retain") or {}, pilot_enabled=False)
    p["morning_stagger"] = {"enabled": False}
    return p


def write(root):
    """Write the hermetic policy.json into a temp root (replaces shutil.copy of the live file)."""
    with open(os.path.join(root, "policy.json"), "w") as f:
        json.dump(policy(), f)
