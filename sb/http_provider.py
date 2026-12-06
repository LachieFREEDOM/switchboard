"""Generic OpenAI-compatible HTTP provider: the thin adapter example for sb/providers.py.

Any service that speaks the OpenAI chat-completions protocol can be used by configuration alone: add an entry to the
policy's "providers" object and run jobs with ``sb submit --backend <name>``. Nothing in the code is specific to one
service. The entry names the base URL, the default model and the *name* of the environment variable that holds the API
key; the key itself never appears in config, logs, job files or child-process environments.

    "providers": {
      "myapi": {
        "type": "openai_compatible",
        "base_url": "https://api.example.com/v1",
        "model": "some-model",
        "api_key_env": "MYAPI_API_KEY",
        "models": ["some-model", "other-model"],     # optional allow-list for per-job --model
        "max_tokens": 4096,                          # optional
        "timeout_s": 300                             # optional cap on one request
      }
    }

Behaviour: single shot, no tools. The wrapped prompt is one user message and the reply text is the result. Like every
HTTP provider it is explicit opt-in (``pinned_only``: never in auto-routes, never a silent fallback) and remote (no
local files, no job secrets, no write delivery). The key is read from the worker's environment, then secrets.env, held
in memory for one request, and sent only in this adapter's own Authorization header. Metered services cost money, so
daily caps in policy ``daily_job_caps.<name>`` apply like for any other backend.
"""
import json, os, re, urllib.error, urllib.request
from urllib.parse import urlparse
from .backends import Adapter, load_secrets

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NAME = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


class OpenAICompatible(Adapter):
    kind = "http"; pinned_only = True; remote = True; binary = None

    def __init__(self, name, base_url, model, api_key_env, models=None, max_tokens=None, timeout_s=600,
                 opener=None, key_fn=None):
        self.name = name; self.base_url = base_url.rstrip("/"); self.default_model = model
        self.api_key_env = api_key_env; self.models = list(models or []); self.max_tokens = max_tokens
        self.timeout_s = int(timeout_s); self._opener = opener; self._key_fn = key_fn

    @classmethod
    def from_config(cls, name, c, **kw):
        if not NAME.match(name or ""):
            raise ValueError(f"providers.{name}: name must be lower-case letters, digits or _ (2-32 chars)")
        if (c.get("type") or "openai_compatible") != "openai_compatible":
            raise ValueError(f"providers.{name}: unsupported type {c.get('type')!r}")
        for k in ("base_url", "model", "api_key_env"):
            if not c.get(k):
                raise ValueError(f"providers.{name}: '{k}' is required")
        u = urlparse(c["base_url"])
        if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")):
            raise ValueError(f"providers.{name}: base_url must be https (http only for localhost)")
        if not u.hostname:
            raise ValueError(f"providers.{name}: base_url has no host")
        if not ENV_NAME.match(c["api_key_env"]):
            raise ValueError(f"providers.{name}: api_key_env must be an environment variable name, not a key")
        return cls(name, c["base_url"], c["model"], c["api_key_env"], c.get("models"), c.get("max_tokens"),
                   c.get("timeout_s", 600), **kw)

    def key(self):
        if self._key_fn:
            return self._key_fn()
        return os.environ.get(self.api_key_env) or load_secrets().get(self.api_key_env)

    def available(self, job):
        if not self.key():
            return False, f"{self.api_key_env} is not set in the worker environment or secrets.env"
        return True, ""

    def model_for(self, job):
        return job.get("model") or self.default_model

    def _post(self, url, key, body, timeout):
        r = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
        r.add_header("Authorization", "Bearer " + key); r.add_header("Content-Type", "application/json")
        r.add_header("User-Agent", "switchboard-http-provider")
        op = self._opener or urllib.request.urlopen
        try:
            with op(r, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, {"error": e.read().decode(errors="replace")[:1000]}

    def run(self, job, wrapped, wrapped_path, policy, timeout_s, logdir):
        fail = lambda d, rc=None, t=False: {"ok": False, "timeout": t, "rc": rc, "text": None, "tokens": None,
                                            "detail": d, "raw": d}
        model = self.model_for(job)
        if self.models and model not in self.models:
            return fail(f"{self.name} model {model} is not in providers.{self.name}.models")
        key = self.key()
        if not key:
            return fail(f"{self.api_key_env} is not set")
        body = {"model": model, "messages": [{"role": "user", "content": wrapped}]}
        if self.max_tokens:
            body["max_tokens"] = int(self.max_tokens)
        try:
            st, d = self._post(self.base_url + "/chat/completions", key, body, min(int(timeout_s), self.timeout_s))
        except (urllib.error.URLError, OSError, ValueError) as e:
            del key
            msg = str(getattr(e, "reason", e))
            return fail(f"{self.name} request failed: {msg}", t="timed out" in msg.lower())
        del key
        safe = json.dumps({"status": st, "model": model, "resp": d})[:4000]
        with open(os.path.join(logdir, f"{self.name}.log"), "a") as f:
            f.write(safe + "\n")
        text = None; tokens = None
        if st < 300:
            text = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            tokens = int((d.get("usage") or {}).get("total_tokens") or 0) or None
        if text:
            with open(os.path.join(logdir, f"{self.name}.last.md"), "w") as f:
                f.write(text)
            return {"ok": True, "timeout": False, "rc": 0, "text": text, "tokens": tokens, "detail": "", "raw": safe}
        return {"ok": False, "timeout": False, "rc": st, "text": None, "tokens": tokens,
                "detail": f"{self.name} HTTP {st}: {json.dumps(d)[:300]}" if st >= 300 else f"{self.name}: empty reply",
                "raw": safe}
