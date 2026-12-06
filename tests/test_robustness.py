"""Regression tests for the 17 Oct review fixes (roadmap steps 1-3)."""
import json, os, sys, shutil, tempfile, threading, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb import backends as B
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import sbfixture


class ProbeAdapter(B.Adapter):
    binary = "true"; auth_argv = ["true"]  # /usr/bin/true: rc 0, no output, no model call

    def __init__(self, name):
        self.name = name


class TestAuthCacheRace(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="sbtest-"); self.cache = os.path.join(self.d, "auth.json")

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_20_concurrent_signed_in(self):
        errors, results = [], []
        start = threading.Barrier(20)

        def call(i):
            try:
                start.wait()
                results.append(ProbeAdapter(f"b{i}").signed_in(self.cache))
            except Exception as e:  # any exception here is the bug
                errors.append(repr(e))
        ts = [threading.Thread(target=call, args=(i,)) for i in range(20)]
        for t in ts: t.start()
        for t in ts: t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 20)
        self.assertTrue(all(ok for ok, _ in results))
        cache = json.load(open(self.cache))
        self.assertEqual(set(cache), {f"b{i}" for i in range(20)})  # lock + merge: no entry lost
        self.assertEqual([f for f in os.listdir(self.d) if f.endswith(".tmp")], [])
        self.assertEqual(os.stat(self.cache).st_mode & 0o777, 0o644)

    def test_unwritable_cache_never_raises(self):
        bad = os.path.join(self.d, "missing-dir", "auth.json")
        self.assertEqual(ProbeAdapter("x").signed_in(bad)[0], True)


class TestSafeSubmit(unittest.TestCase):
    """sb submit: plan before creating anything, one-line error + exit 2, idempotent within 10 min."""
    def setUp(self):
        import importlib
        from sb import core as C
        self.root = tempfile.mkdtemp(prefix="sbtest-")
        sbfixture.write(self.root)
        os.environ["SB_ROOT"] = self.root; os.environ["SB_NO_ENSURE"] = "1"
        importlib.reload(C); from sb import cli; importlib.reload(cli)
        self.cli, self.C = cli, C
        self.real_plan = cli.CAP.plan
        cli.CAP.plan = lambda meta, *a, **k: {"agent": None, "order": [("script", None)], "reasons": [], "suggestions": [], "caps": {}}

    def tearDown(self):
        import importlib
        self.cli.CAP.plan = self.real_plan
        os.environ.pop("SB_ROOT"); importlib.reload(self.C); shutil.rmtree(self.root)

    def run_cli(self, *argv):
        import contextlib, io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.cli.main(list(argv))
        return rc, out.getvalue().strip(), err.getvalue().strip()

    def jobs(self):
        return sorted(os.listdir(os.path.join(self.root, "jobs")))

    def test_forced_plan_failure_leaves_no_job(self):
        def boom(*a, **k): raise RuntimeError("registry exploded\nsecond line")
        self.cli.CAP.plan = boom
        rc, out, err = self.run_cli("submit", "--kind", "research", "--prompt", "hello")
        self.assertEqual(rc, 2); self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1); self.assertIn("RuntimeError: registry exploded second line", err)
        self.assertEqual(self.jobs(), [])

    def test_double_submit_returns_same_id(self):
        rc1, id1, _ = self.run_cli("submit", "--kind", "research", "--prompt", "same task", "--from", "bota")
        rc2, id2, err2 = self.run_cli("submit", "--kind", "research", "--prompt", "same task", "--from", "bota")
        self.assertEqual((rc1, rc2), (0, 0)); self.assertEqual(id1, id2); self.assertIn("duplicate", err2)
        self.assertEqual(self.jobs(), [id1])
        self.assertTrue(os.path.exists(os.path.join(self.root, "jobs", id1, "plan.json")))
        _, id3, _ = self.run_cli("submit", "--kind", "research", "--prompt", "same task", "--from", "otherbot")
        self.assertNotEqual(id3, id1)  # different submitter -> different job

    def test_resubmit_after_failure_or_window_creates_new(self):
        _, id1, _ = self.run_cli("submit", "--kind", "research", "--prompt", "retry me")
        st = self.C.Store(self.root); m = st.read(id1); m["status"] = "failed"; st.write(m)
        _, id2, _ = self.run_cli("submit", "--kind", "research", "--prompt", "retry me")
        self.assertNotEqual(id1, id2)
        m = st.read(id2); m["created"] -= 601; st.write(m)
        _, id3, _ = self.run_cli("submit", "--kind", "research", "--prompt", "retry me")
        self.assertNotIn(id3, (id1, id2))


