import json, os, sys, shutil, tempfile, time, unittest, io
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb import ledger as LG, backends as B, core as C
from sb import agents as _AG
def stub_consumer_validation(case):
    """The peer/relay consumer scripts are external and not in this repo. Live agents validate as 'ok' here;
    planned agents still go through the real validator, so their refusal path stays tested."""
    from unittest import mock
    real = _AG.validate
    def fake(spec, env_path):
        return (True, "envelope valid (consumer stubbed in tests)") if spec.get("status") == "live" else real(spec, env_path)
    patcher = mock.patch.object(_AG, "validate", fake); patcher.start(); case.addCleanup(patcher.stop)


def _no_send(argv, timeout=120):
    raise AssertionError("tests must not send to a real bridge")
_REAL_SEND = _AG.send
_AG.send = _no_send

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sbfixture
POLICY = sbfixture.policy()  # hermetic: no completion contract / never_silent / notify_cmd
# Tests must never reach a real bridge: no BWS token, sending off, and sb.agents.send replaced below.
os.environ.pop("BWS_ACCESS_TOKEN", None)
POLICY["agents"]["send_enabled"] = False


def mkroot():
    d = tempfile.mkdtemp(prefix="sbtest-")
    json.dump(POLICY, open(os.path.join(d, "policy.json"), "w"))
    return d


class Fake(B.Adapter):
    def __init__(self, name, results, signed=True):
        self.name = name; self.results = list(results); self.calls = 0; self.signed = signed
    def available(self, job): return True, ""
    def signed_in(self, cache_path=None, now=None): return self.signed, "fake"
    def run(self, job, wrapped, wpath, pol, timeout_s, logdir):
        self.calls += 1
        assert "Stop condition" in wrapped
        r = self.results.pop(0)
        base = {"ok": False, "timeout": False, "rc": 1, "text": None, "tokens": 10, "detail": "", "raw": ""}
        base.update(r); return base


class TestParse(unittest.TestCase):
    now = 1_800_000_000.0
    def test_relative(self):
        self.assertAlmostEqual(LG.parse_reset("Rate limited. Try again in 3 hours 20 minutes", self.now), self.now + 12000)
        self.assertAlmostEqual(LG.parse_reset("retry after 120 seconds", self.now), self.now + 120)
        self.assertAlmostEqual(LG.parse_reset("usage limit; resets in 2h", self.now), self.now + 7200)
    def test_iso(self):
        import datetime as d; self.assertEqual(LG.parse_reset("limit reached, resets at 2027-01-15T05:00:00Z", self.now), d.datetime(2027,1,15,5,tzinfo=d.timezone.utc).timestamp())
    def test_epoch(self):
        self.assertEqual(LG.parse_reset('{"error":"429","resets_at": 1800009999}', self.now), 1800009999.0)
    def test_clock(self):
        t = LG.parse_reset("You've hit your limit · resets 3pm", self.now)
        self.assertTrue(self.now < t <= self.now + 86400)
    def test_none(self):
        self.assertIsNone(LG.parse_reset("segfault", self.now))
    def test_classify(self):
        self.assertEqual(LG.classify_failure("Error: 429 Too Many Requests"), "quota")
        self.assertEqual(LG.classify_failure("You've reached your usage limit"), "quota")
        self.assertEqual(LG.classify_failure("Not logged in. Run `agent login`"), "auth")
        self.assertEqual(LG.classify_failure("Traceback: KeyError"), "error")


