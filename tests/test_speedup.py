"""Speed-up fixes 1, 3, 4 (approved 4 Dec 2026; analysis
internal analysis): first free backend, fail faster, queue priority."""
import copy, contextlib, datetime as dt, importlib, io, json, os, shutil, sys, tempfile, threading, time, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from unittest import mock
from sb import backends as B, core as C, pools, hindsight as H
from test_switchboard import Fake, POLICY, mkroot


def pol(**slot_wait):
    p = copy.deepcopy(POLICY)
    p["slot_wait"] = dict({"first_choice_max_s": 60, "after_failure_max_s": 0}, **slot_wait)
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.root = mkroot(); self.saved = dict(B.ADAPTERS)
        # Keep policy route order (codex, claude, grok, agy) so the tests can name the #1 backend.
        p = mock.patch.object(pools, "reorder", lambda order, *a, **k: (list(order), [])); p.start(); self.addCleanup(p.stop)

    def tearDown(self):
        B.ADAPTERS.clear(); B.ADAPTERS.update(self.saved); shutil.rmtree(self.root)

    def worker(self, policy, fakes):
        for f in fakes:
            B.ADAPTERS[f.name] = f
        w = C.Worker(self.root, policy=policy, adapters=B.ADAPTERS); w.SLOT_POLL_S = 0.05
        return w

    @staticmethod
    def ok(name):
        return Fake(name, [{"ok": True, "rc": 0, "text": f"from {name}"}])


class TestFirstFreeBackend(Base):
    def test_busy_first_choice_falls_through_after_wait(self):
        w = self.worker(pol(first_choice_max_s=0.3), [self.ok("codex"), self.ok("claude"), self.ok("grok"), self.ok("agy")])
        w.busy["codex"] = 2  # codex (#1 for research) has both slots busy and stays busy (fix 2: limit 2)
        jid = w.store.submit("research", "x")
        t0 = time.time(); self.assertEqual(w.execute(w.store.read(jid)), "done")
        m = w.store.read(jid)
        self.assertEqual(m["backend_used"], "claude")
        self.assertEqual(m["slot_picks"][0]["first_choice"], "codex"); self.assertEqual(m["slot_picks"][0]["rank"], 1)
        self.assertGreaterEqual(m["slot_picks"][0]["waited_s"], 0.3); self.assertLess(time.time() - t0, 5)
        self.assertEqual(w.busy["codex"], 2); self.assertEqual(w.busy["claude"], 0)

    def test_first_choice_freed_within_wait_keeps_it(self):
        w = self.worker(pol(first_choice_max_s=5), [self.ok("codex"), self.ok("claude"), self.ok("grok"), self.ok("agy")])
        w.busy["codex"] = 2
        threading.Timer(0.3, lambda: w.busy.__setitem__("codex", 0)).start()
        jid = w.store.submit("research", "x")
        self.assertEqual(w.execute(w.store.read(jid)), "done")
        m = w.store.read(jid)
        self.assertEqual(m["backend_used"], "codex"); self.assertEqual(m["slot_picks"][0]["rank"], 0)

    def test_pinned_job_never_moves(self):
        claude = self.ok("claude")
        w = self.worker(pol(first_choice_max_s=0), [self.ok("codex"), claude, self.ok("grok"), self.ok("agy")])
        w.busy["codex"] = 2
        threading.Timer(0.5, lambda: w.busy.__setitem__("codex", 0)).start()
        jid = w.store.submit("research", "x", backend="codex")
        t0 = time.time(); self.assertEqual(w.execute(w.store.read(jid)), "done")
        self.assertGreaterEqual(time.time() - t0, 0.45)  # waited for codex although claude was free
        self.assertEqual(w.store.read(jid)["backend_used"], "codex"); self.assertEqual(claude.calls, 0)

    def test_first_free_can_be_disabled(self):
        p = pol(first_choice_max_s=0, enabled=False)
        claude = self.ok("claude")
        w = self.worker(p, [self.ok("codex"), claude])
        w.busy["codex"] = 2
        jid = w.store.submit("research", "x")
        timer = threading.Timer(0.15, lambda: w.busy.update(codex=0))
        timer.start()
        self.addCleanup(timer.join)
        self.assertEqual(w.execute(w.store.read(jid)), "done")
        self.assertEqual(claude.calls, 0)

    def test_pinned_only_backend_cannot_be_selected_from_auto_route(self):
        p = pol()
        p["routes"]["research"] = ["groq", "claude"]
        w = self.worker(p, [self.ok("groq"), self.ok("claude")])
        self.assertEqual(C.route({"kind": "research"}, p, w.store.ledger), [("claude", None)])
        self.assertEqual(C.route({"kind": "research", "backend": "groq"}, p, w.store.ledger), [("groq", None)])

    def test_cancel_while_waiting(self):
        w = self.worker(pol(first_choice_max_s=60), [self.ok("codex"), self.ok("claude"), self.ok("grok"), self.ok("agy")])
        w.busy["codex"] = 2
        jid = w.store.submit("research", "x")
        threading.Timer(0.2, lambda: w.store.cancel(jid)).start()
        self.assertEqual(w.execute(w.store.read(jid)), "cancelled")
        self.assertEqual(w.busy["codex"], 2)


