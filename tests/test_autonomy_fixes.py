"""Autonomy fixes FX1, FX2, FX5, FX6 (22 Nov 2026, ops/outbox/coordinator/autonomy-gaps/AUTONOMY-GAPS.md section 3).
Each flag in policy.reliability is off by default (sbfixture); every test turns on only the flag it proves."""
import copy, contextlib, hashlib, io, json, os, sys, shutil, tempfile, time, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sb import backends as B, core as C, cli, completion as CP
from sb import agents as _AG
from test_switchboard import Fake, POLICY

_AG.send = lambda argv, timeout=120: (_ for _ in ()).throw(AssertionError("tests must not send"))
os.environ.pop("BWS_ACCESS_TOKEN", None)
STALL = {"timeout": True, "stalled": True, "rc": None, "detail": "stalled: no output 15m"}


def pol(**flags):
    p = copy.deepcopy(POLICY)
    p["reliability"] = dict(p.get("reliability") or {}, **flags)
    return p


class Base(unittest.TestCase):
    flags = {}

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sbfx-"); self.saved = dict(B.ADAPTERS)
        self.pol = pol(**self.flags)
        json.dump(self.pol, open(os.path.join(self.root, "policy.json"), "w"))

    def tearDown(self):
        B.ADAPTERS.clear(); B.ADAPTERS.update(self.saved); shutil.rmtree(self.root)

    def worker(self, fakes):
        for f in fakes: B.ADAPTERS[f.name] = f
        return C.Worker(self.root, policy=self.pol, adapters=B.ADAPTERS)

    def run_job(self, fakes, kind="research", prompt="do the thing", **kw):
        w = self.worker(fakes)
        jid = w.store.submit(kind, prompt, **kw)
        return w, jid, w.execute(w.store.read(jid))

    def result(self, w, jid):
        return open(os.path.join(w.store.jdir(jid), "RESULT.md")).read()


class TestFX1DoneWake(Base):
    flags = {"completion_contract": True, "never_silent": True, "done_wake": True, "track_pickup": True,
             "notify_cmd": ["notify", "--job", "{id}"]}

    def test_done_calls_notify_cmd_once(self):
        with mock.patch("subprocess.Popen") as po:
            w, jid, st = self.run_job([Fake("codex", [{"ok": True, "rc": 0, "text": "did it\nSB-STATUS: COMPLETE — done"}])], backend="codex")
        self.assertEqual(st, "done")
        self.assertEqual(po.call_count, 1)
        self.assertEqual(po.call_args[0][0], ["notify", "--job", jid])

    def test_not_ok_still_notifies_once(self):
        with mock.patch("subprocess.Popen") as po:
            w, jid, st = self.run_job([Fake("codex", [{"ok": True, "rc": 0, "text": "x\nSB-STATUS: BLOCKED — no access"}])], backend="codex")
        self.assertEqual(st, "blocked"); self.assertEqual(po.call_count, 1)

    def test_flag_off_done_wakes_nobody(self):
        self.pol["reliability"]["done_wake"] = False
        json.dump(self.pol, open(os.path.join(self.root, "policy.json"), "w"))
        with mock.patch("subprocess.Popen") as po:
            w, jid, st = self.run_job([Fake("codex", [{"ok": True, "rc": 0, "text": "x\nSB-STATUS: COMPLETE — ok"}])], backend="codex")
        self.assertEqual(st, "done"); self.assertEqual(po.call_count, 0)

    def cli(self, *argv):
        out = io.StringIO()
        with mock.patch.object(C, "ROOT", self.root), contextlib.redirect_stdout(out):
            rc = cli.main(list(argv))
        return rc, out.getvalue()

    def test_sb_result_sets_picked_up_at_once(self):
        with mock.patch("subprocess.Popen"):
            w, jid, st = self.run_job([Fake("codex", [{"ok": True, "rc": 0, "text": "x\nSB-STATUS: COMPLETE — ok"}])], backend="codex")
        self.assertIsNone(w.store.read(jid).get("picked_up_at"))
        rc, out = self.cli("result", jid)
        self.assertEqual(rc, 0); self.assertIn("SB-STATUS: COMPLETE", out)
        first = w.store.read(jid)["picked_up_at"]
        self.assertEqual(w.store.read(jid)["picked_up_by"], "result")
        self.cli("result", jid)
        self.assertEqual(w.store.read(jid)["picked_up_at"], first)

    def test_sb_ack(self):
        with mock.patch("subprocess.Popen"):
            w, jid, st = self.run_job([Fake("codex", [{"ok": True, "rc": 0, "text": "x\nSB-STATUS: COMPLETE — ok"}])], backend="codex")
        rc, _ = self.cli("ack", jid)
        self.assertEqual(rc, 0); self.assertEqual(w.store.read(jid)["picked_up_by"], "ack")