class TestLedger(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.L = LG.Ledger(self.d)
    def tearDown(self): shutil.rmtree(self.d)
    def test_block_cycle(self):
        now = time.time()
        self.assertIsNone(self.L.blocked("codex", now))
        self.L.block("codex", now + 100, "quota", "quota", now)
        self.assertEqual(self.L.blocked("codex", now)["kind"], "quota")
        self.assertIsNone(self.L.blocked("codex", now + 101))
        self.L.clear("codex"); self.assertIsNone(self.L.blocked("codex", now))
    def test_counts(self):
        for _ in range(3): self.L.record("grok", "start", "j")
        self.L.record("grok", "ok", "j", seconds=30, tokens=500)
        self.L.record("grok", "quota", "j", detail="429")
        self.assertEqual(self.L.jobs_today("grok"), 3)
        s = self.L.summary(["grok", "codex"])["grok"]
        self.assertEqual((s["today_ok"], s["today_fail"], s["today_tokens"]), (1, 1, 500))
        self.assertEqual(s["last_error"]["event"], "quota")


class TestPolicyRouting(unittest.TestCase):
    def setUp(self):
        self.root = mkroot(); self.store = C.Store(self.root)
    def tearDown(self): shutil.rmtree(self.root)
    def test_policy_ok(self):
        C.load_policy(self.root)
    def test_forbidden_backend(self):
        p = dict(POLICY); p["routes"] = {"coding": ["openrouter"]}
        json.dump(p, open(os.path.join(self.root, "policy.json"), "w"))
        with self.assertRaises(ValueError): C.load_policy(self.root)
    def test_forbidden_effort(self):
        p = json.loads(json.dumps(POLICY)); p["reasoning_effort"]["codex"] = "xhigh"
        json.dump(p, open(os.path.join(self.root, "policy.json"), "w"))
        with self.assertRaises(ValueError): C.load_policy(self.root)
    def test_route_skips(self):
        saved = dict(B.ADAPTERS)
        try:
            for n in ("codex", "claude", "grok", "cursor_cli", "agy"):
                B.ADAPTERS[n] = Fake(n, [], signed=(n != "claude"))
            L = self.store.ledger
            L.block("grok", time.time() + 999, "429", "quota")
            for _ in range(POLICY["daily_job_caps"]["cursor_cli"]): L.record("cursor_cli", "start")
            r = dict(C.route({"kind": "coding"}, POLICY, L))
            self.assertIn("no --repo", r["cursor_cloud"])
            self.assertIsNone(r["codex"])
            self.assertIn("not signed in", r["claude"])
            self.assertIn("blocked", r["grok"])
            self.assertIn("daily cap", r["cursor_cli"])
        finally:
            B.ADAPTERS.clear(); B.ADAPTERS.update(saved)


class TestWorker(unittest.TestCase):
    def setUp(self):
        stub_consumer_validation(self)
        self.root = mkroot(); self.saved = dict(B.ADAPTERS)
    def tearDown(self):
        B.ADAPTERS.clear(); B.ADAPTERS.update(self.saved); shutil.rmtree(self.root)
    def run_job(self, fakes, kind="research", **kw):
        for f in fakes: B.ADAPTERS[f.name] = f
        w = C.Worker(self.root, policy=POLICY, adapters=B.ADAPTERS)
        jid = w.store.submit(kind, "do the thing", **kw)
        status = w.execute(w.store.read(jid))
        return w, jid, status
    def files(self, w, jid):
        d = w.store.jdir(jid)
        return {f for f in os.listdir(d)}
    def test_success_first(self):
        f1 = Fake("codex", [{"ok": True, "rc": 0, "text": "ANSWER"}])
        w, jid, st = self.run_job([f1, Fake("claude", []), Fake("grok", []), Fake("agy", [])])
        self.assertEqual(st, "done")
        self.assertEqual(open(os.path.join(w.store.jdir(jid), "RESULT.md")).read().strip(), "ANSWER")
        self.assertTrue({"prompt.md", "RESULT.md", "meta.json", "done"} <= self.files(w, jid))
        self.assertEqual(w.store.read(jid)["backend_used"], "codex")
    def test_fallback_and_quota_block(self):
        f1 = Fake("codex", [{"detail": "exit 1", "raw": "ERROR: You've hit your usage limit. Try again in 2 hours"}])
        f2 = Fake("claude", [{"detail": "exit 1", "raw": "Not logged in · Please run /login"}])
        f3 = Fake("grok", [{"ok": True, "rc": 0, "text": "from grok"}])
        w, jid, st = self.run_job([f1, f2, f3, Fake("agy", [])])
        self.assertEqual(st, "done"); self.assertEqual(w.store.read(jid)["backend_used"], "grok")
        b = w.store.ledger.blocked("codex"); self.assertEqual(b["kind"], "quota")
        self.assertAlmostEqual(b["blocked_until"], time.time() + 7200, delta=60)
        self.assertEqual(w.store.ledger.blocked("claude")["kind"], "auth")
        self.assertIsNone(w.store.ledger.blocked("grok"))
        # next job skips blocked codex/claude without calling them
        jid2 = w.store.submit("research", "again"); f3.results.append({"ok": True, "rc": 0, "text": "ok2"})
        w.execute(w.store.read(jid2))
        self.assertEqual((f1.calls, f2.calls, f3.calls), (1, 1, 2))
    def test_all_fail(self):
        fs = [Fake(n, [{"detail": "boom", "raw": "segfault"}]) for n in ("codex", "claude", "grok", "agy")]
        w, jid, st = self.run_job(fs)
        self.assertEqual(st, "failed")
        self.assertIn("All backends failed", open(os.path.join(w.store.jdir(jid), "RESULT.md")).read())
        self.assertEqual(open(os.path.join(w.store.jdir(jid), "done")).read().strip(), "failed")
        self.assertEqual(len(w.store.read(jid)["attempts"]), 4)
    def test_timeout_no_block(self):
        f1 = Fake("codex", [{"timeout": True, "detail": "timeout after 5s"}]); f2 = Fake("claude", [{"ok": True, "rc": 0, "text": "x"}])
        w, jid, st = self.run_job([f1, f2, Fake("grok", []), Fake("agy", [])])
        self.assertEqual(st, "done"); self.assertIsNone(w.store.ledger.blocked("codex"))
    def test_forced_backend_no_fallback(self):
        f1 = Fake("grok", [{"detail": "boom"}]); f2 = Fake("codex", [])
        w, jid, st = self.run_job([f1, f2], backend="grok")
        self.assertEqual(st, "failed"); self.assertEqual(f2.calls, 0)
    def test_script_real(self):
        w = C.Worker(self.root, policy=POLICY)
        jid = w.store.submit("file", "count lines", cmd="printf 'a\\nb\\n' | wc -l")
        self.assertEqual(w.execute(w.store.read(jid)), "done")
        self.assertEqual(open(os.path.join(w.store.jdir(jid), "RESULT.md")).read().strip(), "2\n\nSB-STATUS: COMPLETE — script exited 0")
        self.assertEqual(w.store.read(jid)["backend_used"], "script")
    def test_studio_goes_to_relay_dry_run(self):
        f = Fake("codex", [])
        for f_ in [f, Fake("claude", []), Fake("grok", []), Fake("agy", [])]: B.ADAPTERS[f_.name] = f_
        w = C.Worker(self.root, policy=POLICY, adapters=B.ADAPTERS)
        jid = w.store.submit("coding", "List the files in ~/switchboard on the Studio", studio=True); st = w.execute(w.store.read(jid))
        self.assertEqual(st, "awaiting_dispatch"); self.assertEqual(f.calls, 0)
        m = w.store.read(jid); self.assertEqual(m["dispatch"]["agent"], "relay"); self.assertTrue(m["dispatch"]["valid"])
        self.assertFalse(os.path.exists(os.path.join(w.store.jdir(jid), "done")))
        self.assertIn("NOT sent", open(os.path.join(w.store.jdir(jid), "RESULT.md")).read())
    def test_cancel_queued(self):
        s = C.Store(self.root); jid = s.submit("research", "x")
        self.assertEqual(s.cancel(jid), "cancelled"); self.assertEqual(s.read(jid)["status"], "cancelled")
    def test_cancel_flag_survives_stale_write(self):
        s = C.Store(self.root); jid = s.submit("research", "x")
        stale = s.read(jid); m = s.read(jid); m["status"] = "running"; s.write(m)
        s.cancel(jid); stale["status"] = "running"; s.write(stale)
        self.assertTrue(s.read(jid).get("cancel_requested"))

    def test_recover(self):
        w = C.Worker(self.root, policy=POLICY); jid = w.store.submit("research", "x")
        m = w.store.read(jid); m["status"] = "running"; w.store.write(m)
        w.recover(); self.assertEqual(w.store.read(jid)["status"], "queued")
    def test_tick_threads(self):
        f = Fake("codex", [{"ok": True, "rc": 0, "text": "t"}]); B.ADAPTERS["codex"] = f
        w = C.Worker(self.root, policy=POLICY); jid = w.store.submit("research", "x", backend="codex")
        w.tick()
        for _ in range(50):
            if w.store.read(jid)["status"] == "done": break
            time.sleep(0.1)
        self.assertEqual(w.store.read(jid)["status"], "done")
    def test_tick_skips_busy_fixed_backend(self):  # T-1045
        f = Fake("codex", [{"ok": True, "rc": 0, "text": "t"}]); B.ADAPTERS["codex"] = f
        w = C.Worker(self.root, policy=POLICY)
        w.busy["codex"] = POLICY.get("backend_concurrency", {}).get("codex", 1)
        jid = w.store.submit("research", "x", backend="codex")
        w.tick()
        self.assertEqual(w.store.read(jid)["status"], "queued"); self.assertNotIn(jid, w.running)
        self.assertEqual(f.calls, 0)
        w.busy["codex"] = 0; w.tick()
        for _ in range(50):
            if w.store.read(jid)["status"] == "done": break
            time.sleep(0.1)
        self.assertEqual(w.store.read(jid)["status"], "done")
    def test_tick_one_start_per_free_backend_slot(self):  # T-1045: two pinned jobs, one codex slot
        w = C.Worker(self.root, policy=dict(POLICY, concurrency=5, backend_concurrency={"codex": 1}))
        w._run_thread = lambda m: None  # don't execute; only check what tick admits
        a = w.store.submit("research", "a", backend="codex"); b = w.store.submit("research", "b", backend="codex")
        w.tick()
        self.assertEqual(len(w.running & {a, b}), 1)


class TestAdapters(unittest.TestCase):
    def test_clean_env(self):
        os.environ.update({"OPENAI_API_KEY": "x", "OPENROUTER_API_KEY": "y", "CURSOR_AGENT": "1", "MY_SECRET": "z", "KEEPME": "1"})
        e = B.clean_env({"CLAUDE_CODE_OAUTH_TOKEN": "t"})
        for k in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "CURSOR_AGENT", "MY_SECRET"): self.assertNotIn(k, e)
        self.assertEqual(e["KEEPME"], "1"); self.assertEqual(e["CLAUDE_CODE_OAUTH_TOKEN"], "t")
    def test_wrap(self):
        w = B.wrap_prompt("task", 30, 40); self.assertIn("Stop condition", w); self.assertIn("30 minutes", w)
    def test_real_timeout_kills(self):
        d = tempfile.mkdtemp(); a = B.Script()
        job = {"id": "t", "cmd": "sleep 30", "workdir": d, "logdir": d}
        t0 = time.time(); r = a.run(job, "x", os.path.join(d, "p"), POLICY, 1, d)
        self.assertTrue(r["timeout"]); self.assertLess(time.time() - t0, 15); shutil.rmtree(d)
    def test_cursor_model_guard(self):
        bad = set(POLICY["forbidden_effort_values"])
        B.CursorCloud.check_model({"id": "composer-2"}, bad)
        for m in ({"id": "claude-opus-max"}, {"id": "gpt-5", "params": [{"id": "reasoning", "value": "xhigh"}]},
                  {"id": "grok-4.7", "params": [{"id": "max", "value": "true"}]}):
            with self.assertRaises(ValueError): B.CursorCloud.check_model(m, bad)
    def test_codex_and_claude_parse(self):
        d = tempfile.mkdtemp(); out = os.path.join(d, "codex.last.md"); open(out, "w").write("final")
        t, tok, err = B.Codex().parse({}, '{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":7}}\n', "", out)
        self.assertEqual((t, tok, err), ("final", 12, None))
        t, tok, err = B.Claude().parse({}, json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "hi", "usage": {"input_tokens": 3, "output_tokens": 4}}), "", "")
        self.assertEqual((t, tok, err), ("hi", 7, None))
        t, tok, err = B.Claude().parse({}, json.dumps({"is_error": True, "result": "Claude AI usage limit reached|1800000000"}), "", "")
        self.assertIsNone(t); self.assertIn("usage limit", err); shutil.rmtree(d)

    def test_claude_parse_preserves_turn_limit_with_result_text(self):
        event = {"subtype": "error_max_turns", "is_error": True, "result": "Turn budget exhausted"}
        self.assertEqual(B.Claude().parse({}, json.dumps(event), "", ""), (None, None, "error_max_turns"))


