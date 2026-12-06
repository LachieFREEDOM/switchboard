"""Capacity ledger: plain deterministic bookkeeping, no AI.

state/ledger.jsonl   append-only events (start/ok/fail/quota/auth/timeout)
state/capacity.json  per-backend block state {blocked_until, reason, kind}
"""
import json, os, re, time, fcntl, datetime as dt
from contextlib import contextmanager
from .fsutil import write_json_atomic

QUOTA_RE = re.compile(
    r"usage limit|rate[ _-]?limit|quota|too many requests|\b429\b|limit reached|hit your (?:usage |daily |weekly )?limit|"
    r"out of (?:credits|usage)|insufficient (?:credits|quota)|exceeded your|resource[_ ]exhausted|credit balance|"
    r"limit will reset|upgrade (?:your plan|to pro)|spending limit|usage[- ]based pricing", re.I)
AUTH_RE = re.compile(
    r"not logged in|please (?:sign|log) ?in|authentication required|unauthori[sz]ed|\b401\b|invalid (?:api key|token|credentials)|"
    r"login required|sign in to|run [`'\"]?\S*\s*login|token (?:has )?expired|no credentials", re.I)

# Terms-of-service / eligibility suspension (agy, 17 Oct 2026). Checked before quota/auth: it takes a backend down everywhere.
TOS_RE = re.compile(
    r"violation of (?:the )?terms|terms of service|eligibility check failed|account (?:has been )?(?:suspended|banned)|"
    r"service has been disabled|disabled (?:in|for) this account", re.I)

_UNITS = {"s": 1, "sec": 1, "second": 1, "m": 60, "min": 60, "minute": 60, "h": 3600, "hr": 3600, "hour": 3600, "d": 86400, "day": 86400}


def parse_reset(text, now=None):
    """Return epoch seconds when a quota resets, parsed from CLI error text, or None."""
    now = now if now is not None else time.time()
    t = text or ""
    # ISO-8601 timestamp near a reset/retry word
    m = re.search(r"(?:reset|retry|try again|available)[^\n]{0,40}?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", t, re.I)
    if m:
        s = m.group(1).replace(" ", "T").replace("Z", "+00:00")
        try:
            d = dt.datetime.fromisoformat(s)
            if d.tzinfo is None:
                d = d.astimezone()
            return d.timestamp()
        except ValueError:
            pass
    # epoch seconds e.g. "reset: 1760000000" / "resets_at": 1760000000
    m = re.search(r"reset\w*\"?\s*[:=]\s*\"?(\d{10})\b", t, re.I)
    if m:
        return float(m.group(1))
    # relative: "try again in 3 hours 20 minutes", "retry after 120 seconds", "resets in 2h"
    m = re.search(r"(?:in|after)\s+((?:\d+(?:\.\d+)?\s*(?:d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)\b[\s,and]*)+)", t, re.I)
    if m:
        total = 0.0
        for n, u in re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+)", m.group(1), re.I):
            u = u.lower().rstrip("s") if u.lower() not in ("s",) else "s"
            total += float(n) * _UNITS.get(u, _UNITS.get(u[:1], 0))
        if total > 0:
            return now + total
    # clock time: "resets at 3pm", "reset at 5:30 PM", "resets 11:00"
    m = re.search(r"reset\w*\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", t, re.I)
    if m and (m.group(2) or m.group(3)):
        h = int(m.group(1)) % 24; mi = int(m.group(2) or 0); ap = (m.group(3) or "").lower()
        if ap == "pm" and h < 12: h += 12
        if ap == "am" and h == 12: h = 0
        base = dt.datetime.fromtimestamp(now).astimezone()
        cand = base.replace(hour=h, minute=mi, second=0, microsecond=0)
        if cand.timestamp() <= now:
            cand += dt.timedelta(days=1)
        return cand.timestamp()
    return None