class TestHeartbeat(unittest.TestCase):
    """Watchdog: an empty or partial heartbeat read must never look stale; real staleness still kills."""
    REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def setUp(self):
        from sb import heartbeat as HB
        self.HB = HB; self.d = tempfile.mkdtemp(prefix="sbtest-"); self.hb = os.path.join(self.d, "worker.heartbeat")

    def tearDown(self):
        shutil.rmtree(self.d)

    def check(self):  # exactly what bin/sb-supervise runs; exit 1 is the only thing that triggers a kill
        import subprocess
        return subprocess.run([sys.executable, "-m", "sb.heartbeat", "check", self.hb, "120"], cwd=self.REPO,
                              capture_output=True, text=True).returncode

    def test_empty_read_does_not_kill(self):
        open(self.hb, "w").close()  # mid-truncation state of the old `open(hb, "w")` write
        self.assertEqual(self.HB.main(["x", "check", self.hb, "120"]), 0)
        self.assertEqual(self.check(), 0)

    def test_partial_read_does_not_kill(self):
        open(self.hb, "w").write("17921")  # truncated timestamp
        self.assertLess(self.HB.age(self.hb, delay=0.01), 120)

    def test_retry_sees_late_write(self):
        import time
        open(self.hb, "w").close(); ts = round(time.time()) - 5.0
        t = threading.Timer(0.1, lambda: self.HB.write(self.hb, ts)); t.start()
        self.assertEqual(self.HB.read(self.hb, retries=5, delay=0.1), ts); t.join()

    def test_real_stale_and_missing_still_kill(self):
        import time
        self.HB.write(self.hb, time.time() - 500)
        self.assertEqual(self.check(), 1)
        os.remove(self.hb)
        self.assertEqual(self.check(), 1)
        self.HB.write(self.hb)
        self.assertEqual(self.check(), 0)


class TestWorkerWatchdog(unittest.TestCase):
    def setUp(self):
        from sb import core as C
        self.C = C; self.root = tempfile.mkdtemp(prefix="sbtest-")
        sbfixture.write(self.root)
        self.w = C.Worker(self.root)

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_slow_deadline_check_does_not_block_tick(self):
        import time
        real = self.C.DL.check; gate = threading.Event()
        self.C.DL.check = lambda *a, **k: gate.wait(10)
        try:
            t0 = time.time(); self.w.tick(); self.w.tick()
            self.assertLess(time.time() - t0, 1.0)
            self.assertTrue(self.w._dl_thread.is_alive())
            self.assertIsNotNone(self.C.HB.read(self.w.hb))
        finally:
            gate.set(); self.C.DL.check = real

    def test_job_crash_logged(self):
        jid = self.w.store.submit("research", "x")
        self.w.execute = lambda m: (_ for _ in ()).throw(RuntimeError("kaboom"))
        self.w._run_thread(self.w.store.read(jid))
        self.assertIn("kaboom", open(os.path.join(self.root, "logs", "worker.log")).read())
        self.assertEqual(self.w.store.read(jid)["status"], "failed")

    def test_sigusr1_dumps_stacks_to_worker_log(self):
        import subprocess
        code = ("import os, signal, time; from sb.core import Worker; w = Worker(%r); w._enable_faulthandler(); "
                "os.kill(os.getpid(), signal.SIGUSR1); time.sleep(0.2)" % self.root)
        r = subprocess.run([sys.executable, "-c", code], cwd=TestHeartbeat.REPO, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("most recent call first", open(os.path.join(self.root, "logs", "worker.log")).read())


if __name__ == "__main__":
    unittest.main()