class TestGrokParse(unittest.TestCase):
    def test_parse(self):
        ev = [{"type": "text", "data": "I'll do it"}, {"type": "tool_call", "toolName": "write"},
              {"type": "text", "data": "DO"}, {"type": "text", "data": "NE"},
              {"type": "end", "stopReason": "end_turn", "usage": {"total_tokens": 99}}]
        self.assertEqual(B.Grok().parse({}, "\n".join(map(json.dumps, ev)), "", ""), ("DONE", 99, None))
        ev[-1]["stopReason"] = "cancelled"
        self.assertIsNone(B.Grok().parse({}, "\n".join(map(json.dumps, ev)), "", "")[0])


class FakeResp(io.BytesIO):
    def __init__(self, status, obj): super().__init__(json.dumps(obj).encode()); self.status = status
    def __enter__(self): return self
    def __exit__(self, *a): pass


class TestCursorCloud(unittest.TestCase):
    def mk(self, run_status_seq, tokens_seq):
        calls = []
        seq = list(run_status_seq); toks = list(tokens_seq)
        def opener(req, timeout=60):
            calls.append((req.get_method(), req.full_url, req.data))
            u = req.full_url
            if req.get_method() == "POST" and u.endswith("/v1/agents"):
                return FakeResp(201, {"agent": {"id": "bc-1", "url": "https://cursor.com/agents/bc-1"}, "run": {"id": "run-1"}})
            if "/usage" in u:
                return FakeResp(200, {"totalUsage": {"totalTokens": toks.pop(0) if toks else 0}})
            if u.endswith("/cancel"):
                return FakeResp(200, {"id": "run-1"})
            s = seq.pop(0) if seq else "RUNNING"
            return FakeResp(200, {"status": s, "result": "did it", "git": {"branches": [{"repoUrl": "github.com/a/b", "branch": "cursor/x"}]}})
        a = B.CursorCloud(opener=opener); a.key = lambda: "k"
        return a, calls
    def pol(self, **kw):
        p = json.loads(json.dumps(POLICY)); p["cursor_cloud"]["poll_seconds"] = 0; p["cursor_cloud"].update(kw); return p
    def test_finished(self):
        a, calls = self.mk(["RUNNING", "FINISHED"], [100, 200])
        d = tempfile.mkdtemp(); job = {"id": "j", "repo": "https://github.com/a/b", "workdir": d, "logdir": d}
        r = a.run(job, "task + Stop condition", "", self.pol(), 600, d)
        self.assertTrue(r["ok"]); self.assertIn("cursor/x", r["text"]); self.assertEqual(r["tokens"], 200)
        body = json.loads(calls[0][2]); self.assertEqual(body["model"]["id"], "composer-2"); self.assertIn("Stop condition", body["prompt"]["text"])
        self.assertFalse(body["autoCreatePR"])
    def test_token_cap_cancels(self):
        a, calls = self.mk(["RUNNING"] * 5, [10, 999_999_999])
        d = tempfile.mkdtemp(); job = {"id": "j", "repo": "https://github.com/a/b", "workdir": d, "logdir": d}
        r = a.run(job, "t", "", self.pol(max_total_tokens=1000), 600, d)
        self.assertFalse(r["ok"]); self.assertIn("token cap", r["detail"])
        self.assertTrue(any(c[1].endswith("/cancel") for c in calls))
    def test_key_from_env_or_file(self):
        d = tempfile.mkdtemp(); f = os.path.join(d, "s.env"); old = B.SECRETS_FILE
        try:
            os.environ.pop("CURSOR_API_KEY", None)
            open(f, "w").write("CURSOR_API_KEY=fromfile\n")
            B.load_secrets.__defaults__ = (f,)
            self.assertEqual(B.CursorCloud().key(), "fromfile")
            os.environ["CURSOR_API_KEY"] = "fromenv"
            self.assertEqual(B.CursorCloud().key(), "fromenv")
            self.assertNotIn("CURSOR_API_KEY", B.clean_env())  # never leaked to child CLIs
        finally:
            os.environ.pop("CURSOR_API_KEY", None); B.load_secrets.__defaults__ = (old,); shutil.rmtree(d)

    def test_needs_repo_only(self):  # launched via Coordinator, no key needed on the box
        a = B.CursorCloud(); a.key = lambda: None
        self.assertTrue(a.available({"repo": "https://github.com/a/b"})[0]); self.assertFalse(a.available({})[0])

    def test_handoff_to_coordinator(self):
        root = mkroot(); saved = dict(B.ADAPTERS)
        try:
            f = Fake("codex", [])
            B.ADAPTERS["codex"] = f
            w = C.Worker(root, policy=POLICY, adapters=B.ADAPTERS)
            jid = w.store.submit("coding", "Fix the failing unit test in the parser module", repo="https://github.com/a/b", backend="cursor_cloud")
            self.assertEqual(w.execute(w.store.read(jid)), "awaiting_dispatch"); self.assertEqual(f.calls, 0)
            m = w.store.read(jid); self.assertEqual(m["dispatch"]["kind"], "cursor_cloud")
            spec = json.load(open(m["dispatch"]["spec"]))
            self.assertEqual(spec["model"], "composer-2"); self.assertEqual(spec["limits"]["max_total_tokens"], 25000000)
            self.assertLessEqual(spec["limits"]["max_minutes"], 45); self.assertIn("Fix the failing unit test", spec["prompt"])
            self.assertIn("never Max", spec["rules"])
            self.assertEqual(os.stat(m["dispatch"]["spec"]).st_mode & 0o777, 0o600)
        finally:
            B.ADAPTERS.clear(); B.ADAPTERS.update(saved); shutil.rmtree(root)


