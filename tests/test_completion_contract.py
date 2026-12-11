"""17 Nov 2026 RED ALERT: completion contract, never-silent alert, preflight writable roots (job f9e704)."""
import copy, json, os, shutil, sys, unittest
from pathlib import Path
from unittest import mock

import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb import backends as B, core as C, completion as CP
POLICY = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "policy.example.json")))
POLICY["agents"]["send_enabled"] = False


class Fake(B.Adapter):
    def __init__(self, name, results):
        self.name = name; self.results = list(results)
    def available(self, job): return True, ""
    def signed_in(self, cache_path=None, now=None): return True, "fake"
    def run(self, job, wrapped, wpath, pol, timeout_s, logdir):
        base = {"ok": False, "timeout": False, "rc": 1, "text": None, "tokens": 10, "detail": "", "raw": ""}
        base.update(self.results.pop(0)); return base

F9 = ("Blocked by the filesystem write boundary: canonical Worker files and the required audit records are "
      "outside this job's writable paths.\n\nVerified q1-q5 match exactly. No deployment occurred. /workspace/app")


STATUS_CASES = json.loads((Path(__file__).parent / "fixtures" / "status_contract.txt").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", STATUS_CASES, ids=[case["name"] for case in STATUS_CASES])
def test_shared_status_contract(case):
    assert CP.parse(case["text"]) == tuple(case["expected"])


def mkroot(rel):
    import tempfile
    d = tempfile.mkdtemp(prefix="sbcc-")
    pol = copy.deepcopy(POLICY); pol["reliability"] = dict(pol.get("reliability") or {}, **rel)
    json.dump(pol, open(os.path.join(d, "policy.json"), "w"))
    return d, pol


class TestParse(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(CP.verdict("all good\nSB-STATUS: COMPLETE — shipped v2"), ("done", "COMPLETE", "shipped v2"))
        self.assertEqual(CP.verdict("x\n**SB-STATUS: BLOCKED** - could not write /workspace/app")[0:2], ("blocked", "BLOCKED"))
        self.assertEqual(CP.verdict("SB-STATUS: PARTIAL — 2 of 3 done")[0], "blocked")
        self.assertEqual(CP.verdict("SB-STATUS: FAILED: tests red")[0], "failed")
        self.assertEqual(CP.verdict("Done, all shipped.")[0], "unverified")

    def test_last_line_wins(self):  # the footer example lines echoed early must not count over the real final line
        self.assertEqual(CP.parse("SB-STATUS: COMPLETE — example\n...\nSB-STATUS: BLOCKED — real")[0], "BLOCKED")

    def test_status_must_end_result(self):
        self.assertEqual(CP.verdict("SB-STATUS: COMPLETE — example\nStill working")[0], "unverified")

    def test_f9e704_classified(self):
        self.assertTrue(CP.looks_blocked(F9))
        meta = {"id": "j", "workdir": "/workspace/switchboard/jobs/j/work"}
        self.assertEqual(CP.classify(F9, meta), "wrong_workdir")
        self.assertEqual(CP.classify(F9, {"id": "j", "workdir": "/workspace/app"}), "sandbox_write")

    def test_false_positives(self):
        self.assertFalse(CP.looks_blocked("All done. Blockers: none. Not blocked by anything."))
        self.assertFalse(CP.looks_blocked("Status: DONE\nRELAY result... earlier step was blocked by DNS, retried OK"))


class TestWorkerContract(unittest.TestCase):
    def setUp(self):
        self.saved = dict(B.ADAPTERS)
    def tearDown(self):
        B.ADAPTERS.clear(); B.ADAPTERS.update(self.saved); shutil.rmtree(self.root)

    def run_job(self, text, rel):
        self.root, pol = mkroot(rel)
        f = Fake("codex", [{"ok": True, "rc": 0, "text": text}])
        for n in ("claude", "grok", "agy", "opencode", "cursor_cli"):
            B.ADAPTERS[n] = Fake(n, [])
        B.ADAPTERS["codex"] = f
        w = C.Worker(self.root, policy=pol, adapters=B.ADAPTERS)
        jid = w.store.submit("coding", "publish blueprint", backend="codex", submitter="Coordinator", label="t1100")
        return w, jid, w.execute(w.store.read(jid))

    def alerts(self):
        p = os.path.join(self.root, "state", "alerts.jsonl")
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

    def test_off_is_backcompat(self):
        w, jid, st = self.run_job(F9, {"completion_contract": False, "never_silent": False})
        self.assertEqual(st, "done"); self.assertEqual(self.alerts(), [])
        self.assertNotIn("SB-STATUS", open(os.path.join(w.store.jdir(jid), "prompt.wrapped.md")).read())

    def test_blocked_alerts(self):
        rel = {"completion_contract": True, "never_silent": True,
               "notify_cmd": [sys.executable, "-c", "pass", "{id}"]}
        w, jid, st = self.run_job(F9 + "\nSB-STATUS: BLOCKED — codex could not write /workspace/app", rel)
        self.assertEqual(st, "blocked")
        m = w.store.read(jid)
        self.assertEqual(m["sb_status"]["label"], "BLOCKED"); self.assertEqual(m["sb_status"]["category"], "wrong_workdir")
        self.assertIn("SB-STATUS: COMPLETE", open(os.path.join(w.store.jdir(jid), "prompt.wrapped.md")).read())
        a = self.alerts(); self.assertEqual(len(a), 1); self.assertEqual(a[0]["level"], "JOB_BLOCKED")
        self.assertIn("could not write", a[0]["msg"]); self.assertEqual(a[0]["submitter"], "Coordinator")
        self.assertIn("blocked", C.TERMINAL)

    def test_missing_line_unverified(self):
        w, jid, st = self.run_job("Shipped it.", {"completion_contract": True, "never_silent": True, "notify_cmd": []})
        self.assertEqual(st, "unverified"); self.assertEqual(self.alerts()[0]["level"], "JOB_UNVERIFIED")

    def test_complete_is_silent(self):
        w, jid, st = self.run_job("ok\nSB-STATUS: COMPLETE — published", {"completion_contract": True, "never_silent": True, "notify_cmd": []})
        self.assertEqual(st, "done"); self.assertEqual(self.alerts(), [])

    def test_external_complete_parses_line(self):
        self.root, pol = mkroot({"completion_contract": True, "never_silent": True, "notify_cmd": []})
        st = C.Store(self.root); jid = st.submit("research", "x", submitter="Keep")
        m = st.complete(jid, "RELAY says\nSB-STATUS: PARTIAL — half", status="done")
        self.assertEqual(m["status"], "blocked")
        jid2 = st.submit("research", "y"); self.assertEqual(st.complete(jid2, "plain reply")["status"], "unverified")


class TestPreflight(unittest.TestCase):
    def setUp(self):
        # These tests name /workspace/ops. Pretend it exists so they do not depend on the host's filesystem.
        real = os.path.isdir
        p = mock.patch("os.path.isdir", lambda d: True if d == "/workspace/ops" else real(d)); p.start(); self.addCleanup(p.stop)

    def test_roots(self):
        pol = {"writable_roots": {"allowed_prefixes": ["/workspace/"], "deny": []}}
        r = CP.writable_roots("edit /workspace/ops/x.py and /workspace/switchboard/jobs/abc/work and /etc/passwd",
                              None, "/workspace/switchboard/jobs", pol)
        self.assertEqual(r, ["/workspace/ops"])
        pol["writable_roots"]["deny"] = ["/workspace/ops"]
        self.assertEqual(CP.writable_roots("edit /workspace/ops/x.py", None, "/j", pol), [])

    def test_codex_add_dir(self):
        job = {"kind": "coding", "workdir": "/workspace/switchboard", "logdir": "/tmp", "writable_roots": ["/workspace/ops"]}
        a = B.Codex().argv(job, "/tmp/w", POLICY)
        i = a.index("--add-dir"); self.assertEqual(a[i + 1], "/workspace/ops")
        self.assertNotIn("--add-dir", B.Codex().argv(dict(job, writable_roots=[]), "/tmp/w", POLICY))

    def test_route_skips_sandboxed(self):
        import tempfile
        pol = copy.deepcopy(POLICY); pol["reliability"] = {"sandboxed_backends": ["cursor_cli"]}
        saved = dict(B.ADAPTERS)
        try:
            for n in pol["routes"]["coding"]:
                B.ADAPTERS[n] = Fake(n, [])
            from sb.ledger import Ledger
            L = Ledger(tempfile.mkdtemp())
            out = dict(C.route({"kind": "coding", "writable_roots": ["/workspace/ops"]}, pol, L))
            if "cursor_cli" in out:
                self.assertTrue(out["cursor_cli"].startswith("sandboxed"))
        finally:
            B.ADAPTERS.clear(); B.ADAPTERS.update(saved)




class TestFinishContract(unittest.TestCase):
    def test_script_bypass_is_closed_and_attention_is_persisted(self):
        root, _ = mkroot({"completion_contract": True, "never_silent": True, "notify_cmd": []})
        try:
            store = C.Store(root)
            jid = store.submit("file", "script", cmd="true", submitter="Transcriber")
            self.assertEqual(store._finish(store.read(jid), "done", "plain output"), "unverified")
            self.assertEqual(store.read(jid)["attention"], "NEEDS-ATTENTION")
            alerts = [json.loads(x) for x in open(os.path.join(root, "state", "alerts.jsonl"))]
            self.assertEqual(alerts[0]["submitter"], "Transcriber")
        finally:
            shutil.rmtree(root)


class TestScriptReceipts(unittest.TestCase):
    def test_explicit_block_is_not_promoted(self):
        text, _, error = B.Script().parse({}, "SB-STATUS: BLOCKED — input unavailable", "", None)
        self.assertIsNone(error)
        self.assertEqual(CP.verdict(text)[0], "blocked")

    def test_nonzero_exit_cannot_claim_success(self):
        root, _ = mkroot({"completion_contract": True, "never_silent": True, "notify_cmd": []})
        try:
            store = C.Store(root)
            jid = store.submit("file", "script", cmd="false")
            self.assertEqual(store._finish(store.read(jid), "failed", "SB-STATUS: COMPLETE — false claim"), "failed")
        finally:
            shutil.rmtree(root)


if __name__ == '__main__':
    unittest.main()
