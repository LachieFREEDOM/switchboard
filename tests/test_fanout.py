"""Roadmap step 10: --fanout N for research, headroom pick, concatenate, one free merge."""
import os, shutil, time, unittest
from test_do import TestDoCli
from test_switchboard import POLICY, Fake, mkroot
from sb import backends as B
from sb import core as C
from sb.fanout import select


class TestSelect(unittest.TestCase):
    def test_headroom_then_route_order(self):
        root = mkroot()
        try:
            L = C.Store(root).ledger
            cap = POLICY["daily_job_caps"]["codex"]
            for _ in range(cap - 1):
                L.record("codex", "start")
            L.block("agy", time.time() + 999, "auth", "auth")
            order = [("codex", None), ("claude", None), ("grok", None), ("agy", None), ("script", None)]
            self.assertEqual(select(order, 2, L, POLICY), ["claude", "grok"])
            L.record("codex", "start")  # daily cap spent: headroom 0
            self.assertEqual(select([("codex", None), ("claude", None), ("grok", "daily cap")], 2, L, POLICY), ["claude"])
        finally:
            shutil.rmtree(root)


class TestFanoutCli(TestDoCli):
    def _stub(self):
        self.cli.CAP.plan = lambda meta, *a, **k: {
            "agent": None,
            "order": [("codex", None), ("claude", None), ("grok", "blocked"), ("agy", None)],
            "reasons": [], "suggestions": [], "caps": {}}

    def test_picks_two_and_rejects_misuse(self):
        self._stub()
        rc, jid, err = self.run_cli("do", "--fanout", "2", "--from", "t", "compare cache designs")
        self.assertEqual(rc, 0, err)
        m = self.C.Store(self.root).read(jid)
        self.assertEqual(m["fanout_backends"], ["codex", "claude"])
        self.assertTrue(m["fanout_merge"])
        self.assertEqual(m["kind"], "research")
        self.assertIsNone(m["backend"])
        rc, jid2, err = self.run_cli("do", "--fanout", "2", "--from", "t", "reply OK")
        self.assertEqual(rc, 0, err)
        m2 = self.C.Store(self.root).read(jid2)
        self.assertIsNone(m2["backend"])
        self.assertIsNone(m2["model"])
        self.assertEqual(m2["kind"], "research")
        rc, _, err = self.run_cli("submit", "--kind", "coding", "--fanout", "2", "--prompt", "x", "--from", "t")
        self.assertEqual(rc, 2)
        self.assertIn("only for research", err)
        self.assertEqual(len(err.splitlines()), 1)
        rc, _, err = self.run_cli("submit", "--kind", "research", "--fanout", "1", "--prompt", "x", "--from", "t")
        self.assertEqual(rc, 2)
        self.assertIn("N >= 2", err)
        rc, _, err = self.run_cli("submit", "--kind", "research", "--fanout", "2", "--backend", "codex", "--prompt", "x", "--from", "t")
        self.assertEqual(rc, 2)
        self.assertIn("--backend", err)

    def test_no_merge_flag_stored(self):
        self._stub()
        rc, jid, err = self.run_cli("submit", "--kind", "research", "--fanout", "2", "--no-merge", "--prompt", "compare x", "--from", "t")
        self.assertEqual(rc, 0, err)
        self.assertFalse(self.C.Store(self.root).read(jid)["fanout_merge"])


class TestFanoutRun(unittest.TestCase):
    def setUp(self):
        self.root = mkroot()
        self.saved = dict(B.ADAPTERS)

    def tearDown(self):
        B.ADAPTERS.clear()
        B.ADAPTERS.update(self.saved)
        shutil.rmtree(self.root)

    def _install(self, **texts):
        fakes = {}
        for name in ("codex", "claude", "grok", "agy", "opencode"):
            spec = texts.get(name, {"ok": False, "detail": "unused"})
            f = Fake(name, [spec])
            B.ADAPTERS[name] = f
            fakes[name] = f
        return fakes

    def test_concat_and_one_free_merge(self):
        f = self._install(codex={"ok": True, "rc": 0, "text": "FROM CODEX"},
                          claude={"ok": True, "rc": 0, "text": "FROM CLAUDE"},
                          opencode={"ok": True, "rc": 0, "text": "MERGED ANSWER"})
        w = C.Worker(self.root, policy=POLICY, adapters=B.ADAPTERS)
        jid = w.store.submit("research", "compare a and b", extra={"fanout": 2, "fanout_merge": True,
                                                                    "fanout_backends": ["codex", "claude"],
                                                                    "public_text": True})
        self.assertEqual(w.execute(w.store.read(jid)), "done")
        body = open(os.path.join(w.store.jdir(jid), "RESULT.md")).read()
        self.assertIn("MERGED ANSWER", body)
        self.assertIn("FROM CODEX", body)
        self.assertIn("FROM CLAUDE", body)
        m = w.store.read(jid)
        self.assertEqual(m["backend_used"], "opencode")
        self.assertTrue(m["fanout_merged"])
        self.assertEqual(f["opencode"].calls, 1)
        self.assertEqual(f["grok"].calls, 0)
        merge_prompt = open(os.path.join(w.store.jdir(jid), "prompt.merge.md")).read()
        self.assertIn("independent research notes", merge_prompt)
        self.assertIn("Stop condition", merge_prompt)

    def test_partial_without_merge(self):
        f = self._install(codex={"ok": True, "rc": 0, "text": "FROM CODEX"},
                          claude={"detail": "boom", "raw": "segfault"})
        w = C.Worker(self.root, policy=POLICY, adapters=B.ADAPTERS)
        jid = w.store.submit("research", "compare a and b", extra={"fanout": 2, "fanout_merge": False,
                                                                    "fanout_backends": ["codex", "claude"]})
        self.assertEqual(w.execute(w.store.read(jid)), "done")
        body = open(os.path.join(w.store.jdir(jid), "RESULT.md")).read()
        self.assertIn("FROM CODEX", body)
        self.assertIn("claude", body)
        self.assertNotIn("# Merged", body)
        self.assertEqual(w.store.read(jid)["backend_used"], "codex")
        self.assertEqual(f["opencode"].calls, 0)

    def test_all_fail(self):
        self._install(codex={"detail": "boom"}, claude={"detail": "boom"})
        w = C.Worker(self.root, policy=POLICY, adapters=B.ADAPTERS)
        jid = w.store.submit("research", "compare a and b", extra={"fanout": 2, "fanout_merge": True,
                                                                    "fanout_backends": ["codex", "claude"]})
        self.assertEqual(w.execute(w.store.read(jid)), "failed")
        self.assertIn("every backend failed", open(os.path.join(w.store.jdir(jid), "RESULT.md")).read())