if __name__ == "__main__":
    unittest.main()


class TestCLI(unittest.TestCase):
    def test_submit_status_result(self):
        import contextlib, importlib
        root = mkroot(); os.environ["SB_ROOT"] = root; os.environ["SB_NO_ENSURE"] = "1"
        try:
            importlib.reload(C); from sb import cli; importlib.reload(cli)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli.main(["submit", "--kind", "file", "--cmd", "echo hi", "--prompt", "x"]), 0)
            jid = buf.getvalue().strip()
            self.assertTrue(os.path.isdir(os.path.join(root, "jobs", jid)))
            self.assertEqual(json.load(open(os.path.join(root, "jobs", jid, "meta.json")))["cmd"], "echo hi")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["result", jid]), 3)  # not finished yet
        finally:
            os.environ.pop("SB_ROOT"); importlib.reload(C); shutil.rmtree(root)


from sb import capabilities as CAP, agents as AG
TASK = "Research the current state of agent memory tools and summarise the options"
REQ = ("name", "type", "runs_on", "cost_class", "strengths", "when_to_use")


class TestRegistry(unittest.TestCase):
    def setUp(self): self.reg = CAP.load_registry(ROOT_DIR)
    def test_fields(self):
        names = set()
        for e in self.reg:
            for k in REQ: self.assertIn(k, e, e.get("name"))
            self.assertIn(e["type"], ("cli", "skill", "mcp", "plugin", "agent", "harness", "tool"))
            if e["type"] in ("agent", "harness"):
                self.assertIn(e["status"], ("live", "planned")); self.assertIn("kind", e["bridge"])
                if e["status"] == "planned": self.assertTrue(e["bridge"].get("needs"))
            self.assertIn(e["cost_class"], ("subscription", "free", "metered"))
            self.assertNotIn(e["name"], names); names.add(e["name"])
        for n in ("peer", "probe-verify", "relay", "claude:xlsx", "codex", "cursor_cloud", "ce", "local-assistant", "opencode"): self.assertIn(n, names)
    def test_registry_up_to_date(self):
        import subprocess
        out = subprocess.run([sys.executable, os.path.join(ROOT_DIR, "tools", "build_registry.py"), "--stdout"],
                             capture_output=True, text=True)
        if out.returncode == 0 and out.stdout.strip().startswith("{"):
            self.assertEqual(json.loads(out.stdout)["entries"], json.load(open(os.path.join(ROOT_DIR, "registry.json")))["entries"])


