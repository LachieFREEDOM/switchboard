"""sb submit attribution (Switchboard Gate): --from / SB_FROM / FLEET_BOT / 'unknown', and per-bot jobs/day counter."""
import json, os, unittest
from unittest import mock
from test_robustness import TestSafeSubmit


class TestSubmitter(unittest.TestCase):
    setUp, tearDown, run_cli = TestSafeSubmit.setUp, TestSafeSubmit.tearDown, TestSafeSubmit.run_cli  # reuse the SB_ROOT harness

    def counts(self):
        return json.load(open(os.path.join(self.root, "state", "submits_by_bot.json")))

    def meta(self, jid):
        return json.load(open(os.path.join(self.root, "jobs", jid, "meta.json")))

    def test_from_flag_recorded_and_counted(self):
        with mock.patch.dict(os.environ, {"SB_FROM": "", "FLEET_BOT": ""}):
            rc, jid, err = self.run_cli("submit", "--kind", "file", "--prompt", "task a", "--cmd", "true", "--from", "BotA")
        self.assertEqual(rc, 0); self.assertEqual(err, ""); self.assertEqual(self.meta(jid)["submitter"], "BotA")
        self.assertEqual(list(self.counts().values()), [{"bota": 1}])

    def test_env_default_and_unknown_warning(self):
        with mock.patch.dict(os.environ, {"SB_FROM": "Alpha", "FLEET_BOT": "x"}):
            _, j1, _ = self.run_cli("submit", "--kind", "file", "--prompt", "task b", "--cmd", "true")
        with mock.patch.dict(os.environ, {"SB_FROM": "", "FLEET_BOT": ""}):
            rc, j2, err = self.run_cli("submit", "--kind", "file", "--prompt", "task c", "--cmd", "true")
        self.assertEqual(self.meta(j1)["submitter"], "Alpha"); self.assertEqual(self.meta(j2)["submitter"], "unknown")
        self.assertEqual(rc, 0); self.assertIn("submitter 'unknown'", err)
        self.assertEqual(list(self.counts().values()), [{"alpha": 1, "unknown": 1}])

    def test_dedupe_not_double_counted_and_path_normalized(self):
        for _ in range(2):
            self.run_cli("submit", "--kind", "file", "--prompt", "same", "--cmd", "true", "--from", "ops/Mailbot")
        self.assertEqual(list(self.counts().values()), [{"mailbot": 1}])

    def test_norm_submitter(self):
        n = self.C.norm_submitter
        self.assertEqual([n(None), n(" "), n("Coordinator"), n("ops/mailbot/")], ["unknown", "unknown", "coordinator", "mailbot"])


del TestSafeSubmit  # don't re-run the imported tests here
if __name__ == "__main__":
    unittest.main()
