"""Roadmap step 8: scorecard (backend x kind) and routing behind policy.scorecard_routing (default off)."""
import json, os, shutil, sys, tempfile, time, unittest
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR); sys.path.insert(0, os.path.join(ROOT_DIR, "tools"))
from sb import scorecard as SC, core as C, backends as B
from sb.ledger import Ledger
import replay_routes as RR


def mk(i, kind, tries, t=None, **kw):
    t = t or 1000.0 + i * 1000
    return {"id": f"j{i:03d}", "kind": kind, "created": t, "finished": t + 50, "status": "done" if tries[-1][1] else "failed",
            "backend_used": tries[-1][0] if tries[-1][1] else None, "submitter": "bot", "_phash": f"p{i}",
            "attempts": [{"backend": b, "ok": ok, "seconds": s} for b, ok, s in [(x[0], x[1], x[2] if len(x) > 2 else 10) for x in tries]], **kw}


def history():
    js = []
    for i in range(6):  # codex research fails 4/6 then claude saves it; claude research 8/8
        js.append(mk(i, "research", [("codex", False), ("claude", True, 100)] if i < 4 else [("codex", True, 50)]))
    for i in range(6, 10):
        js.append(mk(i, "research", [("claude", True, 120)]))
    js.append(mk(10, "research", [("grok", True, 5)]))  # one lucky grok run: too thin to matter
    return js


class TestScorecard(unittest.TestCase):
    def test_build_stats(self):
        c = SC.build(history())
        self.assertEqual((c["codex|research"]["n"], c["codex|research"]["ok"]), (6, 2))
        self.assertEqual(c["claude|research"]["success"], 1.0)
        self.assertEqual(c["claude|research"]["p50_s"], 110.0)
        self.assertEqual(c["claude|research"]["acceptance_n"], 8)

    def test_acceptance_resend_after_finish(self):
        js = [mk(0, "research", [("claude", True)]), mk(1, "research", [("claude", True)])]
        js[1]["_phash"] = js[0]["_phash"]; js[1]["created"] = js[0]["finished"] + 60  # re-sent after seeing the result
        c = SC.build(js); self.assertEqual(c["claude|research"]["accepted"], 1)

    def test_rank_conservative(self):
        c = SC.build(history())
        self.assertEqual(SC.rank(["codex", "claude", "grok"], "research", c), ["claude", "codex", "grok"])
        self.assertEqual(SC.rank(["grok", "codex"], "research", c), ["grok", "codex"])  # grok n=1: static kept
        self.assertEqual(SC.rank(["script", "codex", "claude"], "research", c)[0], "script")  # pinned stays first

    def test_causal_build(self):
        js = history()
        self.assertEqual(SC.build(js, before=js[0]["created"]), {})


class TestRouteFlag(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sbtest-"); self.L = Ledger(os.path.join(self.root, "state"))
        self.pol = json.load(open(os.path.join(ROOT_DIR, "policy.example.json")))
        os.makedirs(os.path.join(self.root, "jobs"))
        for m in history():
            d = os.path.join(self.root, "jobs", m["id"]); os.makedirs(d)
            json.dump({k: v for k, v in m.items() if not k.startswith("_")}, open(os.path.join(d, "meta.json"), "w"))
            open(os.path.join(d, "prompt.md"), "w").write(m["_phash"])
        self.saved = dict(B.ADAPTERS)
        for n in ("codex", "claude", "grok", "agy"):
            B.ADAPTERS[n] = type("F", (B.Adapter,), {"name": n, "available": lambda s, j: (True, ""),
                                                      "signed_in": lambda s, *a, **k: (True, "")})()

    def tearDown(self):
        B.ADAPTERS.clear(); B.ADAPTERS.update(self.saved); shutil.rmtree(self.root)

    def test_default_off_keeps_candidates_and_capacity_routing(self):
        self.assertFalse(json.load(open(os.path.join(ROOT_DIR, "policy.example.json")))["scorecard_routing"])
        o = C.route({"kind": "research"}, self.pol, self.L)
        self.assertEqual(set(b for b, _ in o), set(self.pol["routes"]["research"]))
        self.assertEqual(o, C.route({"kind": "research"}, self.pol, self.L, check_auth=False))

    def test_flag_on_reorders_only_eligible(self):
        pol = dict(self.pol, scorecard_routing=True)
        self.L.block("agy", time.time() + 999, "x", "quota")
        o = C.route({"kind": "research"}, pol, self.L)
        self.assertEqual([b for b, w in o if not w][:2], ["claude", "codex"])
        self.assertEqual(sorted(b for b, _ in o), sorted(self.pol["routes"]["research"]))  # same backends, none added
        self.assertTrue(dict(o)["agy"].startswith("blocked"))
        self.assertTrue(os.path.exists(os.path.join(self.root, "state", "scorecard.json")))
        self.assertEqual(C.route({"kind": "research", "backend": "codex"}, pol, self.L), [("codex", None)])  # forced: untouched

    def test_replay(self):
        summ, rows = RR.replay(SC.load_jobs(self.root), self.pol["routes"])
        self.assertEqual(summ["jobs"], 11)
        self.assertGreaterEqual(summ["expected_success_scorecard"], summ["expected_success_static"])
        self.assertIn("verdict", summ)


if __name__ == "__main__":
    unittest.main()