class WritesThenStalls(Fake):
    """Writes the staged output and a valid manifest, then goes quiet (job 2b8900)."""
    def run(self, job, wrapped, wpath, pol, timeout_s, logdir):
        work = job.get("delivery_workdir") or job["workdir"]
        p = os.path.join(work, "out", "REPORT.md"); os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write("report\n")
        sha = hashlib.sha256(b"report\n").hexdigest()
        json.dump([{"path": "out/REPORT.md", "before": None, "after": sha}], open(os.path.join(work, ".sb-deliverables.json"), "w"))
        return super().run(job, wrapped, wpath, pol, timeout_s, logdir)


class TestFX2Salvage(Base):
    flags = {"salvage_stalls": True, "pinned_fallback": True}

    def test_outputs_on_disk_salvaged_as_partial(self):
        w, jid, st = self.run_job([WritesThenStalls("codex", [dict(STALL)])], kind="file", backend="codex",
                                  extra={"write_contract": True, "needs_apply": True})
        self.assertEqual(st, "blocked")
        res = self.result(w, jid)
        self.assertIn("outputs delivered", res)
        self.assertEqual(CP.parse(res)[0], "PARTIAL")
        self.assertEqual(w.store.read(jid)["sb_status"]["label"], "PARTIAL")

    def test_pinned_quiet_no_outputs_tries_second_backend(self):
        ok = {"ok": True, "rc": 0, "text": "x"}
        w, jid, st = self.run_job([Fake("codex", [dict(STALL)]), Fake("claude", [dict(ok)]), Fake("grok", [dict(ok)]),
                                   Fake("agy", [], signed=False)], backend="codex")
        self.assertEqual(st, "done")
        att = [a["backend"] for a in w.store.read(jid)["attempts"]]
        self.assertEqual(len(att), 2); self.assertEqual(att[0], "codex"); self.assertIn(att[1], ("claude", "grok"))
        self.assertEqual(w.store.read(jid)["plan"]["pinned_fallback"], att[1])

    def test_no_fallback_flag_keeps_pinned_semantics(self):
        f2 = Fake("claude", [{"ok": True, "rc": 0, "text": "x"}])
        w, jid, st = self.run_job([Fake("codex", [dict(STALL)]), f2], backend="codex", extra={"no_fallback": True})
        self.assertEqual(st, "failed"); self.assertEqual(f2.calls, 0)

    def test_only_one_fallback(self):
        f2 = Fake("claude", [dict(STALL)]); f3 = Fake("grok", [dict(STALL)])
        w, jid, st = self.run_job([Fake("codex", [dict(STALL)]), f2, f3, Fake("agy", [], signed=False)], backend="codex")
        self.assertEqual(st, "failed"); self.assertEqual(f2.calls + f3.calls, 1)
        self.assertEqual(len(w.store.read(jid)["attempts"]), 2)


