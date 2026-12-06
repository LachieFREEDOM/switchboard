"""9 Nov 2026 RCA regressions: codex transient reconnect, script exit-0 no stdout, grok max-turns detail, connector note."""
import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb import backends as B

def lines(*evs): return "\n".join(json.dumps(e) for e in evs)

class T(unittest.TestCase):
    def test_codex_reconnect_then_completed_is_ok(self):
        out = lines({"type": "thread.started"},
                    {"type": "error", "message": "Reconnecting... 2/5 (stream disconnected before completion: idle timeout waiting for websocket)"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
                    {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 2}})
        with tempfile.TemporaryDirectory() as d:
            of = os.path.join(d, "codex.last.md"); open(of, "w").write("done")
            text, tok, err = B.Codex().parse({}, out, "", of)
        self.assertIsNone(err); self.assertEqual(text, "done")

    def test_codex_reconnect_never_completed_fails(self):
        out = lines({"type": "error", "message": "Reconnecting... 5/5 (stream disconnected)"})
        with tempfile.TemporaryDirectory() as d:
            text, tok, err = B.Codex().parse({}, out, "", os.path.join(d, "x"))
        self.assertIsNone(text); self.assertIn("Reconnecting", err)

    def test_codex_terminal_error_fails(self):
        out = lines({"type": "error", "message": "Selected model is at capacity."}, {"type": "turn.completed"})
        text, tok, err = B.Codex().parse({}, out, "", "/nonexistent")
        self.assertIsNone(text); self.assertIn("capacity", err)

    def test_script_exit0_no_stdout_ok(self):
        text, tok, err = B.Script().parse({"cmd": "true"}, "", "", "/nonexistent")
        self.assertIsNone(err); self.assertTrue(text)
        self.assertIn("SB-STATUS: COMPLETE", text)

    def test_grok_max_turns_detail(self):
        out = lines({"type": "text", "data": "x"}, {"type": "end", "stopReason": "cancelled", "usage": {"total_tokens": 1}})
        text, tok, err = B.Grok().parse({}, out, "Error: max turns reached", "/x")
        self.assertIn("max turns reached", err)

    def test_connector_footer_and_detect(self):
        w = B.wrap_prompt("task", 30, 40)
        self.assertIn("FOR PARENT: CONNECTOR WRITES", w)
        self.assertTrue(B.needs_connector("Publish to the Notion client page"))
        self.assertFalse(B.needs_connector("refactor sb/core.py"))

class AuthCache(unittest.TestCase):
    def test_negative_cache_invalidated_by_secrets_mtime(self):
        import time as _t
        with tempfile.TemporaryDirectory() as d:
            sec = os.path.join(d, "secrets.env"); open(sec, "w").write("X=1\n")
            cache = os.path.join(d, "auth.json")
            now = _t.time()
            json.dump({"fake": {"ts": now - 30, "ok": False, "detail": "cached no"}}, open(cache, "w"))
            os.utime(sec, (now - 10, now - 10))  # secrets changed AFTER the cached negative
            class Fake(B.Adapter):
                name = "fake"; binary = "true"; auth_argv = ["true"]
            old = B.SECRETS_FILE; B.SECRETS_FILE = sec
            calls = []
            orig = B._probe; B._probe = lambda argv, env=None, timeout=25: (calls.append(1) or (0, "ok"))
            try:
                ok, _ = Fake().signed_in(cache, now=now)
            finally:
                B.SECRETS_FILE = old; B._probe = orig
            self.assertTrue(calls, "cache should have been bypassed")


if __name__ == "__main__":
    unittest.main()
