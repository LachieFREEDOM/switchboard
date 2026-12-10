"""Freeway routing hook in sb (10 Dec 2026): a --public-text job with nothing pinned tries the shortlist's free picks
for its kind first and falls through to its normal route. Private guards, pinned jobs, stale shortlist, fallback on a
free failure, and the enabled:false rollback are all checked here with fake adapters and a temp root."""
import datetime as dt, json, os, shutil, sys, tempfile, unittest
from unittest import mock
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
import sbfixture
from sb import core as C, backends as B, capabilities as CAP
from freeway import router as FW

DEEPSEEK = "opencode/deepseek-v4.1-flash-free"
PICKLE = "opencode/big-pickle"
GROQ = "openai/gpt-oss-120b"


def entry(model, provider, score=0.9, probe="3/3"):
    return {"model": model, "provider": provider, "tier": "zdr", "score": score, "probe_pass": probe, "latency_s": 3.0}


def shortlist(picks=None, hours_old=0.0, kinds=("general", "coding", "research", "file")):
    stamp = (dt.datetime.now().astimezone() - dt.timedelta(hours=hours_old)).isoformat(timespec="seconds")
    picks = picks if picks is not None else [entry(DEEPSEEK, "opencode"), entry(PICKLE, "opencode", 0.8)]
    return {"generated_at": stamp, "ranked_at": stamp,
            "by_kind": {k: {"pick_order": [p["model"] for p in picks], "picks": picks} for k in kinds}}


class Fake(B.Adapter):
    def __init__(self, name, results, signed=True):
        self.name = name; self.results = list(results); self.calls = []; self.signed = signed
    def available(self, job): return True, ""
    def signed_in(self, cache_path=None, now=None, force=False): return self.signed, "fake"
    def run(self, job, wrapped, wpath, pol, timeout_s, logdir):
        self.calls.append({"model": job.get("model"), "timeout_s": timeout_s})
        assert "Stop condition" in wrapped
        base = {"ok": False, "timeout": False, "rc": 1, "text": None, "tokens": 10, "detail": "boom", "raw": ""}
        base.update(self.results.pop(0)); return base


OK = {"ok": True, "rc": 0, "text": "done\n\nSB-STATUS: COMPLETE — fine"}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sbfw-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.pol = sbfixture.policy()
        self.pol["freeway"] = dict(self.pol.get("freeway") or {}, enabled=True, max_free_attempts=2, attempt_timeout_minutes=10)
        self.pol["writable_roots"] = dict(self.pol.get("writable_roots") or {}, deny=["/private/clients"])
        self.pol["slot_wait"] = {"enabled": True, "first_choice_max_s": 0, "after_failure_max_s": 0}
        json.dump(self.pol, open(os.path.join(self.root, "policy.json"), "w"))
        os.makedirs(os.path.join(self.root, "state", "freeway"))
        self.write_shortlist(shortlist())
        self.fakes = {"codex": Fake("codex", [OK, OK]), "claude": Fake("claude", [OK, OK]),
                      "opencode": Fake("opencode", [{}, {}, {}]), "groq": Fake("groq", [OK])}
        p = mock.patch.dict(B.ADAPTERS, self.fakes, clear=True); p.start(); self.addCleanup(p.stop)
        self.store = C.Store(self.root)

    def write_shortlist(self, sl):
        with open(os.path.join(self.root, "state", "freeway", "shortlist.json"), "w") as f:
            json.dump(sl, f)

    def meta(self, kind="file", **kw):
        m = {"kind": kind, "public_text": True, "prompt": "public task"}
        m.update(kw); return m

    def order(self, meta):
        return [b for b, skip in C.route(meta, self.pol, self.store.ledger) if not skip]

    def worker(self):
        return C.Worker(self.root, policy=self.pol, adapters=B.ADAPTERS)


