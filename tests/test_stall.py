"""L-0050 (19 Nov 2026): default per-kind timeout + stall watchdog (job 610db0 ran opencode 73 min with timeout_min null)."""
import copy, json, os, sys, shutil, tempfile, time, unittest
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sb import backends as B, core as C
from sb import agents as _AG
from test_switchboard import Fake, POLICY

_AG.send = lambda argv, timeout=120: (_ for _ in ()).throw(AssertionError("tests must not send"))
os.environ.pop("BWS_ACCESS_TOKEN", None)
# Quiet policy: no completion contract (fake text has no SB-STATUS line) and no notify_cmd launches.
QPOL = copy.deepcopy(POLICY)
QPOL["reliability"] = dict(QPOL.get("reliability") or {}, completion_contract=False, never_silent=False)


class Sh(B.Script):
    """A streaming (not skipped) backend that runs a shell command."""
    name = "stallprobe"; POLL_S = 0.1


class OpenCodeSh(B.OpenCode):
    """Exercise the real OpenCode pipe handling with a local process."""
    POLL_S = 0.1

    def argv(self, job, wrapped_path, policy):
        return Sh().argv(job, wrapped_path, policy)


class ClaudeSh(B.Claude):
    POLL_S = 0.1

    def argv(self, job, wrapped_path, policy):
        return Sh().argv(job, wrapped_path, policy)

    def stdin_text(self, job, wrapped):
        return None


def run_sh(cmd, minutes, timeout_s=60, adapter=None):
    d = tempfile.mkdtemp(prefix="sbstall-")
    pol = dict(QPOL, stall_watchdog={"minutes": minutes, "skip_backends": []})
    job = {"id": "t", "cmd": cmd, "workdir": d, "logdir": d, "public_text": True}
    t0 = time.time()
    r = (adapter or Sh()).run(job, "x", os.path.join(d, "p"), pol, timeout_s, d)
    return r, time.time() - t0, d


class TestDefaultTimeout(unittest.TestCase):
    def test_kind_defaults(self):
        self.assertEqual(C.timeout_minutes({"kind": "coding", "timeout_min": None}, POLICY), 60)
        self.assertEqual(C.timeout_minutes({"kind": "research"}, POLICY), 30)
        self.assertEqual(C.timeout_minutes({"kind": "brand_new_kind"}, POLICY), 30)
        self.assertEqual(C.timeout_minutes({"kind": "coding", "timeout_min": 7}, POLICY), 7)

    def test_configurable(self):
        pol = dict(POLICY, timeouts_minutes={"coding": 90, "_default": 12})
        self.assertEqual(C.timeout_minutes({"kind": "coding"}, pol), 90)
        self.assertEqual(C.timeout_minutes({"kind": "research"}, pol), 12)
        self.assertEqual(C.timeout_minutes({"kind": "x"}, {}), 30)

    def test_execute_records_effective_timeout(self):
        root = tempfile.mkdtemp(prefix="sbtest-"); json.dump(QPOL, open(os.path.join(root, "policy.json"), "w"))
        saved = dict(B.ADAPTERS)
        try:
            B.ADAPTERS["codex"] = Fake("codex", [{"ok": True, "rc": 0, "text": "x"}])
            w = C.Worker(root, policy=QPOL, adapters=B.ADAPTERS)
            jid = w.store.submit("coding", "do it", backend="codex")
            self.assertEqual(w.execute(w.store.read(jid)), "done")
            self.assertEqual(w.store.read(jid)["timeout_min_effective"], 60)
        finally:
            B.ADAPTERS.clear(); B.ADAPTERS.update(saved); shutil.rmtree(root)