class TestCapabilityRouting(unittest.TestCase):
    def setUp(self):
        self.root = mkroot(); self.store = C.Store(self.root); self.saved = dict(B.ADAPTERS)
        for n in ("codex", "claude", "grok", "cursor_cli", "agy"): B.ADAPTERS[n] = Fake(n, [])
    def tearDown(self):
        B.ADAPTERS.clear(); B.ADAPTERS.update(self.saved); shutil.rmtree(self.root)
    def plan(self, kind, prompt, pol=POLICY, **meta):
        m = {"kind": kind}; m.update(meta)
        return CAP.plan(m, prompt, pol, self.store.ledger, C.route, self.root)
    def first(self, pl): return next(b for b, w in pl["order"] if not w)
    def test_xlsx_moves_claude_forward(self):
        pl = self.plan("research", "Build an Excel spreadsheet workbook from this data")
        self.assertEqual(self.first(pl), "claude")
        self.assertIn("claude:xlsx", [c["name"] for c in pl["caps"]["claude"]])
    def test_plain_keeps_policy_order(self):
        pl = self.plan("research", "what is 2+2")
        self.assertEqual(self.first(pl), "codex"); self.assertIsNone(pl["agent"])
    def test_script_stays_first(self):
        pl = self.plan("file", "convert csv to an Excel spreadsheet workbook", cmd="true")
        self.assertEqual(self.first(pl), "script")
    def test_metered_never_injected(self):
        reg = {e["name"]: e for e in CAP.load_registry(self.root)}
        pl = self.plan("research", "search X twitter posts tweets reddit last 30 days deep research everything")
        for caps in pl["caps"].values():
            for c in caps: self.assertNotEqual(reg[c["name"]]["cost_class"], "metered")
    def test_probe_rules(self):
        # A retiring agent (auto=false, no keywords) is never auto-routed or suggested, even with sending on; still forceable.
        txt = "deep research: comprehensive multi-source literature review with citations"
        pol = json.loads(json.dumps(POLICY)); pol["agents"]["send_enabled"] = True
        for p in (POLICY, pol):
            pl = self.plan("research", txt, p)
            self.assertIsNone(pl["agent"]); self.assertFalse(any(s.startswith("peer") for s in pl["suggestions"]))
        self.assertEqual(self.plan("research", txt, pol, agent="peer")["agent"]["name"], "peer")
    def test_probe_verify_lane(self):
        pl = self.plan("research", "probe-verify: falsify the claim that X shipped feature Y on 1 Oct 2026")
        self.assertIsNone(pl["agent"])
        for b in ("claude", "codex", "grok"):
            self.assertIn("probe-verify", [c["name"] for c in pl["caps"][b]])
        self.assertNotIn("probe-verify", [c["name"] for c in pl["caps"].get("agy", [])])
        self.assertNotIn("probe-verify", [c["name"] for c in self.plan("research", "what is 2+2")["caps"]["claude"]])
    def test_planned_agent_refused(self):
        with self.assertRaises(ValueError): self.plan("coding", "x", agent="local-assistant")
    def test_forced_and_studio(self):
        self.assertEqual(self.plan("coding", "x", agent="relay:research")["agent"]["name"], "relay:research")
        self.assertEqual(self.plan("coding", "x", studio=True)["agent"]["name"], "relay")
    def test_caps_block(self):
        pl = self.plan("research", "make a pptx slide deck presentation")
        blk = CAP.caps_block(pl["caps"]["claude"]); self.assertIn("pptx", blk)
        self.assertEqual(CAP.caps_block([]), "")