class TestRoute(Base):
    def test_public_text_job_gets_free_pick_first_then_normal_route(self):
        m = self.meta("file")
        self.assertEqual(self.order(m), ["opencode", "codex", "claude"])
        self.assertEqual(m["freeway"]["models"], {"opencode": [DEEPSEEK, PICKLE]})
        self.assertTrue(any(r.startswith("Freeway pick for kind file") for r in m["freeway"]["reasons"]))
        pl = CAP.plan(m, "public task", self.pol, self.store.ledger, C.route, self.root)
        self.assertEqual([b for b, w in pl["order"] if not w][0], "opencode")
        self.assertTrue(any("Freeway pick" in r for r in pl["reasons"]))

    def test_disabled_flag_restores_old_behaviour_exactly(self):
        off = dict(self.pol, freeway=dict(self.pol["freeway"], enabled=False))
        m_on, m_off = self.meta("coding"), self.meta("coding")
        on = C.route(m_on, self.pol, self.store.ledger)
        baseline = C.route(m_off, off, self.store.ledger)
        self.assertNotIn("freeway", m_off)
        self.assertEqual(baseline, [e for e in on if e[0] != "opencode"])
        self.assertEqual(on[0][0], "opencode")

    def test_not_public_text_never_goes_free(self):
        m = self.meta("file", public_text=False)
        self.assertNotIn("opencode", self.order(m)); self.assertNotIn("freeway", m)

    def test_pinned_backend_or_model_untouched(self):
        for pin in ({"backend": "codex"}, {"model": "codex-x"}, {"agent": "lynx"}, {"studio": True}, {"cmd": "echo"}):
            m = self.meta("coding", **pin)
            C.route(m, self.pol, self.store.ledger)
            self.assertNotIn("freeway", m, pin)
        m = self.meta("coding", backend="codex")
        self.assertEqual(self.order(m), ["codex"])

    def test_secrets_refuse_free(self):
        m = self.meta("coding", secrets={"X": "bws:1"})
        self.assertNotIn("opencode", self.order(m))
        self.assertIn("--secrets", " ".join(m["freeway"]["reasons"]))

    def test_private_workdir_or_write_root_refuses_free(self):
        private = self.pol["writable_roots"]["deny"][-1]
        for key in ("workdir", "writable_roots"):
            m = self.meta("file", **{key: [private] if key == "writable_roots" else private})
            self.assertNotIn("opencode", self.order(m), key)
            self.assertEqual(m["freeway"]["models"], {})
            self.assertTrue(any("refused" in r and "private path" in r for r in m["freeway"]["reasons"]), m["freeway"])

    def test_stale_or_missing_shortlist_skips_free(self):
        self.write_shortlist(shortlist(hours_old=37))
        m = self.meta("file")
        self.assertEqual(self.order(m), ["codex", "claude"])
        self.assertTrue(any("stale" in r for r in m["freeway"]["reasons"]), m["freeway"])
        os.remove(os.path.join(self.root, "state", "freeway", "shortlist.json"))
        m = self.meta("file")
        self.assertEqual(self.order(m), ["codex", "claude"])
        self.assertTrue(any("no shortlist" in r for r in m["freeway"]["reasons"]))
        self.write_shortlist(shortlist(hours_old=35))
        self.assertEqual(self.order(self.meta("file"))[0], "opencode")

    def test_only_allowlisted_and_probe_passing_models(self):
        self.write_shortlist(shortlist([entry("opencode/not-listed-free", "opencode"), entry(DEEPSEEK, "opencode", probe="0/3"),
                                        entry(PICKLE, "opencode", 0.7)]))
        m = self.meta("coding")
        self.assertEqual(m and self.order(m)[0], "opencode")
        self.assertEqual(m["freeway"]["models"], {"opencode": [PICKLE]})
        self.assertTrue(any("not allow-listed" in r for r in m["freeway"]["reasons"]))
        self.assertTrue(any("never passed" in r for r in m["freeway"]["reasons"]))

    def test_kind_mapping_and_excluded_kinds(self):
        self.write_shortlist(shortlist(kinds=("general", "coding", "research", "file")))
        m = self.meta("long_context")
        self.assertEqual(self.order(m)[0], "opencode")
        self.assertIn("kind research", m["freeway"]["reasons"][0])
        m = self.meta("security")
        self.assertNotIn("opencode", self.order(m))
        self.assertIn("not in policy freeway.kinds", m["freeway"]["reasons"][0])

    def test_groq_pick_is_offered_only_through_freeway(self):
        self.write_shortlist(shortlist([entry(DEEPSEEK, "opencode"), entry(GROQ, "groq", 0.85)]))
        m = self.meta("research")
        self.assertEqual(self.order(m)[:2], ["opencode", "groq"])
        self.assertNotIn("groq", self.order(self.meta("research", public_text=False)))

    def test_notion_jobs_never_go_free(self):
        for flag in ("requires_notion", "offline_notion"):
            m = self.meta("research", **{flag: True})
            self.assertNotIn("opencode", self.order(m), flag)
            self.assertEqual(m["freeway"]["models"], {})
            self.assertIn("Notion", m["freeway"]["reasons"][0])

    def test_pick_order_is_deterministic(self):
        sl = shortlist()
        a = FW.picks(sl, "coding", self.pol); b = FW.picks(sl, "coding", self.pol)
        self.assertEqual(a, b)
        self.assertEqual([p["model"] for p in a["picks"]], [DEEPSEEK, PICKLE])