class TestPinnedFailover(Base):
    flags = {"pinned_fallback": True, "completion_contract": True, "status_every_path": True}
    success = {"ok": True, "rc": 0, "text": "recovered\nSB-STATUS: COMPLETE — done"}
    max_turns = {"detail": "error_max_turns"}

    def test_recoverable_failures_use_next_subscription(self):
        for primary, backup, failure, reason in (
            ("claude", "codex", self.max_turns, "error_max_turns"),
            ("codex", "claude", {"timeout": True, "detail": "wall timeout"}, "timeout"),
            ("claude", "codex", {"rc": -11}, "crash"),
            ("codex", "claude", OSError("adapter crashed"), "crash"),
        ):
            with self.subTest(primary=primary, reason=reason):
                first = Fake(primary, [failure])
                if isinstance(failure, Exception):
                    first.run = mock.Mock(side_effect=failure)
                second = Fake(backup, [self.success])
                cursor = Fake("cursor_cli", [self.success])
                w, jid, status = self.run_job([first, second, cursor], kind="coding", backend=primary)
                self.assertEqual(status, "done")
                meta = w.store.read(jid)
                self.assertEqual([a["backend"] for a in meta["attempts"]], [primary, backup])
                self.assertEqual(meta["backend_used"], backup)
                self.assertEqual(meta["failover"], {"from": primary, "to": backup, "reason": reason})
                result = self.result(w, jid)
                self.assertIn(f"Backend failover: {primary} → {backup} ({reason})", result)
                self.assertEqual(CP.parse(result), ("COMPLETE", "done"))
                self.assertEqual(cursor.calls, 0)

    def test_unavailable_preferred_backup_can_use_cursor(self):
        claude = Fake("claude", [self.max_turns])
        codex = Fake("codex", [], signed=False)
        cursor = Fake("cursor_cli", [self.success])
        w, jid, status = self.run_job([claude, codex, cursor], backend="claude")
        self.assertEqual(status, "done")
        self.assertEqual(w.store.read(jid)["plan"]["pinned_fallback"], "cursor_cli")
        self.assertEqual(codex.calls, 0)
        self.assertEqual(cursor.calls, 1)

    def test_sandboxed_cursor_remains_ineligible_for_external_writes(self):
        claude = Fake("claude", [self.max_turns])
        codex = Fake("codex", [], signed=False)
        cursor = Fake("cursor_cli", [self.success])
        groq = Fake("groq", [self.success])
        w, jid, status = self.run_job([claude, codex, cursor, groq], backend="claude",
                                      extra={"writable_roots": ["/workspace/ops"]})
        self.assertEqual(status, "failed")
        self.assertNotIn("failover", w.store.read(jid))
        self.assertEqual(cursor.calls + groq.calls, 0)

    def test_failed_retry_is_reported_and_does_not_try_cursor(self):
        claude = Fake("claude", [self.max_turns])
        codex = Fake("codex", [self.max_turns])
        cursor = Fake("cursor_cli", [self.success])
        w, jid, status = self.run_job([claude, codex, cursor], backend="claude")
        self.assertEqual(status, "failed")
        self.assertEqual(cursor.calls, 0)
        self.assertEqual(len(w.store.read(jid)["attempts"]), 2)
        result = self.result(w, jid)
        self.assertIn("Backend failover: claude → codex (error_max_turns)", result)
        self.assertEqual(CP.parse(result)[0], "FAILED")

    def test_requeued_job_retains_retry_budget(self):
        claude = Fake("claude", [self.max_turns])
        codex = Fake("codex", [self.success])
        cursor = Fake("cursor_cli", [self.success])
        w = self.worker([claude, codex, cursor])
        jid = w.store.submit("coding", "do the thing", backend="claude")
        meta = w.store.read(jid)
        meta["failover"] = {"from": "claude", "to": "codex", "reason": "timeout"}
        w.store.write(meta)
        self.assertEqual(w.execute(w.store.read(jid)), "failed")
        self.assertEqual(codex.calls + cursor.calls, 0)

    def test_no_retry_for_security_non_crash_or_opt_out(self):
        for kind, failure, extra in (
            ("security", self.max_turns, {}),
            ("coding", {"detail": "invalid flag"}, {}),
            ("coding", self.max_turns, {"no_fallback": True}),
        ):
            with self.subTest(kind=kind, failure=failure, extra=extra):
                backup = Fake("claude", [self.success])
                cursor = Fake("cursor_cli", [self.success])
                w, jid, status = self.run_job([Fake("codex", [failure]), backup, cursor],
                                              kind=kind, backend="codex", extra=extra)
                self.assertEqual(status, "failed")
                self.assertNotIn("failover", w.store.read(jid))
                self.assertEqual(backup.calls + cursor.calls, 0)


