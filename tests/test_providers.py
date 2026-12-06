"""Provider interface, registry and the generic OpenAI-compatible HTTP provider."""
import copy, io, json, os, shutil, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sb import backends as B, core as C, providers as P
from sb.http_provider import OpenAICompatible
from test_switchboard import POLICY, mkroot

CFG = {"type": "openai_compatible", "base_url": "https://api.example.com/v1", "model": "m1",
       "api_key_env": "MYAPI_API_KEY", "models": ["m1", "m2"], "max_tokens": 64}
BUILTINS = ("cursor_cloud", "codex", "claude", "grok", "cursor_cli", "agy", "opencode", "script", "groq")


class Resp(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(json.dumps(body).encode()); self.status = status
    def __enter__(self): return self
    def __exit__(self, *a): return False


class Registered(unittest.TestCase):
    def setUp(self):
        self.saved = dict(B.ADAPTERS); self.pinned = set(B.ADAPTERS.pinned); self.remote = set(B.ADAPTERS.remote)
    def tearDown(self):
        B.ADAPTERS.clear(); B.ADAPTERS.update(self.saved)
        B.ADAPTERS.pinned.clear(); B.ADAPTERS.pinned.update(self.pinned)
        B.ADAPTERS.remote.clear(); B.ADAPTERS.remote.update(self.remote)


class TestInterface(Registered):
    def test_adapters_is_the_registry(self):
        self.assertIs(B.ADAPTERS, P.REGISTRY); self.assertIsInstance(B.ADAPTERS, dict)

    def test_every_builtin_registered_in_order_and_conforms(self):
        self.assertEqual(tuple(B.ADAPTERS)[:len(BUILTINS)], BUILTINS); self.assertEqual(set(B.BUILTIN), set(BUILTINS))
        for n in BUILTINS:
            self.assertIn(n, B.ADAPTERS)
            self.assertEqual(B.ADAPTERS[n].name, n)
            self.assertIsInstance(B.ADAPTERS[n], P.Provider)
            self.assertIn(B.ADAPTERS[n].kind, P.KINDS)

    def test_policy_classes_are_unchanged(self):
        self.assertEqual(B.ADAPTERS.pinned & B.BUILTIN, {"groq"})
        self.assertEqual(B.ADAPTERS.remote & B.BUILTIN, {"cursor_cloud", "groq"})
        self.assertIs(C.PINNED_ONLY, B.ADAPTERS.pinned); self.assertIs(C.REMOTE_ONLY, B.ADAPTERS.remote)

    def test_register_rejects_duplicates_bad_names_and_non_providers(self):
        class Dup(B.Adapter): name = "codex"
        with self.assertRaises(ValueError): B.ADAPTERS.register(Dup())
        class NoName(B.Adapter): pass
        with self.assertRaises(ValueError): B.ADAPTERS.register(NoName())
        with self.assertRaises(TypeError): B.ADAPTERS.register(object())
        class BadKind(B.Adapter): name = "x1"; kind = "weird"
        with self.assertRaises(ValueError): B.ADAPTERS.register(BadKind())

    def test_register_tracks_flags_and_unregister_removes_them(self):
        class Mine(B.Adapter): name = "mine"; kind = "http"; pinned_only = True; remote = True
        B.ADAPTERS.register(Mine())
        self.assertIn("mine", B.ADAPTERS.pinned); self.assertIn("mine", B.ADAPTERS.remote)
        B.ADAPTERS.unregister("mine")
        self.assertNotIn("mine", B.ADAPTERS); self.assertNotIn("mine", B.ADAPTERS.pinned)

    def test_routes_reject_a_pinned_provider(self):
        class Mine(B.Adapter): name = "mine"; kind = "http"; pinned_only = True
        B.ADAPTERS.register(Mine())
        root = mkroot(); self.addCleanup(shutil.rmtree, root)
        p = copy.deepcopy(POLICY); p["routes"]["research"] = ["mine"]
        json.dump(p, open(os.path.join(root, "policy.json"), "w"))
        with self.assertRaises(ValueError): C.load_policy(root)


class TestOpenAICompatible(Registered):
    def make(self, status=200, body=None, **kw):
        self.calls = []
        def opener(req, timeout=None):
            self.calls.append((req, timeout)); return Resp(status, body if body is not None else
                {"choices": [{"message": {"content": "pong"}}], "usage": {"total_tokens": 9}})
        return OpenAICompatible.from_config("myapi", CFG, opener=opener, key_fn=lambda: "k-TEST", **kw)

    def test_config_only_registration_via_policy(self):
        p = copy.deepcopy(POLICY); p["providers"] = {"_comment": "x", "myapi": CFG}
        self.assertEqual(B.register_configured(p), ["myapi"])
        a = B.ADAPTERS["myapi"]
        self.assertIsInstance(a, P.Provider)
        self.assertEqual((a.kind, a.pinned_only, a.remote), ("http", True, True))
        self.assertIn("myapi", B.ADAPTERS.pinned); self.assertIn("myapi", B.ADAPTERS.remote)

    def test_load_policy_registers_configured_provider(self):
        root = mkroot(); self.addCleanup(shutil.rmtree, root)
        p = copy.deepcopy(POLICY); p["providers"] = {"myapi": CFG}
        json.dump(p, open(os.path.join(root, "policy.json"), "w"))
        C.load_policy(root); self.assertIn("myapi", B.ADAPTERS)

    def test_builtin_names_cannot_be_replaced(self):
        for n in ("codex", "groq"):
            with self.assertRaises(ValueError): B.register_configured({"providers": {n: CFG}})

    def test_config_validation(self):
        bad = [dict(CFG, base_url="http://api.example.com/v1"), dict(CFG, base_url="ftp://x"),
               dict(CFG, api_key_env="sk-abc123!"), dict(CFG, type="other")] + [{k: v for k, v in CFG.items() if k != r}
               for r in ("base_url", "model", "api_key_env")]
        for c in bad:
            with self.assertRaises(ValueError, msg=str(c)): OpenAICompatible.from_config("myapi", c)
        with self.assertRaises(ValueError): OpenAICompatible.from_config("Bad Name", CFG)
        OpenAICompatible.from_config("local", dict(CFG, base_url="http://127.0.0.1:8080/v1"))

    def test_run_posts_chat_completion_and_never_logs_key(self):
        a = self.make(); d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        r = a.run({"model": None}, "ping", None, POLICY, 60, d)
        self.assertTrue(r["ok"]); self.assertEqual((r["text"], r["tokens"], r["rc"]), ("pong", 9, 0))
        req, timeout = self.calls[0]
        self.assertEqual(req.full_url, "https://api.example.com/v1/chat/completions")
        self.assertEqual(req.get_header("Authorization"), "Bearer k-TEST")
        body = json.loads(req.data)
        self.assertEqual((body["model"], body["max_tokens"], body["messages"][0]["content"]), ("m1", 64, "ping"))
        self.assertEqual(timeout, 60)
        for f in os.listdir(d):
            self.assertNotIn("k-TEST", open(os.path.join(d, f)).read()); self.assertNotIn("k-TEST", json.dumps(r))

    def test_per_job_model_must_be_allowed(self):
        a = self.make(); d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        self.assertTrue(a.run({"model": "m2"}, "x", None, POLICY, 60, d)["ok"])
        r = a.run({"model": "nope"}, "x", None, POLICY, 60, d)
        self.assertFalse(r["ok"]); self.assertIn("not in providers.myapi.models", r["detail"]); self.assertEqual(len(self.calls), 1)

    def test_http_error_and_empty_reply_fail_cleanly(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        r = self.make(status=429, body={"error": "slow down"}).run({}, "x", None, POLICY, 60, d)
        self.assertFalse(r["ok"]); self.assertEqual(r["rc"], 429); self.assertIn("HTTP 429", r["detail"])
        r = self.make(body={"choices": [{"message": {"content": ""}}]}).run({}, "x", None, POLICY, 60, d)
        self.assertFalse(r["ok"]); self.assertIn("empty", r["detail"])

    def test_available_depends_on_key_env(self):
        a = OpenAICompatible.from_config("myapi", CFG)
        os.environ.pop("MYAPI_API_KEY", None)
        saved = B.SECRETS_FILE; B.SECRETS_FILE = os.devnull
        try:
            import sb.http_provider as H
            orig = H.load_secrets; H.load_secrets = lambda *x: {}
            try:
                ok, why = a.available({}); self.assertFalse(ok); self.assertIn("MYAPI_API_KEY", why)
                os.environ["MYAPI_API_KEY"] = "k-TEST"
                try: self.assertEqual(a.available({}), (True, ""))
                finally: os.environ.pop("MYAPI_API_KEY", None)
            finally:
                H.load_secrets = orig
        finally:
            B.SECRETS_FILE = saved

    def test_child_env_still_strips_key_like_variables(self):
        os.environ["MYAPI_API_KEY"] = "k-TEST"
        try: self.assertNotIn("MYAPI_API_KEY", B.clean_env())
        finally: os.environ.pop("MYAPI_API_KEY", None)

    def test_pinned_provider_is_not_auto_routed_and_is_remote(self):
        a = self.make(); B.ADAPTERS.register(a, replace=True)
        root = mkroot(); self.addCleanup(shutil.rmtree, root)
        st = C.Store(root)
        p = copy.deepcopy(POLICY)
        auto = [b for b, _ in C.route({"kind": "research"}, p, st.ledger)]
        self.assertNotIn("myapi", auto)
        pinned = C.route({"kind": "research", "backend": "myapi"}, p, st.ledger)
        self.assertEqual(pinned, [("myapi", None)])
        refused = C.route({"kind": "research", "backend": "myapi", "secrets": ["X"]}, p, st.ledger)
        self.assertEqual([w for b, w in refused if b == "myapi"], ["secrets require a local child-process backend"])


if __name__ == "__main__":
    unittest.main()
