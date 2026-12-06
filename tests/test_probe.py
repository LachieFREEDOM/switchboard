"""Roadmap step 6: capacity probe with ok/low/blocked/disabled states."""
import json, os, shutil, sys, tempfile, time, unittest
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
from sb import probe as P, core as C, backends as B
from sb.ledger import Ledger, classify_failure

AGY_ERR = ("Fetching available models... Error: Eligibility check failed: PERMISSION_DENIED (code 403): This service "
           "has been disabled in this account for violation of Terms of Service.")


class FakeAd(B.Adapter):
    def __init__(self, name, ok, detail):
        self.name = name; self.ok = ok; self.detail = detail; self.calls = []

    def signed_in(self, cache_path=None, now=None, force=False):
        self.calls.append(force); return self.ok, self.detail


class TestProbe(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sbtest-"); self.alerts = []
        self.pol = json.load(open(os.path.join(ROOT_DIR, "policy.example.json")))
        self.ads = {"agy": FakeAd("agy", False, AGY_ERR), "claude": FakeAd("claude", True, '{"subscriptionType": "max"}'),
                    "grok": FakeAd("grok", False, "You are not authenticated."), "codex": FakeAd("codex", True, "Logged in using ChatGPT user@example.com")}

    def tearDown(self):
        shutil.rmtree(self.root)

    def run_probe(self, now=None):
        return P.probe(self.root, self.pol, adapters=self.ads, now=now, alert_fn=lambda *a: self.alerts.append(a))

    def test_states_and_alert_once(self):
        L = Ledger(os.path.join(self.root, "state"))
        now = time.time()
        for i in range(int(self.pol["daily_job_caps"]["codex"] * 0.8)):
            L.record("codex", "start", f"j{i}", now=now)
        r = self.run_probe(now)
        self.assertEqual(r["agy"]["state"], "disabled")
        self.assertEqual(r["claude"]["state"], "ok"); self.assertEqual(r["claude"]["plan"], "max")
        self.assertEqual(r["grok"]["state"], "blocked")
        self.assertEqual(r["codex"]["state"], "low"); self.assertIsNotNone(r["codex"]["reset_at"])
        self.assertNotIn("@", json.dumps(r))  # emails are redacted
        self.assertTrue(all(a.calls == [True] for a in self.ads.values()))  # forced fresh probe
        self.assertEqual(L.blocked("agy")["kind"], "disabled")
        self.run_probe()
        self.assertEqual([a[1] for a in self.alerts], ["DISABLED"])  # one alert, not one per probe
        snap = json.load(open(os.path.join(self.root, "state", "backends.json")))
        self.assertEqual(snap["backends"]["agy"]["state"], "disabled")
        self.assertEqual(len(open(os.path.join(self.root, "state", "probe_history.jsonl")).readlines()), 2)
        self.assertEqual([f for f in os.listdir(os.path.join(self.root, "state")) if f.endswith(".tmp")], [])
        self.assertIn("DISABLED", P.fmt_table(snap))

    def test_disabled_backend_skipped_by_route(self):
        self.run_probe()
        L = Ledger(os.path.join(self.root, "state"))
        pol = dict(self.pol); meta = {"kind": "long_context", "backend": None}
        order = dict(C.route(meta, pol, L, check_auth=False))
        self.assertTrue(order["agy"].startswith("disabled"))

    def test_signed_in_again_clears_stale_auth_block(self):
        L = Ledger(os.path.join(self.root, "state"))
        L.block("codex", time.time() + 3600, "not signed in", "auth")
        r = self.run_probe()
        self.assertIsNone(L.blocked("codex")); self.assertEqual(r["codex"]["state"], "ok")

    def test_quota_block_reports_reset(self):
        L = Ledger(os.path.join(self.root, "state")); until = time.time() + 7200
        L.block("claude", until, "usage limit", "quota")
        r = self.run_probe()
        self.assertEqual(r["claude"]["state"], "blocked"); self.assertAlmostEqual(r["claude"]["reset_at"], until, delta=1)

    def test_runtime_tos_error_classified_disabled(self):
        self.assertEqual(classify_failure(AGY_ERR), "disabled")
        self.assertEqual(classify_failure("429 too many requests"), "quota")


if __name__ == "__main__":
    unittest.main()
