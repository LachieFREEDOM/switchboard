"""Roadmap step 9: sb do infers a kind with rules; sb get; subcommand aliases."""
import importlib, json, os, shutil, sys, tempfile, unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
from sb.classify import infer
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import sbfixture


class TestInfer(unittest.TestCase):
    def test_coding_research_long_abstain(self):
        self.assertEqual(infer("fix the bug in parser.py")["kind"], "coding")
        self.assertFalse(infer("fix the bug in parser.py")["abstained"])
        self.assertEqual(infer("compare the two caching approaches")["kind"], "research")
        self.assertEqual(infer("x" * 12000)["kind"], "long_context")
        self.assertEqual(infer("summarize the entire paper on routing")["kind"], "long_context")
        ab = infer("reply OK")
        self.assertTrue(ab["abstained"])
        self.assertEqual(ab["backend"], "opencode")
        self.assertEqual(ab["kind"], "research")

    def test_flags_win_and_recipes_are_scripts(self):
        self.assertEqual(infer("reply OK", kind="coding")["kind"], "coding")
        self.assertIsNone(infer("reply OK", kind="coding")["backend"])
        self.assertEqual(infer("anything", repo="https://example.com/r.git")["kind"], "coding")
        pdf = infer("pdftotext docs/a.pdf")
        self.assertEqual((pdf["kind"], pdf["cmd"]), ("file", "pdftotext docs/a.pdf -"))
        tr = infer("transcribe notes/a.mp3")
        self.assertEqual(tr["cmd"], "whisper notes/a.mp3 --output_format txt")
        cv = infer("convert clip.mov to clip.mp4")
        self.assertEqual(cv["cmd"], "ffmpeg -y -i clip.mov clip.mp4")
        self.assertEqual(infer("research how to convert pdfs")["kind"], "research")
        bad = infer("pdftotext 'docs/a.pdf'")
        self.assertEqual(bad["kind"], "file")
        self.assertIsNone(bad["cmd"])  # metacharacters never become a shell command

    def test_explicit_backend_survives_abstain(self):
        self.assertEqual(infer("reply OK", backend="groq")["backend"], "groq")


class TestDoCli(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sbtest-")
        sbfixture.write(self.root)
        os.environ["SB_ROOT"] = self.root
        os.environ["SB_NO_ENSURE"] = "1"
        import sb.core as C
        import sb.cli as cli
        importlib.reload(C)
        importlib.reload(cli)
        self.cli, self.C = cli, C
        self.real_plan = cli.CAP.plan
        cli.CAP.plan = lambda meta, *a, **k: {
            "agent": None, "order": [("opencode", None), ("codex", None)],
            "reasons": [], "suggestions": [], "caps": {}}

    def tearDown(self):
        self.cli.CAP.plan = self.real_plan
        os.environ.pop("SB_ROOT", None)
        os.environ.pop("SB_NO_ENSURE", None)
        import sb.core as C
        import sb.cli as cli
        importlib.reload(C)
        importlib.reload(cli)
        shutil.rmtree(self.root)

    def run_cli(self, *argv):
        import contextlib, io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.cli.main(list(argv))
        return rc, out.getvalue().strip(), err.getvalue().strip()

    def test_do_abstain_pins_free_model_and_get_alias(self):
        rc, jid, err = self.run_cli("do", "reply OK", "--from", "test")
        self.assertEqual(rc, 0, err)
        m = self.C.Store(self.root).read(jid)
        self.assertEqual(m["backend"], "opencode")
        self.assertEqual(m["model"], "opencode/deepseek-v4.1-flash-free")
        self.assertTrue(m["inferred"]["abstained"])
        self.assertEqual(m["kind"], "research")
        m["status"] = "done"
        self.C.Store(self.root).write(m)
        open(os.path.join(self.root, "jobs", jid, "RESULT.md"), "w").write("OK\n")
        open(os.path.join(self.root, "jobs", jid, "done"), "w").write("done\n")
        rc, out, err = self.run_cli("get", jid)
        self.assertEqual(rc, 0, err)
        self.assertIn("OK", out)
        self.assertIn("backend: -", out)

    def test_do_coding_rule_and_submit_alias_still_works(self):
        rc, jid, err = self.run_cli("do", "fix the bug in parser.py")
        self.assertEqual(rc, 0, err)
        m = self.C.Store(self.root).read(jid)
        self.assertEqual(m["kind"], "coding")
        self.assertIsNone(m["backend"])
        rc, jid2, err = self.run_cli("submit", "--kind", "file", "--cmd", "printf hi", "--prompt", "count")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.C.Store(self.root).read(jid2)["kind"], "file")

    def test_recipe_sets_cmd(self):
        rc, jid, err = self.run_cli("do", "pdftotext docs/a.pdf")
        self.assertEqual(rc, 0, err)
        m = self.C.Store(self.root).read(jid)
        self.assertEqual(m["kind"], "file")
        self.assertEqual(m["cmd"], "pdftotext docs/a.pdf -")

    def test_agent_complete_alias_and_result_wait(self):
        rc, jid, err = self.run_cli("submit", "--kind", "research", "--prompt", "hello agent")
        self.assertEqual(rc, 0, err)
        path = os.path.join(self.root, "answer.md")
        open(path, "w").write("from the agent\n")
        rc, out, err = self.run_cli("agent", "complete", jid, "--result-file", path)
        self.assertEqual((rc, out), (0, "done"), err)
        rc, out, err = self.run_cli("result", jid, "--wait", "--timeout", "1")
        self.assertEqual(rc, 0, err)
        self.assertIn("from the agent", out)

    def test_status_without_id_includes_merged_sections(self):
        rc, out, err = self.run_cli("status")
        self.assertEqual(rc, 0, err)
        for section in ("# capacity", "# health", "# free-models", "# registry"):
            self.assertIn(section, out)

    def test_old_commands_still_parse(self):
        rc, out, err = self.run_cli("health")
        self.assertEqual(rc, 0, err)
        self.assertIn("worker:", out)
        rc, out, err = self.run_cli("capacity")
        self.assertEqual(rc, 0, err)
        self.assertIn("codex", out)
        rc, out, err = self.run_cli("get", "no-such-job")
        self.assertEqual(rc, 2)
        self.assertIn("no such job", err)
