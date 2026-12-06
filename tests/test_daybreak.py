"""Daybreak Blue / --kind security regression tests (16 Nov 2026). No model calls, no auth reads."""
import json, os, shutil, sys, tempfile, unittest
from unittest.mock import patch
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb import backends as B, core as C

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbfixture
POLICY = sbfixture.policy()


class TestSecurityKind(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="sbdaybreak-")
        self.job = {"id": "j", "kind": "security", "workdir": self.d, "logdir": self.d}

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_kind_registered(self):
        self.assertIn("security", C.KINDS)
        self.assertEqual(POLICY["routes"]["security"], ["codex"])
        self.assertEqual(POLICY["models"]["codex_security"], "gpt-daybreak-blue-latest")
        self.assertEqual(POLICY["timeouts_minutes"]["security"], 45)

    def test_codex_security_argv_read_only_daybreak(self):
        with patch.object(B, "which", return_value="codex"):
            argv = B.Codex().argv(self.job, "", POLICY)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-daybreak-blue-latest")
        self.assertNotIn("sandbox_workspace_write.network_access=true", argv)
        self.assertEqual(argv[-1], "-")

    def test_codex_security_model_override(self):
        job = dict(self.job, model="gpt-daybreak-red-latest")
        with patch.object(B, "which", return_value="codex"):
            argv = B.Codex().argv(job, "", POLICY)
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-daybreak-red-latest")

    def test_coding_still_workspace_write(self):
        job = dict(self.job, kind="coding")
        with patch.object(B, "which", return_value="codex"):
            argv = B.Codex().argv(job, "", POLICY)
        self.assertEqual(argv[argv.index("-s") + 1], "workspace-write")
        self.assertIn("sandbox_workspace_write.network_access=true", argv)
        self.assertNotIn("-m", argv)

    def test_route_security_only_codex(self):
        root = tempfile.mkdtemp(prefix="sbdaybreak-root-")
        try:
            json.dump(POLICY, open(os.path.join(root, "policy.json"), "w"))
            st = C.Store(root)
            with patch.object(B, "which", return_value="codex"):
                order = C.route({"kind": "security"}, POLICY, st.ledger, check_auth=False)
            self.assertEqual([b for b, _ in order], ["codex"])
            self.assertIsNone(order[0][1])
            jid = st.submit("security", "read-only security analysis")
            self.assertEqual(st.read(jid)["kind"], "security")
        finally:
            shutil.rmtree(root)


if __name__ == "__main__":
    unittest.main()