class TestStallWatchdog(unittest.TestCase):
    def test_policy_lookup(self):
        # Speed-up fix 3 (approved 4 Dec 2026): live policy 15 -> 6 min and claude covered (stream-json).
        self.assertEqual(B.stall_minutes("opencode", POLICY), 6)
        self.assertEqual(B.stall_minutes("claude", POLICY), 6)
        self.assertEqual(B.stall_minutes("codex", {}), 15)  # code default unchanged
        self.assertIsNone(B.stall_minutes("claude", {}))  # default skip list still exempts one-shot json claude
        for quiet in ("cursor_cli", "agy", "script", "studio_claude"):
            self.assertIsNone(B.stall_minutes(quiet, POLICY))
        self.assertIsNone(B.stall_minutes("opencode", {"stall_watchdog": {"minutes": 0}}))

    def test_stall_kills_tree_including_detached_child(self):
        # The child moves to its own session (like a dev server) and keeps stdout open; both must die.
        cmd = "echo started; setsid sleep 300 & echo $! > child.pid; sleep 300"
        r, secs, d = run_sh(cmd, 0.02)  # 1.2 s of silence
        try:
            self.assertFalse(r["ok"]); self.assertTrue(r["timeout"]); self.assertTrue(r["stalled"])
            self.assertEqual(r["detail"], "stalled: no output 0.02m")
            self.assertLess(secs, 20)
            self.assertIn("started", open(os.path.join(d, "stallprobe.stdout")).read())
            child = int(open(os.path.join(d, "child.pid")).read())
            for _ in range(50):
                if not B._alive(child): break
                time.sleep(0.1)
            self.assertFalse(B._alive(child), "detached child survived the stall kill")
        finally:
            shutil.rmtree(d)

    def test_steady_output_is_not_a_stall(self):
        r, secs, d = run_sh("for i in 1 2 3 4 5 6 7 8; do echo $i; sleep 0.4; done", 0.02)
        shutil.rmtree(d)
        self.assertTrue(r["ok"], r["detail"]); self.assertEqual(r["text"].splitlines()[-3], "8"); self.assertIn("SB-STATUS: COMPLETE", r["text"])

    def test_deadline_still_applies_and_does_not_hang_on_held_pipe(self):
        r, secs, d = run_sh("setsid sleep 300 & while :; do echo tick; sleep 0.2; done", 0, timeout_s=2)
        shutil.rmtree(d)
        self.assertTrue(r["timeout"]); self.assertFalse(r["stalled"]); self.assertEqual(r["detail"], "timeout after 2s")
        self.assertLess(secs, 20)

    def test_claude_turn_limit_ends_attempt_if_process_lingers(self):
        cmd = """echo '{"type":"result","subtype":"error_max_turns","usage":{}}'; sleep 300"""
        r, secs, d = run_sh(cmd, 1, timeout_s=3, adapter=ClaudeSh())
        self.addCleanup(shutil.rmtree, d)
        self.assertEqual(r["detail"], "error_max_turns")
        self.assertFalse(r["timeout"])
        self.assertLess(secs, 3)

    def test_opencode_keepalives_do_not_reset_watchdog(self):
        cmd = """while :; do echo '{"type":"keepalive"}'; echo ping >&2; sleep 0.1; done"""
        r, _, d = run_sh(cmd, 0.01, timeout_s=2, adapter=OpenCodeSh())
        self.addCleanup(shutil.rmtree, d)
        self.assertTrue(r["stalled"], r["detail"])
        self.assertIn('"keepalive"', r["raw"])
        self.assertIn("ping", r["raw"])

    def test_opencode_progress_resets_watchdog(self):
        cmd = """for i in 1 2 3 4 5 6 7 8; do
            echo '{"type":"text","part":{"text":"progress"}}'; sleep 0.2
        done"""
        r, _, d = run_sh(cmd, 0.02, adapter=OpenCodeSh())
        self.addCleanup(shutil.rmtree, d)
        self.assertTrue(r["ok"], r["detail"])
        self.assertEqual(r["text"], "progress")

    def test_wall_clock_gap_counts_toward_stall_and_deadline(self):
        for cmd, expected in (
            ("sleep 1", "stalled: no output 15m"),
            ("for i in 1 2 3 4 5 6 7 8 9 10; do echo tick; sleep 0.1; done", "timeout after 3600s"),
        ):
            with self.subTest(expected=expected):
                jump = 901 if expected.startswith("stalled") else 3601
                wall = 10000

                def advance_wall(interval):
                    nonlocal wall
                    wall += jump
                    time.sleep(interval)

                # Simulate a pause or wall-clock step with almost no monotonic time elapsed.
                clock = SimpleNamespace(time=lambda: wall, monotonic=time.monotonic, sleep=advance_wall)
                with mock.patch.object(B, "time", clock):
                    r, _, d = run_sh(cmd, 15, timeout_s=3600)
                self.addCleanup(shutil.rmtree, d)
                self.assertTrue(r["timeout"], r["detail"])
                self.assertEqual(r["detail"], expected)


class TestStallFallthrough(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sbtest-"); self.saved = dict(B.ADAPTERS)
        json.dump(QPOL, open(os.path.join(self.root, "policy.json"), "w"))
    def tearDown(self):
        B.ADAPTERS.clear(); B.ADAPTERS.update(self.saved); shutil.rmtree(self.root)
    def run_job(self, fakes, **kw):
        for f in fakes: B.ADAPTERS[f.name] = f
        w = C.Worker(self.root, policy=QPOL, adapters=B.ADAPTERS)
        jid = w.store.submit("research", "do the thing", **kw)
        return w, jid, w.execute(w.store.read(jid))

    STALL = {"timeout": True, "stalled": True, "rc": None, "detail": "stalled: no output 15m"}

    def alerts(self):
        p = os.path.join(self.root, "state", "alerts.jsonl")
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

    def test_falls_through_to_next_backend(self):
        f1 = Fake("codex", [dict(self.STALL)]); f2 = Fake("claude", [{"ok": True, "rc": 0, "text": "x"}])
        w, jid, st = self.run_job([f1, f2, Fake("grok", []), Fake("agy", [])])
        self.assertEqual(st, "done")
        att = w.store.read(jid)["attempts"]
        self.assertEqual(att[0]["detail"], "stalled: no output 15m"); self.assertEqual(att[0]["backend"], "codex")
        self.assertIsNone(w.store.ledger.blocked("codex"))
        self.assertFalse([a for a in self.alerts() if a["level"] == "STALLED"])

    def test_no_fallback_fails_with_alert(self):
        w, jid, st = self.run_job([Fake("codex", [dict(self.STALL)])], backend="codex")
        self.assertEqual(st, "failed")
        self.assertIn("stalled: no output 15m", open(os.path.join(w.store.jdir(jid), "RESULT.md")).read())
        self.assertTrue([a for a in self.alerts() if a["level"] == "STALLED" and a["job_id"] == jid])


if __name__ == "__main__":
    unittest.main()