class TestAgents(unittest.TestCase):
    def setUp(self): self.root = mkroot(); self.store = C.Store(self.root); stub_consumer_validation(self)
    def tearDown(self): shutil.rmtree(self.root)
    def test_envelopes_validate(self):
        A = _AG.load_agents(self.root)
        for agent, rcpt, typ in (("peer", "peer", "task"), ("relay", "relay", "question"), ("relay:research", "relay", "question")):
            env = AG.build_envelope(A[agent], "J1", "hello", 10)
            self.assertEqual((env["schema"], env["sender"], env["recipient"], env["type"]),
                             ("agent-message/1", "coordinator", rcpt, typ))
            body = json.loads(env["body"]); self.assertEqual(body["job_id"], "J1"); self.assertIn("stop_condition", body)
            p = os.path.join(self.root, "e.json"); AG.write_envelope(env, p)
            ok, detail = AG.validate(A[agent], p)
            if os.path.exists(AG.PEER_CONSUMER if agent == "peer" else AG.RELAY_CONSUMER):
                self.assertTrue(ok, detail)
        fyi = AG.build_envelope(A["peer"], None, "", 0, etype="fyi", text="hello")
        self.assertEqual((fyi["type"], fyi["body"]), ("fyi", "hello"))
        ok, detail = AG.validate(A["local-assistant"], p); self.assertFalse(ok); self.assertIn("planned", detail)
    def mkjob(self, agent):
        jid = self.store.submit("research", TASK, agent=agent); m = self.store.read(jid)
        m["agent_now"] = agent; m["logdir"] = os.path.join(self.store.jdir(jid), "logs"); return m
    def test_dispatch_dry_run(self):
        A = _AG.load_agents(self.root)
        r = AG.dispatch(self.mkjob("peer"), A["peer"], TASK, POLICY, 10)
        self.assertEqual(r["status"], "awaiting_dispatch"); self.assertIn("NOT sent", r["text"])
        self.assertEqual(os.stat(r["info"]["envelope"]).st_mode & 0o777, 0o600)
        self.assertNotIn("BWS", open(r["info"]["envelope"]).read())
    def test_dispatch_with_fake_sender(self):
        A = _AG.load_agents(self.root); seen = []
        ok = lambda argv: (seen.append(argv) or (0, {"http_status": 202}, ""))
        r = AG.dispatch(self.mkjob("peer"), A["peer"], TASK, POLICY, 10, send_ok=True, sender=ok)
        self.assertEqual(r["status"], "dispatched"); self.assertIn("--peer", seen[0])
        busy = lambda argv: (1, {"http_status": 503}, "ServiceUnavailable")
        r = AG.dispatch(self.mkjob("peer"), A["peer"], TASK, POLICY, 10, send_ok=True, sender=busy)
        self.assertEqual(r["status"], "failed"); self.assertTrue(r["capacity"])
    def test_send_needs_token_env(self):
        self.assertNotIn("BWS_ACCESS_TOKEN", os.environ)
        rc, out, err = _REAL_SEND(["/bin/false"])   # refuses before running anything
        self.assertEqual(rc, 2); self.assertIn("BWS_ACCESS_TOKEN", err)
    def test_full_prompt_file_in_envelope(self):
        A = _AG.load_agents(self.root)
        text = "Line one of a long task.\n" + "".join(f"Step {i}: check source {i} and cite it.\n" for i in range(400)) + "END-MARKER ünïcode"
        pf = os.path.join(self.root, "p.md"); open(pf, "w").write(text)
        st = C.Store(self.root); jid = st.submit("research", open(pf).read(), agent="peer")
        m = st.read(jid); m["agent_now"] = "peer"; m["logdir"] = os.path.join(st.jdir(jid), "logs")
        prompt = open(os.path.join(st.jdir(jid), "prompt.md")).read()
        r = AG.dispatch(m, A["peer"], prompt, POLICY, 10)
        self.assertEqual(r["status"], "awaiting_dispatch")
        body = json.loads(json.load(open(r["info"]["envelope"]))["body"])
        self.assertEqual(body["task"], text)
    def test_refuse_tiny_or_huge_task(self):
        A = _AG.load_agents(self.root)
        r = AG.dispatch(self.mkjob("peer"), A["peer"], "q", POLICY, 10, send_ok=True, sender=_no_send)
        self.assertEqual(r["status"], "failed"); self.assertIn("near-empty", r["text"])
        r = AG.dispatch(self.mkjob("peer"), A["peer"], "x" * 70000, POLICY, 10, send_ok=True, sender=_no_send)
        self.assertEqual(r["status"], "failed"); self.assertRegex(r["text"], "too long|exceeds")
    def test_send_argv(self):
        A = _AG.load_agents(self.root)
        self.assertIn("--peer", AG.send_argv(A["peer"], "/tmp/e.json", POLICY))
        lx = AG.send_argv(A["relay"], "/tmp/e.json", POLICY); self.assertIn("--secret-id", lx)
        self.assertNotIn("BWS_ACCESS_TOKEN", " ".join(lx))
        p = json.loads(json.dumps(POLICY)); p["agents"]["relay"]["callback_secret_id"] = None
        self.assertIsNone(AG.send_argv(A["relay"], "/tmp/e.json", p))
        self.assertIsNone(AG.send_argv(A["local-assistant"], "/tmp/e.json", POLICY))
    def test_complete(self):
        w = C.Worker(self.root, policy=POLICY); jid = w.store.submit("research", TASK, agent="peer")
        self.assertEqual(w.execute(w.store.read(jid)), "awaiting_dispatch")
        w.recover(); self.assertEqual(w.store.read(jid)["status"], "awaiting_dispatch")  # not requeued
        w.store.complete(jid, "REPLY FROM PEER")
        self.assertEqual(w.store.read(jid)["status"], "done")
        self.assertEqual(open(os.path.join(w.store.jdir(jid), "RESULT.md")).read().strip(), "REPLY FROM PEER")
        self.assertEqual(w.store.ledger.jobs_today("agent:peer"), 1)
        jid2 = w.store.submit("research", TASK, agent="peer"); w.execute(w.store.read(jid2))
        w.store.complete(jid2, "Bedrock ThrottlingException: too many requests", status="failed")
        self.assertIsNotNone(w.store.ledger.blocked("agent:peer"))
    def test_verify_owner_transition(self):
        import hashlib; from sb import completion as CP
        st = C.Store(self.root)
        jid = st.submit("research", TASK, agent="peer"); m = st.read(jid); m["status"] = "unverified"; st.write(m)
        ev = os.path.join(self.root, "full.md"); open(ev, "w").write("full report\nSB-STATUS: complete\n")
        bad = os.path.join(self.root, "bad.md"); open(bad, "w").write("no status here\n")
        with self.assertRaises(ValueError): st.verify(jid, "complete", bad, "Alice")      # COMPLETE needs the line
        with self.assertRaises(ValueError): st.verify(jid, "complete", ev, "")          # who is required
        with self.assertRaises(ValueError): st.verify(jid, "done", ev, "Alice")          # labels only
        with self.assertRaises(ValueError): st.verify(jid, "complete", ev + ".x", "Alice")
        self.assertEqual(st.read(jid)["status"], "unverified")
        st.verify(jid, "complete", ev, "Alice")
        m = st.read(jid); ov = m["owner_verification"]
        self.assertEqual((m["status"], ov["by"], ov["from"], ov["label"]), ("done", "Alice", "unverified", "COMPLETE"))
        self.assertEqual(ov["evidence_sha256"], hashlib.sha256(open(ev, "rb").read()).hexdigest())
        self.assertEqual(CP.parse(open(os.path.join(st.jdir(jid), "RESULT.md")).read())[0], "COMPLETE")
        self.assertTrue(os.path.exists(os.path.join(self.root, "logs", "verify.jsonl")))
        with self.assertRaisesRegex(ValueError, "not unverified"): st.verify(jid, "failed", ev, "Alice")  # only from unverified
        with self.assertRaisesRegex(ValueError, "already"): st.complete(jid, "x")    # existing guard unchanged
    def test_caps_injected_into_prompt(self):
        saved = dict(B.ADAPTERS); seen = {}
        class Spy(Fake):
            def run(s, job, wrapped, *a):
                seen["w"] = wrapped; return Fake.run(s, job, wrapped, *a)
        try:
            for n in ("codex", "grok", "agy"): B.ADAPTERS[n] = Fake(n, [])
            B.ADAPTERS["claude"] = Spy("claude", [{"ok": True, "rc": 0, "text": "ok"}])
            w = C.Worker(self.root, policy=POLICY, adapters=B.ADAPTERS)
            jid = w.store.submit("research", "Create an Excel spreadsheet workbook")
            self.assertEqual(w.execute(w.store.read(jid)), "done")
            self.assertIn("xlsx", seen["w"])
        finally:
            B.ADAPTERS.clear(); B.ADAPTERS.update(saved)


