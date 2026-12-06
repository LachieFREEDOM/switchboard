"""Supervisor readiness gate (idea 9): Ready only after N consecutive clean heartbeat + queue checks."""
import json, os, shutil, subprocess, sys, tempfile, time, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from sb import readiness as R
from sb import core as C
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import sbfixture


def mkroot():
    d = tempfile.mkdtemp(prefix="sbtest-")
    sbfixture.write(d)
    os.makedirs(os.path.join(d, "state")); os.makedirs(os.path.join(d, "logs"))
    return d


class TestStep(unittest.TestCase):
    def test_ready_after_n_clean(self):
        st = {"worker_pid": 7, "clean_streak": 0, "state": "starting"}
        states = []
        for _ in range(3):
            st = R.step(st, True, 3, 7, "ok"); states.append(st["state"])
        self.assertEqual(states, ["starting", "starting", "ready"]); self.assertEqual(st["clean_streak"], 3)
        self.assertIn("ready_since", st)
    def test_unclean_resets_streak(self):
        st = {"worker_pid": 7, "clean_streak": 5, "state": "ready", "ready_since": 1}
        st = R.step(st, False, 3, 7, "heartbeat check rc=1")
        self.assertEqual((st["state"], st["clean_streak"], st["last_failure"]), ("not_ready", 0, "heartbeat check rc=1"))
        st = R.step(st, True, 3, 7, "ok"); st = R.step(st, True, 3, 7, "ok")
        self.assertEqual(st["state"], "starting")
        st = R.step(st, True, 3, 7, "ok"); self.assertEqual(st["state"], "ready")
    def test_new_worker_starts_over(self):
        st = R.step({"worker_pid": 7, "clean_streak": 9, "state": "ready"}, True, 3, 8, "ok")
        self.assertEqual((st["clean_streak"], st["state"]), (1, "starting"))


class TestQueueCheck(unittest.TestCase):
    def setUp(self): self.root = mkroot()
    def tearDown(self): shutil.rmtree(self.root)
    def test_clean_and_overadmitted(self):
        self.assertTrue(R.queue_check(self.root)[0])
        s = C.Store(self.root)
        cap = C.load_policy(self.root).get("concurrency", 2)
        for i in range(cap + 1):
            m = s.read(s.submit("research", f"x{i}")); m["status"] = "running"; s.write(m)
        ok, detail = R.queue_check(self.root)
        self.assertFalse(ok); self.assertIn("> concurrency", detail)
    def test_cli_writes_status(self):
        p = os.path.join(self.root, "state", "supervisor_status.json")
        env = dict(os.environ, SB_ROOT=self.root, PYTHONPATH=REPO)
        run = lambda *a: subprocess.run([sys.executable, "-m", "sb.readiness", *a], cwd=REPO, env=env,
                                        capture_output=True, text=True).stdout.strip()
        self.assertEqual(run("reset", p, "42", "3"), "starting")
        self.assertEqual([run("step", p, "42", "0", "3") for _ in range(3)], ["starting", "starting", "ready"])
        self.assertEqual(run("step", p, "42", "1", "3"), "not_ready")
        self.assertEqual(json.load(open(p))["clean_streak"], 0)


class TestSupervisorGate(unittest.TestCase):
    """Runs the real bin/sb-supervise against a temp root with a fake heartbeat-writing worker."""
    def setUp(self):
        self.root = mkroot(); b = os.path.join(self.root, "bin"); os.makedirs(b)
        os.symlink(os.path.join(REPO, "sb"), os.path.join(self.root, "sb"))
        w = os.path.join(b, "sb-worker")
        with open(w, "w") as f:
            f.write(f"#!/usr/bin/env bash\nwhile :; do date +%s > '{self.root}/state/worker.heartbeat'; sleep 0.2; done\n")
        os.chmod(w, 0o755)
        self.p = None
    def tearDown(self):
        if self.p:
            self.p.terminate(); self.p.wait(10)
        shutil.rmtree(self.root)
    def test_ready_after_three_checks(self):
        env = dict(os.environ, SB_ROOT=self.root, SB_CHECK_S="0.3", SB_FLEETD_ENSURE="/bin/true")
        self.p = subprocess.Popen(["bash", os.path.join(REPO, "bin", "sb-supervise")], env=env, start_new_session=True)
        sf = os.path.join(self.root, "state", "supervisor_status.json"); seen = []
        log_path = os.path.join(self.root, "logs", "supervisor.log")
        transition = "readiness starting -> ready"
        for _ in range(100):
            time.sleep(0.2)
            try:
                st = json.load(open(sf))
            except (FileNotFoundError, ValueError):
                continue
            if not seen or seen[-1] != (st["state"], st["clean_streak"]):
                seen.append((st["state"], st["clean_streak"]))
            # The shell appends the transition after the readiness process publishes its status.
            if st["state"] == "ready" and transition in open(log_path).read():
                break
        self.assertEqual(seen[-1], ("ready", 3), seen)
        self.assertNotIn(("ready", 1), seen); self.assertNotIn(("ready", 2), seen)
        with open(log_path) as f:
            self.assertIn(transition, f.read())


if __name__ == "__main__":
    unittest.main()
