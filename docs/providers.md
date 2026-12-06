# Providers

Every backend is a *provider*: one object with a name, an eligibility check and a `run()` that returns a result dict.
The interface and the registry live in `sb/providers.py`. `sb.backends.ADAPTERS` is the same registry object, so older
code that indexes `ADAPTERS` keeps working.

## The interface

| member | meaning |
|---|---|
| `name` | unique key for `--backend`, routes, the ledger and the policy |
| `binary` | local executable the provider needs, or `None` |
| `kind` | `cli`, `http` or `cloud` |
| `pinned_only` | `True`: never in auto-routes, never a silent fallback; runs only with `--backend` |
| `remote` | `True`: runs off-host, so no local files, no job secrets, no write delivery |
| `available(job)` | `(ok, reason)`; static eligibility, no inference |
| `signed_in(...)` | `(ok, detail)`; read-only login probe |
| `run(job, wrapped, wrapped_path, policy, timeout_s, logdir)` | dict: `ok, timeout, rc, text, tokens, detail, raw` |

`sb.backends.Adapter` is the base class. The router asks the registry (`REGISTRY.pinned`, `REGISTRY.remote`) instead of
keeping its own per-backend name lists, so a new provider needs no change to `sb/core.py`.

## Adding a provider in code

```python
from sb.backends import Adapter, ADAPTERS

class MyProvider(Adapter):
    name = "mine"; kind = "http"; pinned_only = True; remote = True
    def run(self, job, wrapped, wrapped_path, policy, timeout_s, logdir): ...

ADAPTERS.register(MyProvider())
```

## Adding an HTTP API by configuration alone

Any service that speaks the OpenAI chat-completions protocol works through `sb/http_provider.py`. Add an entry to
`policy.json`:

```json
"providers": {
  "myapi": {
    "type": "openai_compatible",
    "base_url": "https://api.example.com/v1",
    "model": "example-model",
    "api_key_env": "MYAPI_API_KEY",
    "models": ["example-model"],
    "max_tokens": 4096
  }
}
```

Export the key in the worker environment (or `secrets.env`), restart the worker, then:

```
sb submit --backend myapi --kind research --prompt "..."
```

The config holds only the *name* of the key variable. The key is read at run time, held in memory for one request and
sent only in the Authorization header. It is never logged and never given to child processes. Built-in backend names
cannot be reused. `base_url` must be https (plain http only for localhost). Set `daily_job_caps.myapi` to bound a
metered service.
