"""Roadmap step 7: tools/weekly_report.py on a synthetic week (no AI, deterministic)."""
import datetime as dt, json, os, shutil, sys, tempfile, unittest
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "tools")); sys.path.insert(0, ROOT_DIR)
import weekly_report as W
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import sbfixture


def job(root, jid, created, status, kind="research", attempts=(), result="", **kw):
    d = os.path.join(root, "jobs", jid); os.makedirs(d)
    m = {"id": jid, "kind": kind, "status": status, "created": created, "finished": created + 60, "workdir": d + "/work",
         "attempts": [dict(a) for a in attempts], **kw}
    json.dump(m, open(os.path.join(d, "meta.json"), "w")); open(os.path.join(d, "RESULT.md"), "w").write(result)
    open(os.path.join(d, "prompt.md"), "w").write(kw.get("label", jid))


class TestWeeklyReport(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sbtest-"); os.makedirs(os.path.join(self.root, "state"))
        sbfixture.write(self.root)
        t0, _ = W.week_bounds(2026, 42); self.t = t0 + 3600
        bad = [{"backend": "codex", "ok": False, "seconds": 5, "detail": "exit 1"}]
        for i in range(5):  # codex research: 1/6 ok -> proposal to move it down
            job(self.root, f"j{i}", self.t + i, "failed" if i < 4 else "done",
                attempts=bad + ([{"backend": "claude", "ok": True, "seconds": 100}] if i == 4 else []),
                result="All backends failed: empty output" if i < 4 else "ok", submitter="BotA", label=f"L{i}")
        job(self.root, "j5", self.t + 10, "done", attempts=[{"backend": "codex", "ok": True, "seconds": 50, "tokens": 7}], submitter="bota", label="dup")
        job(self.root, "j6", self.t + 20, "done", attempts=[{"backend": "codex", "ok": True, "seconds": 70}], submitter="bota", label="dup")
        job(self.root, "j7", self.t + 30, "failed", result="Worker error:\nTraceback ...", submitter="coordinator", label="c")
        job(self.root, "j8", self.t + 40, "failed", result="FAILED by switchboard deadline: no reply", agent_now="peer", chase={"at": 1}, label="a")
        job(self.root, "j9", self.t - 3 * 86400, "done", submitter="x", label="lastweek")
        os.makedirs(os.path.join(self.root, "logs"))
        ts = dt.datetime.fromtimestamp(self.t).strftime("%Y-%m-%d %H:%M:%S")
        open(os.path.join(self.root, "logs", "supervisor.log"), "w").write(
            f"{ts} UTC supervisor start pid 1\n{ts} UTC heartbeat stale (1792137092s); killing worker\n{ts} UTC heartbeat stale (190s); killing worker\n")

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_report(self):
        out = os.path.join(self.root, "reports")
        self.assertEqual(W.main(["--week", "2026-42", "--root", self.root, "--out", out]), 0)
        R = json.load(open(os.path.join(out, "sb-week-2026-42.json")))
        md = open(os.path.join(out, "sb-week-2026-42.md")).read()
        self.assertEqual(R["jobs"], 9)
        self.assertEqual(R["volume"]["by_submitter"]["bota"], 7)  # case-folded
        self.assertEqual(R["outcomes"]["last_week_success_rate"], 1.0)
        fc = R["outcomes"]["failures_by_cause"]
        self.assertEqual(len(fc["empty_output"]), 4); self.assertEqual(fc["crash"], ["j7"]); self.assertEqual(fc["agent_no_reply"], ["j8"])
        row = next(r for r in R["backend_kind"] if r["backend"] == "codex")
        self.assertEqual((row["attempts"], row["p50_s"]), (7, 60.0))
        self.assertEqual(next(r for r in R["backend_kind"] if r["backend"] == "claude")["fallback_hits"], 1)
        self.assertEqual(R["agents"]["peer"]["chases"], 1); self.assertEqual(R["agents"]["peer"]["deadline_fails"], 1)
        st = R["stability"]
        self.assertEqual((st["kills_empty_heartbeat"], st["kills_real_stall"], st["supervisor_starts"]), (1, 1, 1))
        self.assertEqual(st["duplicate_submits"], [["j5", "j6"]])
        self.assertIn("routes.research: move codex down one place", R["proposals"]["rules"][0])
        self.assertFalse(R["proposals"]["applied"])
        self.assertEqual(json.load(open(os.path.join(self.root, "policy.json")))["routes"]["research"][0], "codex")  # never applied
        for h in ("## 1. Volume", "## 2. Outcomes", "## 3. Backend x kind", "## 4. Capacity", "## 5. Agents",
                  "## 6. Stability", "## 7. Adoption", "## 8. Proposed rules", "```diff"):
            self.assertIn(h, md)


if __name__ == "__main__":
    unittest.main()