class TestFailFaster(Base):
    def test_turn_limit_falls_back_at_once_to_a_free_backend(self):
        codex = Fake("codex", [{"detail": "error_max_turns"}]); grok = self.ok("grok")
        w = self.worker(pol(first_choice_max_s=30), [codex, self.ok("claude"), grok, self.ok("agy")])
        w.busy["claude"] = 2  # next in plan is fully busy (fix 2: 2 slots): fallback must not sit out the 30 s wait
        jid = w.store.submit("research", "x")
        t0 = time.time(); self.assertEqual(w.execute(w.store.read(jid)), "done")
        self.assertLess(time.time() - t0, 5)
        m = w.store.read(jid)
        self.assertEqual(m["backend_used"], "grok"); self.assertEqual(m["slot_picks"][1]["wait_limit_s"], 0)

    def test_live_policy_keeps_pinned_claude_on_turn_limit(self):
        claude = Fake("claude", [{"detail": "error_max_turns"}])
        p = pol()
        p["reliability"]["pinned_fallback"] = C.load_policy(
            os.path.dirname(os.path.dirname(__file__))
        )["reliability"]["pinned_fallback"]
        codex = self.ok("codex")
        w = self.worker(p, [claude, codex])
        jid = w.store.submit("research", "x", backend="claude")
        self.assertEqual(w.execute(w.store.read(jid)), "failed")
        self.assertEqual(codex.calls, 0)
        self.assertEqual([a["backend"] for a in w.store.read(jid)["attempts"]], ["claude"])

    def test_pinned_retry_prefers_free_backend(self):
        p = pol(); p["reliability"] = dict(p["reliability"], pinned_fallback=True)
        claude = Fake("claude", [{"detail": "error_max_turns"}]); cur = self.ok("cursor_cli")
        w = self.worker(p, [claude, self.ok("codex"), cur, self.ok("grok"), self.ok("agy")])
        w.busy["codex"] = 2  # PINNED_RETRY_ORDER claude -> (codex, cursor_cli); codex fully busy -> cursor_cli
        jid = w.store.submit("research", "x", backend="claude")
        self.assertEqual(w.execute(w.store.read(jid)), "done")
        self.assertEqual(w.store.read(jid)["backend_used"], "cursor_cli")

    def test_stall_cover_backends(self):
        sw = {"minutes": 6, "skip_backends": ["claude", "agy"], "cover_backends": ["claude"]}
        self.assertEqual(B.stall_minutes("claude", {"stall_watchdog": sw}), 6)
        self.assertIsNone(B.stall_minutes("agy", {"stall_watchdog": sw}))
        self.assertEqual(B.stall_minutes("codex", {"stall_watchdog": sw}), 6)
        self.assertIsNone(B.stall_minutes("claude", {"stall_watchdog": dict(sw, cover_backends=[])}))

    def test_claude_streams_only_when_watched(self):
        job = {"kind": "research", "workdir": "/tmp", "id": "t"}
        base = dict(POLICY, stall_watchdog={"minutes": 6, "skip_backends": ["claude"], "cover_backends": ["claude"]})
        a = B.Claude().argv(job, "/tmp/p", base)
        self.assertIn("stream-json", a); self.assertIn("--verbose", a)
        a = B.Claude().argv(job, "/tmp/p", dict(base, stall_watchdog={"minutes": 6, "skip_backends": ["claude"]}))
        self.assertEqual(a[a.index("--output-format") + 1], "json"); self.assertNotIn("--verbose", a)

    def test_claude_parses_stream_json(self):
        out = "\n".join(json.dumps(e) for e in (
            {"type": "system", "subtype": "init"}, {"type": "assistant", "message": {"content": []}},
            {"type": "result", "subtype": "success", "result": "DONE", "usage": {"input_tokens": 3, "output_tokens": 4}}))
        self.assertEqual(B.Claude().parse({}, out, "", None), ("DONE", 7, None))
        turns = json.dumps({"type": "result", "subtype": "error_max_turns", "usage": {}})
        self.assertEqual(B.Claude().parse({}, out.rsplit("\n", 1)[0] + "\n" + turns, "", None)[2], "error_max_turns")

    def test_live_policy_values(self):
        p = C.load_policy(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.assertEqual(p["stall_watchdog"]["minutes"], 6); self.assertIn("claude", p["stall_watchdog"]["cover_backends"])
        self.assertEqual(p["slot_wait"]["first_choice_max_s"], 60)
        self.assertEqual(p["slot_wait"]["after_failure_max_s"], 0)
        # Fix 2 (approved 4 Dec 2026 17:13): codex/claude/grok run 2; every other backend stays at 1.
        for b in ("codex", "claude", "grok"):
            self.assertEqual(p["backend_concurrency"][b], 2)
        for b in ("opencode", "cursor_cloud", "cursor_cli", "agy", "groq", "studio_claude", "studio_codex"):
            self.assertEqual(p["backend_concurrency"][b], 1)
        self.assertTrue(p["queue_priority"]["enabled"])
        self.assertTrue(p["hindsight_retain"]["pilot_enabled"])
        self.assertTrue(p["job_footer"]["long_process_guard"]); self.assertTrue(p["job_footer"]["batching"])
        self.assertTrue(p["reliability"]["max_turns_fallback"])


class TestConcurrency(Base):
    def test_tick_starts_two_pinned_jobs_on_one_backend(self):
        for backend in ("codex", "claude", "grok", "opencode"):
            with self.subTest(backend=backend):
                w = self.worker(pol(), [])
                jobs = [w.store.submit("research", "routine", backend=backend) for _ in range(3)]
                start = []

                def start_job(meta):
                    start.append(meta["id"])
                    w.busy[backend] = w.busy.get(backend, 0) + 1

                w._run_thread = start_job
                w._dl_last = time.time()
                with mock.patch.object(C.threading.Thread, "start", lambda t: t.run()):
                    w.tick()
                limit = 1 if backend == "opencode" else 2
                self.assertEqual(start, jobs[:limit])
                for jid in jobs[limit:]:
                    self.assertEqual(w.store.read(jid)["status"], "queued")
                for jid in jobs:
                    shutil.rmtree(w.store.jdir(jid))

    def test_backend_limit_is_a_policy_value(self):
        p = pol(); w = self.worker(p, [])
        for b in ("codex", "claude", "grok"):
            w.busy[b] = 1; self.assertTrue(w._slot(b))
            w.busy[b] = 2; self.assertFalse(w._slot(b)); w.busy[b] = 0
        w.busy["opencode"] = 1; self.assertFalse(w._slot("opencode"))
        w.busy["opencode"] = 0; self.assertTrue(w._slot("opencode"))
        p["backend_concurrency"]["codex"] = 1; w2 = self.worker(p, [])
        w2.busy["codex"] = 1; self.assertFalse(w2._slot("codex"))


class TestFooterGuard(Base):
    def test_guard_and_batching_lines(self):
        p = pol(); p["job_footer"] = {"long_process_guard": True, "batching": True}
        w = B.wrap_prompt("task", 30, 40, policy=p)
        self.assertIn("Never run servers in the foreground", w)
        self.assertIn("sleep", w); self.assertIn("longer than 60 s", w)
        self.assertIn("Batch independent reads/searches into one tool call", w)
        off = dict(p, job_footer={"long_process_guard": False, "batching": False})
        w2 = B.wrap_prompt("task", 30, 40, policy=off)
        self.assertNotIn("Never run servers", w2); self.assertNotIn("Batch independent", w2)

    def test_only_documented_legacy_cli_timeout_is_applied_per_attempt(self):
        p = pol()
        p["job_footer"] = {"long_process_guard": True, "claude_bash_timeout_ms": 120000}
        self.assertEqual(B.Claude().tool_env(p), {
            "BASH_DEFAULT_TIMEOUT_MS": "120000", "BASH_MAX_TIMEOUT_MS": "120000",
        })
        for adapter in (B.Codex(), B.Grok(), B.OpenCode()):
            self.assertEqual(adapter.tool_env(p), {})
        p["job_footer"]["long_process_guard"] = False
        self.assertEqual(B.Claude().tool_env(p), {})


class TestHindsightPilot(unittest.TestCase):
    def policy(self, **cfg):
        p = copy.deepcopy(POLICY)
        p["hindsight_retain"] = dict({"pilot_enabled": True, "bank": "fleet",
                                      "unmetered_api": "http://127.0.0.1:18888", "timeout_s": 1,
                                      "max_summary_chars": 100}, **cfg)
        return p

    def job(self, root, status="done", backend="codex", priority="normal", submitter="botb"):
        jid, d = "20261204-000000-abc123", os.path.join(root, "jobs", "20261204-000000-abc123")
        os.makedirs(os.path.join(d, "logs"), exist_ok=True)
        with open(os.path.join(d, "RESULT.md"), "w") as f:
            f.write("did the thing\nSB-STATUS: complete\n")
        return {"id": jid, "status": status, "backend_used": backend, "kind": "research",
                "priority": priority, "submitter": submitter}

    def test_should_retain_scope(self):
        p = self.policy()
        self.assertTrue(H.should_retain({"status": "done", "backend_used": "codex", "submitter": "botb"}, p))
        self.assertFalse(H.should_retain({"status": "done", "backend_used": "claude", "submitter": "botb"}, p))
        self.assertFalse(H.should_retain({"status": "running", "backend_used": "codex", "submitter": "botb"}, p))
        self.assertFalse(H.should_retain({"status": "done", "backend_used": "codex", "priority": "high"}, p))
        self.assertFalse(H.should_retain({"status": "done", "backend_used": "codex", "submitter": "ops/Operator"}, p))
        self.assertFalse(H.should_retain({"status": "done", "backend_used": "codex", "submitter": "botb"},
                                         self.policy(pilot_enabled=False)))

    def test_retain_posts_summary_and_logs(self):
        with tempfile.TemporaryDirectory() as root:
            meta = self.job(root); seen = {}
            def sender(url, body, timeout): seen.update(url=url, body=body, timeout=timeout)
            self.assertTrue(H.retain_result(meta, self.policy(), root, sender=sender))
            self.assertTrue(seen["url"].endswith("/v1/default/banks/fleet/memories"))
            self.assertIs(seen["body"]["async"], True)
            item = seen["body"]["items"][0]
            self.assertEqual(item["document_id"], f"sb-job-{meta['id']}")
            self.assertIn("SB-STATUS: complete", item["content"]); self.assertIn("did the thing", item["content"])
            self.assertIn("switchboard-post-job", item["tags"])
            log = open(os.path.join(root, "jobs", meta["id"], "logs", "hindsight_retain.jsonl")).read()
            self.assertIn('"ok": true', log)

    def test_retain_failure_is_logged_and_never_raises(self):
        with tempfile.TemporaryDirectory() as root:
            meta = self.job(root)
            def down(url, body, timeout): raise OSError("connection refused")
            self.assertFalse(H.retain_result(meta, self.policy(), root, sender=down))
            log = open(os.path.join(root, "jobs", meta["id"], "logs", "hindsight_retain.jsonl")).read()
            self.assertIn('"ok": false', log); self.assertIn("connection refused", log)

    def test_midjob_guidance_only_for_routine_codex(self):
        p = self.policy()
        self.assertIn("do NOT call Hindsight retain", B.hindsight_guidance(p, "codex", {"submitter": "botb"}))
        self.assertEqual(B.hindsight_guidance(p, "claude", {"submitter": "botb"}), "")
        self.assertEqual(B.hindsight_guidance(p, "codex", {"submitter": "operator"}), "")

    def test_unconfigured_endpoint_logs_and_does_not_send(self):
        with tempfile.TemporaryDirectory() as root:
            p = self.policy(unmetered_api=None)
            meta = self.job(root)
            sender = mock.Mock()
            self.assertFalse(H.retain_result(meta, p, root, sender=sender))
            sender.assert_not_called()
            self.assertEqual(B.hindsight_guidance(p, "codex", meta), "")
            path = os.path.join(root, "jobs", meta["id"], "logs", "hindsight_retain.jsonl")
            with open(path) as f:
                self.assertIn("no unmetered Hindsight endpoint", json.load(f)["error"])

    def test_worker_runs_retain_after_result_is_written(self):
        with tempfile.TemporaryDirectory() as root:
            p = self.policy()
            st = C.Store(root)
            jid = st.submit("research", "routine", submitter="BOTB")
            worker = C.Worker(root, policy=p, adapters={})
            sender = mock.Mock(side_effect=ConnectionError("Hindsight down"))

            def finish(meta):
                meta["backend_used"] = "codex"
                return st._finish(meta, "done", "local test result")

            with mock.patch.object(worker, "execute", side_effect=finish), mock.patch.object(H, "_post", sender):
                worker._run_thread(st.read(jid))
            sender.assert_called_once()
            self.assertIn("local test result", sender.call_args.args[1]["items"][0]["content"])
            self.assertEqual(st.read(jid)["status"], "done")


class TestPriority(Base):
    def test_morning_stagger_and_priority_at_worker_entry(self):
        p = C.load_policy(os.path.dirname(os.path.dirname(__file__)))
        p["morning_stagger"] = dict(p.get("morning_stagger") or {}, enabled=True)  # off in the example policy
        w = self.worker(p, [])
        created = dt.datetime(2026, 12, 4, 7, 0, tzinfo=C.LOCAL_TZ).timestamp()
        start = []
        w._run_thread = lambda m: start.append(m["id"])
        w._dl_last = time.time()
        with mock.patch.object(C.time, "time", return_value=created):
            routine_a = w.store.submit("research", "a", submitter="botb")
            routine_b = w.store.submit("research", "b", submitter="botb")
            interactive = w.store.submit("research", "for the operator", submitter="Coordinator-interactive")
            with mock.patch.object(C.threading.Thread, "start", lambda t: t.run()):
                w.tick()
        first, second = [w.store.read(jid) for jid in (routine_a, routine_b)]
        self.assertEqual(start, [interactive])
        self.assertEqual(first["status"], "queued")
        self.assertLess(created, C.ready_at(first, p))
        self.assertLessEqual(C.ready_at(first, p), created + 1200)
        self.assertNotEqual(C.ready_at(dict(first, id="test-a"), p), C.ready_at(dict(second, id="test-b"), p))
        near_end = created + 7199.1
        self.assertLessEqual(C.ready_at(dict(first, created=near_end), p), created + 7200)
        self.assertEqual(C.ready_at(dict(first, created=created + 7200), p), created + 7200)
        self.assertEqual(C.ready_at(dict(first, label="pong-codex"), p), created)
        self.assertEqual(C.ready_at(first, dict(p, morning_stagger={"enabled": False})), created)

    def test_job_priority(self):
        p = pol(); p["queue_priority"] = {"enabled": True, "high_submitters": ["operator"]}
        self.assertEqual(C.job_priority({"priority": "high"}, p), 10)
        self.assertEqual(C.job_priority({"submitter": "ops/Operator"}, p), 10)
        self.assertEqual(C.job_priority({"submitter": "botb"}, p), 0)
        self.assertEqual(C.job_priority({"submitter": "operator", "priority": "low"}, p), -10)
        self.assertEqual(C.job_priority({"priority": "high"}, dict(p, queue_priority={"enabled": False})), 0)

    def test_tick_starts_high_priority_first(self):
        p = pol(); p["concurrency"] = 1
        w = self.worker(p, []); started = []
        w._run_thread = lambda m: started.append(m["id"])
        a = w.store.submit("research", "routine", submitter="botb")
        b = w.store.submit("research", "for the operator", submitter="Coordinator", extra={"priority": "high"})
        w.tick()
        self.assertEqual(started, [b]); self.assertEqual(w.store.read(a)["status"], "queued")

    def test_freed_backend_goes_to_higher_priority_waiter(self):
        w = self.worker(pol(), [])
        w.busy["codex"] = 2; w.waiting["hi"] = (10, ["codex"])
        lo = w.store.submit("research", "lo")
        got = {}
        t = threading.Thread(target=lambda: got.update(r=w._acquire(w.store.read(lo), ["codex"], 0)))
        t.start(); time.sleep(0.2); w.busy["codex"] = 0; time.sleep(0.2)
        self.assertNotIn("r", got)  # high waiter still holds the claim
        w.waiting.pop("hi"); t.join(2)
        self.assertEqual(got["r"][0], "codex")

    def test_cli_priority_flag(self):
        root = mkroot(); os.environ["SB_ROOT"] = root; os.environ["SB_NO_ENSURE"] = "1"
        try:
            importlib.reload(C); from sb import cli; importlib.reload(cli)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), mock.patch("sys.stdin", io.StringIO()):
                self.assertEqual(cli.main(["submit", "--kind", "file", "--cmd", "echo hi", "--prompt", "x",
                                           "--from", "Coordinator", "--priority", "high"]), 0)
            jid = buf.getvalue().strip()
            self.assertEqual(json.load(open(os.path.join(root, "jobs", jid, "meta.json")))["priority"], "high")
        finally:
            os.environ.pop("SB_ROOT"); importlib.reload(C); shutil.rmtree(root)


if __name__ == "__main__":
    unittest.main()