def classify_failure(text, detail=None):
    """'disabled' | 'quota' | 'auth' | 'error' from failure text (only call on failed runs).
    The ToS check runs on the adapter's error detail only, never on model output: a model that quotes a
    terms-of-service page must not take a backend down (grok false positive, 17 Oct 2026)."""
    if TOS_RE.search(text if detail is None else (detail or "")):
        return "disabled"
    if QUOTA_RE.search(text or ""):
        return "quota"
    if AUTH_RE.search(text or ""):
        return "auth"
    return "error"


class Ledger:
    def __init__(self, state_dir):
        self.dir = state_dir
        os.makedirs(state_dir, exist_ok=True)
        self.events = os.path.join(state_dir, "ledger.jsonl")
        self.cap = os.path.join(state_dir, "capacity.json")
        self.lock = os.path.join(state_dir, ".ledger.lock")

    @contextmanager
    def _locked(self):
        with open(self.lock, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _read_cap(self):
        try:
            with open(self.cap) as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _write_cap(self, data):
        write_json_atomic(self.cap, data, indent=1, sort_keys=True)

    def record(self, backend, event, job=None, now=None, **fields):
        rec = {"ts": round(now if now is not None else time.time(), 3), "backend": backend, "event": event}
        if job:
            rec["job"] = job
        rec.update({k: v for k, v in fields.items() if v is not None})
        with self._locked():
            with open(self.events, "a") as f:
                f.write(json.dumps(rec) + "\n")
        return rec

    def block(self, backend, until, reason, kind, now=None):
        now = now if now is not None else time.time()
        with self._locked():
            cap = self._read_cap()
            cap[backend] = {"blocked_until": round(until, 1), "reason": (reason or "")[:300], "kind": kind,
                            "since": round(now, 1)}
            self._write_cap(cap)

    def clear(self, backend):
        with self._locked():
            cap = self._read_cap()
            if cap.pop(backend, None) is not None:
                self._write_cap(cap)

    def blocked(self, backend, now=None):
        """Return the block record if backend is currently blocked, else None."""
        now = now if now is not None else time.time()
        b = self._read_cap().get(backend)
        if b and b.get("blocked_until", 0) > now:
            return b
        return None

    def iter_events(self):
        try:
            with open(self.events) as f:
                for line in f:
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue
        except FileNotFoundError:
            return

    def jobs_today(self, backend, now=None):
        now = now if now is not None else time.time()
        day0 = dt.datetime.fromtimestamp(now).astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return sum(1 for e in self.iter_events() if e.get("backend") == backend and e.get("event") == "start" and e.get("ts", 0) >= day0)

    def summary(self, backends, now=None):
        now = now if now is not None else time.time()
        day0 = dt.datetime.fromtimestamp(now).astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        out = {b: {"today_start": 0, "today_ok": 0, "today_fail": 0, "today_seconds": 0.0, "today_tokens": 0,
                   "total_ok": 0, "total_fail": 0, "last_ok": None, "last_error": None} for b in backends}
        for e in self.iter_events():
            b = e.get("backend")
            if b not in out:
                continue
            o = out[b]; ev = e.get("event"); today = e.get("ts", 0) >= day0
            if ev == "ok":
                o["total_ok"] += 1; o["last_ok"] = e["ts"]
            elif ev in ("fail", "quota", "auth", "timeout", "disabled"):
                o["total_fail"] += 1; o["last_error"] = {"ts": e["ts"], "event": ev, "detail": (e.get("detail") or "")[:160]}
            if today:
                if ev == "start": o["today_start"] += 1
                if ev == "ok": o["today_ok"] += 1
                if ev in ("fail", "quota", "auth", "timeout", "disabled"): o["today_fail"] += 1
                o["today_seconds"] += float(e.get("seconds") or 0)
                o["today_tokens"] += int(e.get("tokens") or 0)
        for b in backends:
            out[b]["blocked"] = self.blocked(b, now)
        return out
