"""Provider interface and registry.

Every backend the router can run (a subscription CLI, a cloud agent, an HTTP API) is a *provider*: one object with a
name, an eligibility check and a ``run()`` that returns a result dict. The router (``sb/core.py``) and the CLI only
talk to providers through this interface and through the capability flags below, never through per-backend
``if backend == "..."`` lists.

The contract (``Provider`` protocol; ``sb.backends.Adapter`` is the base class that implements it):

    name        unique key, used by ``--backend``, routes, the ledger and the policy
    binary      local executable the provider needs, or None (HTTP / cloud providers)
    kind        "cli" | "http" | "cloud"
    pinned_only True: never in auto-routes and never a silent fallback; only runs when asked for with --backend
    remote      True: runs off-host, so it cannot read local files, receive job secrets or write delivery files
    available(job)                     -> (ok, reason)       static eligibility, no login probe, no inference
    signed_in(cache_path, ...)         -> (ok, detail)       read-only login probe
    run(job, wrapped, wrapped_path, policy, timeout_s, logdir) -> dict with ok, timeout, rc, text, tokens, detail, raw

``REGISTRY`` is the single registry. ``sb.backends.ADAPTERS`` is the same object, so code that already indexes or
mutates ``ADAPTERS`` keeps working.
"""
from typing import Optional, Protocol, runtime_checkable

KINDS = ("cli", "http", "cloud")


@runtime_checkable
class Provider(Protocol):
    name: str
    binary: Optional[str]
    kind: str
    pinned_only: bool
    remote: bool

    def available(self, job): ...
    def signed_in(self, cache_path=None, now=None, force=False): ...
    def run(self, job, wrapped, wrapped_path, policy, timeout_s, logdir): ...


class Registry(dict):
    """name -> provider. A dict, so existing ``ADAPTERS[name]`` / ``.get`` / ``.items`` / ``.update`` code is unchanged.
    ``pinned`` and ``remote`` are live name sets maintained by ``register()``; they are read directly (``name in
    REGISTRY.pinned``) so a test that swaps an entry for a stub does not change a backend's policy class."""

    def __init__(self):
        super().__init__()
        self.pinned = set()
        self.remote = set()

    def register(self, provider, replace=False):
        missing = [m for m in ("name", "available", "signed_in", "run") if not hasattr(provider, m)]
        if missing:
            raise TypeError(f"provider {provider!r} is missing {', '.join(missing)}")
        name = provider.name
        if not isinstance(name, str) or not name or name == "base":
            raise ValueError(f"provider has no usable name: {name!r}")
        if name in self and not replace:
            raise ValueError(f"provider '{name}' is already registered")
        kind = getattr(provider, "kind", "cli")
        if kind not in KINDS:
            raise ValueError(f"provider '{name}': kind must be one of {KINDS}, got {kind!r}")
        self[name] = provider
        for flag, group in (("pinned_only", self.pinned), ("remote", self.remote)):
            if getattr(provider, flag, False):
                group.add(name)
            else:
                group.discard(name)
        return provider

    def unregister(self, name):
        self.pop(name, None); self.pinned.discard(name); self.remote.discard(name)

    def names(self):
        return list(self)


REGISTRY = Registry()