class TestGroq(unittest.TestCase):
    """Groq free-tier adapter: fake opener + fake key (no network, no BSM)."""
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.calls = []
    def tearDown(self):
        shutil.rmtree(self.d)
    def opener(self, status=200, body=None):
        def op(req, timeout=None):
            self.calls.append(req)
            return FakeResp(status, body or {"choices": [{"message": {"content": "pong"}}], "usage": {"total_tokens": 7}})
        return op
    def job(self, **k):
        return dict({"id": "j", "workdir": self.d, "logdir": self.d, "kind": "research"}, **k)
    def test_policy(self):
        for backend in ("opencode", "groq"):
            for chain in POLICY["routes"].values(): self.assertNotIn(backend, chain)
        self.assertEqual(POLICY["free_models"]["groq"][0], "openai/gpt-oss-120b")
        self.assertEqual(POLICY["free_models"]["private_ok"], [])
        self.assertIn("groq", B.ADAPTERS)
    def test_chat_and_key_only_in_header(self):
        g = B.Groq(opener=self.opener(), key_fn=lambda: "gsk_TEST", state_dir=self.d)
        r = g.run(self.job(public_text=True), "ping", None, POLICY, 60, self.d)
        self.assertTrue(r["ok"]); self.assertEqual(r["text"], "pong"); self.assertEqual(r["tokens"], 7)
        req = self.calls[0]; self.assertTrue(req.full_url.endswith("/chat/completions"))
        self.assertEqual(json.loads(req.data)["model"], "openai/gpt-oss-120b")
        self.assertEqual(req.get_header("Authorization"), "Bearer gsk_TEST")
        for f in os.listdir(self.d):
            if os.path.isfile(os.path.join(self.d, f)): self.assertNotIn("gsk_TEST", open(os.path.join(self.d, f)).read())
        self.assertNotIn("GROQ_API_KEY", B.clean_env({}))
    def test_model_not_allowed(self):
        g = B.Groq(opener=self.opener(), key_fn=lambda: "k", state_dir=self.d)
        r = g.run(self.job(model="llama-paid", public_text=True), "x", None, POLICY, 60, self.d)
        self.assertFalse(r["ok"]); self.assertEqual(self.calls, [])
    def test_limiter(self):
        p = json.loads(json.dumps(POLICY)); p["groq"]["rate_limit"] = {"per_minute": 2, "per_day": 3}
        g = B.Groq(state_dir=self.d); t = 1_000_000.0
        g.acquire(p, t); g.acquire(p, t + 1)
        with self.assertRaises(B.RateLimited): g.acquire(p, t + 2)
        g.acquire(p, t + 70)
        with self.assertRaises(B.RateLimited): g.acquire(p, t + 200)
        g.acquire(p, t + 90000)
    def test_whisper(self):
        open(os.path.join(self.d, "a.wav"), "wb").write(b"RIFF")
        g = B.Groq(opener=self.opener(body={"text": "hello"}), key_fn=lambda: "k", state_dir=self.d)
        r = g.run(self.job(model="whisper-large-v3", public_text=True), "a.wav\nrest", None, POLICY, 60, self.d)
        self.assertTrue(r["ok"]); self.assertEqual(r["text"], "hello\n\nSB-STATUS: COMPLETE — audio transcribed")
        self.assertTrue(self.calls[0].full_url.endswith("/audio/transcriptions"))
    def test_whisper_refused_without_public_text_or_on_private_audio(self):
        # Groq Whisper is public audio only; nothing is sent (no key read, no request).
        open(os.path.join(self.d, "a.wav"), "wb").write(b"RIFF")
        keys = []
        g = B.Groq(opener=self.opener(body={"text": "hello"}), key_fn=lambda: keys.append(1) or "k", state_dir=self.d)
        r = g.run(self.job(model="whisper-large-v3"), "a.wav", None, POLICY, 60, self.d)
        self.assertFalse(r["ok"]); self.assertIn("public-text", r["detail"])
        r = g.run(self.job(model="whisper-large-v3", public_text=True, secrets=["X"]), "a.wav", None, POLICY, 60, self.d)
        self.assertFalse(r["ok"]); self.assertIn("secrets", r["detail"])
        priv = tempfile.mkdtemp(prefix="sbtest-"); os.makedirs(os.path.join(priv, "notion-export"))
        ap = os.path.join(priv, "notion-export", "memo.wav"); open(ap, "wb").write(b"RIFF")
        try:
            r = g.run(self.job(model="whisper-large-v3", public_text=True), ap, None, POLICY, 60, self.d)
        finally:
            shutil.rmtree(priv)
        self.assertFalse(r["ok"]); self.assertIn("private path", r["detail"])
        self.assertEqual(self.calls, [])
