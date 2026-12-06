"""Roadmap step 5: deadline.py is the one stale-job check."""
import json, os, shutil, subprocess, sys, tempfile, time, unittest
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
from sb.core import Store, load_policy
from sb import deadline as DL
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import sbfixture


class TestOneStaleCheck(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sbtest-")
        shutil.copy(os.path.join(ROOT_DIR, "agents.example.json"), os.path.join(self.root, "agents.json")); sbfixture.write(self.root)
        self.s = Store(self.root); self.pol = load_policy(self.root)

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_awaiting_dispatch_overdue_alerts_once(self):
        jid = self.s.submit("research", "x" * 50); m = self.s.read(jid)
        m.update(status="awaiting_dispatch", created=time.time() - 200 * 60); self.s.write(m)
        self.assertEqual(DL.check(self.s, self.pol, send_ok=False), [("overdue", jid, "")])
        self.assertEqual(DL.check(self.s, self.pol, send_ok=False), [])  # once only
        al = [json.loads(l) for l in open(os.path.join(self.root, "state", "alerts.jsonl"))]
        self.assertEqual([a["level"] for a in al], ["OVERDUE"])
        self.assertEqual(self.s.read(jid)["status"], "awaiting_dispatch")  # alert only, never failed

    def test_fresh_awaiting_dispatch_is_quiet(self):
        jid = self.s.submit("research", "x" * 50); m = self.s.read(jid)
        m.update(status="awaiting_dispatch"); self.s.write(m)
        self.assertEqual(DL.check(self.s, self.pol, send_ok=False), [])

    def test_route_guard_stale_is_noop(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT_DIR, "guards", "route_guard.py"), "stale"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0); self.assertIn("deadline.py", r.stdout)

    def test_cli_has_no_overdue_banner(self):
        self.assertNotIn("OVERDUE", open(os.path.join(ROOT_DIR, "sb", "cli.py")).read())
        self.assertNotIn("guard_status", open(os.path.join(ROOT_DIR, "sb", "cli.py")).read())


if __name__ == "__main__":
    unittest.main()
