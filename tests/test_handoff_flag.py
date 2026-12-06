"""sb submit --handoff / HANDOFF_ID (ops handoff tracker, 17 Nov 2026): stored in meta.json via extra."""
import argparse, os, sys, unittest
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
from sb import cli


class FakeStore:
    def __init__(self):
        self.extra = "unset"

    def submit(self, *a, **kw):
        self.extra = kw.get("extra")
        return "J1"

    def read(self, jid):
        return {"created": 9e12}


def args(**kw):
    base = dict(submitter="Coordinator", model=None, backend=None, prompt_file=None, prompt="do it", kind="coding",
                workdir=None, repo=None, ref=None, cmd="true", timeout_min=None, studio=False, label=None,
                agent=None, no_agents=False, handoff=None, json=False)
    base.update(kw)
    return argparse.Namespace(**base)


class TestHandoffFlag(unittest.TestCase):
    def run_submit(self, env=None, **kw):
        st = FakeStore()
        env = dict({k: v for k, v in os.environ.items() if k != "HANDOFF_ID"}, **(env or {}))
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("builtins.print"):
            cli._submit(args(**kw), st)
        return st.extra

    def test_flag_and_env(self):
        self.assertEqual(self.run_submit(handoff="H-20261117-ab12"), {"handoff": "H-20261117-ab12"})
        self.assertEqual(self.run_submit(env={"HANDOFF_ID": "H-20261117-cd34"}), {"handoff": "H-20261117-cd34"})

    def test_absent_is_unchanged(self):
        self.assertIsNone(self.run_submit())

    def test_bad_id_refused(self):
        with self.assertRaises(ValueError):
            self.run_submit(handoff="T-123")

    def test_parser_accepts_flag(self):
        p = argparse.ArgumentParser()
        cli.add_job_flags(p, False)
        self.assertEqual(p.parse_args(["--handoff", "H-20261117-ab12"]).handoff, "H-20261117-ab12")
        self.assertIsNone(p.parse_args([]).handoff)

if __name__ == "__main__":
    unittest.main()