class TestFX5ArtifactCheck(Base):
    flags = {"completion_contract": True, "artifact_check": True}

    def test_claimed_file_missing_is_partial(self):
        missing = os.path.join(tempfile.gettempdir(), f"sbfx-missing-{os.getpid()}-{time.time_ns()}.md")
        txt = f"Wrote {missing} with the summary.\nSB-STATUS: COMPLETE — report written"
        w, jid, st = self.run_job([Fake("codex", [{"ok": True, "rc": 0, "text": txt}])], backend="codex")
        self.assertEqual(st, "blocked")
        res = self.result(w, jid)
        self.assertEqual(CP.parse(res)[0], "PARTIAL"); self.assertIn("claimed file missing", res)

    def test_present_and_new_is_done_with_receipt(self):
        out = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False); out.write("hello\n"); out.close()
        self.addCleanup(os.unlink, out.name)

        class Writes(Fake):
            def run(s, job, *a):
                os.utime(out.name, None); return Fake.run(s, job, *a)
        txt = f"I created `{out.name}`.\nSB-STATUS: COMPLETE — done"
        w, jid, st = self.run_job([Writes("codex", [{"ok": True, "rc": 0, "text": txt}])], backend="codex")
        self.assertEqual(st, "done")
        rc = w.store.read(jid)["receipts"]
        self.assertEqual(rc, [{"path": out.name, "size": 6, "sha256": hashlib.sha256(b"hello\n").hexdigest()}])

    def test_stale_file_is_partial(self):
        out = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False); out.close()
        self.addCleanup(os.unlink, out.name); os.utime(out.name, (1, 1))
        w, jid, st = self.run_job([Fake("codex", [{"ok": True, "rc": 0, "text": f"Saved {out.name}\nSB-STATUS: COMPLETE — ok"}])], backend="codex")
        self.assertEqual(st, "blocked"); self.assertIn("not modified since job start", self.result(w, jid))

    def test_claimed_paths_parser(self):
        t = "Read /workspace/a/in.md and wrote /workspace/a/out.md.\nUpdated the file `/tmp/x.json`, then saved to " + os.path.expanduser("~") + "/y.txt"
        self.assertEqual(CP.claimed_paths(t), ["/workspace/a/out.md", "/tmp/x.json", os.path.expanduser("~") + "/y.txt"])


class TestFX6StatusEveryPath(Base):
    flags = {"completion_contract": True, "status_every_path": True}

    def last_label(self, w, jid):
        return CP.parse(self.result(w, jid))[0]

    def test_cancel_before_start(self):
        w = self.worker([])
        jid = w.store.submit("research", "x")
        self.assertEqual(w.store.cancel(jid, by="Coordinator"), "cancelled")
        res = self.result(w, jid)
        self.assertEqual(CP.parse(res), ("FAILED", "cancelled by Coordinator (worker-added line)"))

    def test_groq_reply_without_line(self):
        w, jid, st = self.run_job([Fake("groq", [{"ok": True, "rc": 0, "text": "transcript text"}])], backend="groq")
        self.assertEqual(self.last_label(w, jid), "PARTIAL"); self.assertEqual(st, "blocked")

    def test_whisper_transcript_without_line(self):
        reply = {"ok": True, "rc": 0, "text": "transcript text"}
        w, jid, status = self.run_job([Fake("groq", [reply])], backend="groq", model="whisper-large-v3")
        self.assertEqual(self.last_label(w, jid), "COMPLETE")
        self.assertEqual(status, "done")

    def test_script_rc0(self):
        w, jid, st = self.run_job([Fake("script", [{"ok": True, "rc": 0, "text": "42 rows"}])], backend="script")
        self.assertEqual(self.last_label(w, jid), "COMPLETE"); self.assertEqual(st, "done")

    def test_all_backends_failed(self):
        w, jid, st = self.run_job([Fake("codex", [{"ok": False, "rc": 1, "detail": "error_max_turns"}])], backend="codex")
        self.assertEqual(st, "failed")
        result = self.result(w, jid)
        # The worker appends the per-backend detail to the reason, so check the prefix and the detail, not an exact string.
        label, reason = CP.parse(result)
        self.assertEqual(label, "FAILED")
        self.assertTrue(reason.startswith("all backends failed or were unavailable"))
        self.assertIn("error_max_turns", reason)
        self.assertIn("error_max_turns", result)
        self.assertEqual(w.store.read(jid)["sb_status"]["reason"], reason)

    def test_agent_reply_without_line_via_complete(self):
        w = self.worker([])
        jid = w.store.submit("research", "x")
        m = w.store.read(jid); m["status"] = "dispatched"; m["agent_now"] = "relay"; w.store.write(m)
        w.store.complete(jid, "Dispatched job closed: findings attached")
        self.assertNotEqual(w.store.read(jid)["status"], "done")
        self.assertEqual(self.last_label(w, jid), "PARTIAL")

    def test_backend_line_is_never_doubled(self):
        w, jid, st = self.run_job([Fake("codex", [{"ok": True, "rc": 0, "text": "x\nSB-STATUS: BLOCKED — no access"}])], backend="codex")
        self.assertEqual(self.result(w, jid).count("SB-STATUS"), 1)

    def test_flag_off_unchanged(self):
        self.pol["reliability"]["status_every_path"] = False
        json.dump(self.pol, open(os.path.join(self.root, "policy.json"), "w"))
        w = self.worker([]); jid = w.store.submit("research", "x"); w.store.cancel(jid)
        self.assertEqual(self.result(w, jid), "Cancelled before start.\n")


if __name__ == "__main__":
    unittest.main()