class TestExecute(Base):
    def run_job(self, kind="file", **extra):
        jid = self.store.submit(kind, "public task", extra=dict({"public_text": True}, **extra))
        w = self.worker(); meta = self.store.read(jid)
        status = w._execute(meta)
        return status, self.store.read(jid)

    def test_free_success_runs_on_free_model(self):
        self.fakes["opencode"].results[0] = dict(OK)
        status, m = self.run_job("file")
        self.assertEqual(status, "done")
        self.assertEqual((m["backend_used"], m["model"], m["freeway_used"]), ("opencode", DEEPSEEK, DEEPSEEK))
        self.assertEqual(self.fakes["opencode"].calls, [{"model": DEEPSEEK, "timeout_s": 600}])  # 10 min free deadline
        self.assertEqual(self.fakes["codex"].calls, [])
        self.assertEqual(m["attempts"][0]["freeway"], True)

    def test_free_failure_falls_through_next_pick_then_subscription(self):
        status, m = self.run_job("file")
        self.assertEqual(status, "done")
        self.assertEqual([c["model"] for c in self.fakes["opencode"].calls], [DEEPSEEK, PICKLE])
        self.assertEqual(m["backend_used"], "codex")
        self.assertIsNone(m["model"])  # the subscription attempt never inherits a free model id
        self.assertEqual([a["backend"] for a in m["attempts"]], ["opencode", "opencode", "codex"])

    def test_max_free_attempts_caps_free_tries(self):
        self.pol["freeway"]["max_free_attempts"] = 1
        status, m = self.run_job("file")
        self.assertEqual(status, "done")
        self.assertEqual([c["model"] for c in self.fakes["opencode"].calls], [DEEPSEEK])
        self.assertEqual(m["backend_used"], "codex")

    def test_free_reply_without_complete_status_falls_through(self):
        self.fakes["opencode"].results[0] = {"ok": True, "rc": 0, "text": "answer, quota exceeded rate limit"}  # no line
        self.fakes["opencode"].results[1] = {"ok": True, "rc": 0, "text": "half\n\nSB-STATUS: PARTIAL — ran out"}
        status, m = self.run_job("file")
        self.assertEqual((status, m["backend_used"]), ("done", "codex"))
        self.assertEqual([a["ok"] for a in m["attempts"]], [False, False, True])
        self.assertIn("SB-STATUS missing", m["attempts"][0]["detail"])
        self.assertIn("SB-STATUS PARTIAL", m["attempts"][1]["detail"])
        self.assertNotIn("freeway_used", m)
        self.assertIsNone(self.store.ledger.blocked("opencode"))  # model text never blocks the free backend

    def test_free_timeout_falls_through(self):
        self.fakes["opencode"].results[0] = {"timeout": True, "detail": "timed out"}
        status, m = self.run_job("file")
        self.assertEqual((status, m["backend_used"]), ("done", "codex"))

    def test_pinned_job_never_touched(self):
        jid = self.store.submit("coding", "public task", backend="codex", extra={"public_text": True})
        meta = self.store.read(jid); self.worker()._execute(meta); m = self.store.read(jid)
        self.assertEqual(m["backend_used"], "codex"); self.assertEqual(self.fakes["opencode"].calls, [])
        self.assertNotIn("freeway", m)

    def test_disabled_flag_runs_normal_route(self):
        self.pol["freeway"]["enabled"] = False
        json.dump(self.pol, open(os.path.join(self.root, "policy.json"), "w"))
        status, m = self.run_job("file")
        self.assertEqual((status, m["backend_used"]), ("done", "codex"))
        self.assertEqual(self.fakes["opencode"].calls, []); self.assertNotIn("freeway", m)



class TestNightly(unittest.TestCase):
    def test_nightly_script_parses_and_shows_usage(self):
        import subprocess
        r = subprocess.run([sys.executable, os.path.join(ROOT_DIR, "tools", "freeway_nightly.py"), "--help"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--skip-probe", r.stdout)


if __name__ == "__main__":
    unittest.main()
