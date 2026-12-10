"""Job store, routing, and worker loop. Deterministic; the only AI is inside the backend CLIs."""
import contextvars
import json, os, time, uuid, threading, datetime as dt, traceback, hashlib, shutil, faulthandler, signal
from .ledger import Ledger, classify_failure, parse_reset
from . import job_secrets as JS
from . import backends as B
from . import capabilities as CAP
from . import agents as AG
from . import deadline as DL
from .fsutil import write_json_atomic, flocked
from pathlib import Path
from zoneinfo import ZoneInfo
from . import completion as CP
from . import delivery
from . import heartbeat as HB


def _load_freeway():
    """Freeway router (pure stdlib, no network). Import from sys.path, else from the freeway/ folder beside the real sb/
    package (a test root that symlinks sb/ only). None if missing: Freeway then stays out and route() says why."""
    try:
        from freeway import router
        return router
    except ImportError:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "freeway", "router.py")
        if not os.path.exists(path):
            return None
        spec = importlib.util.spec_from_file_location("freeway_router", path)
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        return mod


FW = _load_freeway()  # Freeway: per-kind free-model picks for --public-text jobs (policy freeway.enabled)

from .paths import default_root, config_file
ROOT = default_root()
KINDS = ("coding", "research", "long_context", "file", "security")
TERMINAL = ("done", "failed", "cancelled", "needs_studio", "blocked", "unverified")  # blocked/unverified: 17 Nov completion contract
EXTERNAL = ("awaiting_dispatch", "dispatched")  # waiting on a human approval or an agent reply
PINNED_RETRY_ORDER = {"claude": ("codex", "cursor_cli"), "codex": ("claude", "cursor_cli")}
LOCAL_SUBSCRIPTIONS = frozenset(("claude", "codex", "cursor_cli", "grok", "agy", "studio_claude", "studio_codex"))
# Metered or API-only backends are explicit opt-in: never silently retried on a subscription/other backend.
# Which backends those are is declared by each provider (pinned_only) and tracked live by the registry (sb/providers.py).
PINNED_ONLY = B.ADAPTERS.pinned
NO_PINNED_FALLBACK = PINNED_ONLY
REMOTE_ONLY = B.ADAPTERS.remote  # off-host providers: no local files, no job secrets, no write delivery


def load_policy(root=None):
    root = root or ROOT
    with open(config_file(root, "policy", repo_fallback=False)) as f:
        p = json.load(f)
    B.register_configured(p)
    forb = set(p.get("forbidden_backends", []))
    for kind, chain in p["routes"].items():
        for b in chain:
            if b in PINNED_ONLY:
                raise ValueError(f"route {kind}: {b} is explicit opt-in only")
            if b in forb or b not in B.ADAPTERS:
                raise ValueError(f"route {kind}: backend '{b}' is forbidden or unknown")
    for k, v in (p.get("reasoning_effort") or {}).items():
        if v and v.lower() in p.get("forbidden_effort_values", []):
            raise ValueError(f"reasoning_effort {k}={v} is forbidden")
    return p


def timeout_minutes(meta, policy):
    """L-0050: every attempt has a deadline. meta.timeout_min, else policy.timeouts_minutes[kind], else timeouts_minutes._default."""
    t = policy.get("timeouts_minutes") or {}
    return int(meta.get("timeout_min") or t.get(meta.get("kind")) or t.get("_default") or 30)


def norm_submitter(submitter):
    """Canonical bot key for a submitter: last path segment, lower case ('ops/Mailbot' -> 'mailbot'); empty -> 'unknown'."""
    s = (submitter or "").strip().rstrip("/").split("/")[-1].strip().lower()
    return s or "unknown"


# Speed-up fix 4 (approved 4 Dec 2026): queued jobs start in priority order.
PRIORITY = {"high": 10, "normal": 0, "low": -10}
LOCAL_TZ = ZoneInfo(os.environ.get("SB_TZ", "UTC"))  # timezone for the morning_stagger window


def job_priority(meta, policy):
    """meta.priority ('high'|'normal'|'low', from sb submit --priority) wins; else a submitter in
    policy.queue_priority.high_submitters is high; else normal. policy.queue_priority.enabled false -> all equal."""
    qp = policy.get("queue_priority") or {}
    if not qp.get("enabled", True):
        return 0
    return requested_priority(meta, policy)


def requested_priority(meta, policy):
    p = meta.get("priority")
    if p is not None:
        return PRIORITY.get(str(p).lower(), 0)
    qp = policy.get("queue_priority") or {}
    return PRIORITY["high"] if norm_submitter(meta.get("submitter")) in qp.get("high_submitters", []) else 0


def ready_at(meta, policy):
    """Spread routine CLI jobs within the morning window without moving their source schedules."""
    cfg = policy.get("morning_stagger") or {}
    created = meta.get("created", 0)
    if (not cfg.get("enabled") or not created or requested_priority(meta, policy) > 0
            or meta.get("cmd") or meta.get("agent") or meta.get("backend") in PINNED_ONLY):
        return created
    if (meta.get("label") or "").startswith(tuple(cfg.get("skip_label_prefixes", ()))):
        return created
    local = dt.datetime.fromtimestamp(created, LOCAL_TZ)
    if not 7 <= local.hour < 9:
        return created
    end = local.replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
    window = min(int(cfg.get("max_delay_s", 1200)), int(end - created))
    if window <= 0:
        return created
    seed = hashlib.sha256(meta["id"].encode()).digest()
    return created + 1 + int.from_bytes(seed[:4], "big") % window


def submit_hash(submitter, prompt, workdir):
    """Idempotency key for sb submit: same submitter + prompt + workdir means the same job."""
    key = json.dumps([submitter or "", prompt, os.path.abspath(workdir) if workdir else ""])
    return hashlib.sha256(key.encode()).hexdigest()[:16]


class Store:
    def __init__(self, root=None):
        self.root = root or ROOT
        self.jobs = os.path.join(self.root, "jobs")
        os.makedirs(self.jobs, exist_ok=True)
        self.ledger = Ledger(os.path.join(self.root, "state"))

    def jdir(self, jid):
        return os.path.join(self.jobs, jid)

    def read(self, jid):
        with open(os.path.join(self.jdir(jid), "meta.json")) as f:
            return json.load(f)

    def write(self, meta):
        d = self.jdir(meta["id"])
        try:  # never lose a cancel request made by another process
            if json.load(open(os.path.join(d, "meta.json"))).get("cancel_requested"):
                meta["cancel_requested"] = True
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        write_json_atomic(os.path.join(d, "meta.json"), meta, indent=1)  # unique temp: CLI and worker may write at once

    def submit(self, kind, prompt, workdir=None, repo=None, ref=None, cmd=None, backend=None, timeout_min=None,
               studio=False, submitter=None, label=None, agent=None, no_agents=False, model=None,
               plan_fn=None, dedupe_s=0, extra=None, secrets=None):
        """Create a queued job and return its id. plan_fn(meta) -> plan.json dict runs BEFORE anything is created, so a
        planning error leaves no job behind. With dedupe_s, the same submitter+prompt+workdir within that window
        returns the existing (not failed/cancelled) job id instead of queueing duplicate work."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        if not prompt.strip() and not cmd:
            raise ValueError("empty prompt")
        jid = dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        d = self.jdir(jid)
        wd = os.path.abspath(workdir) if workdir else os.path.join(d, "work")
        meta = {"id": jid, "kind": kind, "status": "queued", "created": time.time(),
                "workdir": wd, "repo": repo, "ref": ref, "cmd": cmd, "backend": backend, "timeout_min": timeout_min,
                "submitter": submitter, "label": label, "attempts": [], "studio": bool(studio),
                "agent": agent, "no_agents": bool(no_agents), "model": model,
                "submit_hash": submit_hash(submitter, prompt, workdir)}
        for k, v in (extra or {}).items():
            if k not in ("id", "status", "created", "attempts"):
                meta[k] = v
        if meta.get("write_contract"):
            delivery_key = [meta.get("writable_roots"), meta.get("apply_target")]
            meta["submit_hash"] = hashlib.sha256(
                (meta["submit_hash"] + json.dumps(delivery_key)).encode()).hexdigest()[:16]
        requested = secrets if secrets is not None else meta.get("secrets")
        names = JS.validate(requested, load_policy(self.root)) if requested else []
        if names:
            if meta.get("agent") or meta.get("studio") or meta.get("backend") in REMOTE_ONLY:
                raise ValueError("--secrets requires a local child-process backend")
            meta["secrets"] = names
            meta["no_agents"] = True
            meta["submit_hash"] = hashlib.sha256((meta["submit_hash"] + json.dumps(sorted(names))).encode()).hexdigest()[:16]
        plan = plan_fn(meta) if plan_fn else None  # may raise: nothing exists on disk yet
        with flocked(os.path.join(self.ledger.dir, "submit.lock")):  # dedupe check + create are one step
            if dedupe_s:
                dup = self.find_recent(meta["submit_hash"], dedupe_s)
                if dup:
                    return dup
            try:
                os.makedirs(os.path.join(d, "logs"))
                with open(os.path.join(d, "prompt.md"), "w") as f:
                    f.write(prompt)
                os.makedirs(wd, exist_ok=True)
                os.makedirs(os.path.join(d, "work"), exist_ok=True)
                if plan is not None:
                    with open(os.path.join(d, "plan.json"), "w") as f:
                        json.dump(plan, f, indent=1)
                self.write(meta)  # meta.json last: the worker only ever sees complete jobs
            except BaseException:
                shutil.rmtree(d, ignore_errors=True)
                raise
            self.count_submit(submitter, meta["created"])  # still under submit.lock; dedupe hits are not counted
        return jid

    SUBMIT_COUNTS_DAYS = 60

    def count_submit(self, submitter, ts):
        """Per-bot jobs/day for the Switchboard Gate detector: state/submits_by_bot.json {"YYYY-MM-DD": {bot: n}}
        (local box date, bot = normalized submitter). Best effort: a counting error never fails a submit."""
        try:
            p = os.path.join(self.ledger.dir, "submits_by_bot.json")
            try:
                with open(p) as f:
                    counts = json.load(f)
            except (OSError, ValueError):
                counts = {}
            day = time.strftime("%Y-%m-%d", time.localtime(ts)); bot = norm_submitter(submitter)
            counts.setdefault(day, {})[bot] = counts.get(day, {}).get(bot, 0) + 1
            for k in sorted(counts)[:-self.SUBMIT_COUNTS_DAYS]:
                del counts[k]
            write_json_atomic(p, counts)
        except Exception:
            pass

    def find_recent(self, h, window_s, now=None):
        """Newest job with this submit_hash created within window_s that has not failed or been cancelled."""
        now = now or time.time()
        cutoff = dt.datetime.fromtimestamp(now - window_s - 60).strftime("%Y%m%d-%H%M%S")
        for jid in sorted(os.listdir(self.jobs), reverse=True):
            if jid[:15] < cutoff:  # ids start with their creation time; skip reading old jobs
                continue
            try:
                m = self.read(jid)
            except (OSError, json.JSONDecodeError):
                continue
            if (m.get("submit_hash") == h and now - m.get("created", 0) < window_s
                    and m.get("status") not in ("failed", "cancelled")):
                return jid
        return None

    def list(self, status=None):
        out = []
        for jid in sorted(os.listdir(self.jobs)):
            try:
                m = self.read(jid)
            except (FileNotFoundError, json.JSONDecodeError, NotADirectoryError):
                continue
            if status is None or m["status"] == status:
                out.append(m)
        return out

    def _finish(self, meta, status, text):
        d = self.jdir(meta["id"])
        rel = self.reliability()
        if status == "failed" and rel.get("status_every_path"):
            # Finalize worker failures before deriving the receipt and alert from the result.
            text = CP.ensure_line(JS.redact(text or ""), status)
        if rel.get("completion_contract"):
            verdict = self.verified_status(meta, text)
            if not (meta.get("sb_status") or {}).get("label"):
                meta["attention"] = "NEEDS-ATTENTION"
            # Exit failures/cancellation remain failures even if stdout claims COMPLETE.
            if status == "done":
                status = verdict
        status, text = delivery.finish(Path(d) / "work", meta, status, text)
        if status == "done" and rel.get("artifact_check"):  # FX5 (22 Nov 2026): COMPLETE that names files -> files exist
            status, text = self.artifact_check(meta, text)
        if failover := meta.get("failover"):
            text = (f"Backend failover: {failover['from']} → {failover['to']} ({failover['reason']})\n\n"
                    + (text or ""))
        if rel.get("status_every_path"):  # FX6: every RESULT.md ends with an SB-STATUS line (cancel, all-failed, ...)
            text = CP.ensure_line(text, status, meta)
        with open(os.path.join(d, "RESULT.md"), "w") as f:
            f.write(JS.redact(text).rstrip() + "\n")
        meta["status"] = status; meta["finished"] = time.time()
        self.write(meta)
        with open(os.path.join(d, "done"), "w") as f:
            f.write(status + "\n")
        if status in CP.NOT_OK:
            self.never_silent(meta, status)
        elif rel.get("done_wake"):  # FX1: COMPLETE wakes the submitter too (sb_backend_watch --job sends the done-wake)
            self.notify(rel, meta)
        return status

    def artifact_check(self, meta, text):
        """FX5: paths the result says it wrote must exist and be modified since the job started. Missing or stale ->
        blocked (PARTIAL "claimed file missing"). Present -> meta.receipts [{path, size, sha256}]. Returns (status, text)."""
        start = meta.get("started") or meta.get("created") or 0
        receipts, bad = [], []
        for p in CP.claimed_paths(text):
            try:
                s = os.stat(p)
            except OSError:
                bad.append(p + " (missing)"); continue
            if s.st_mtime < start - 1:
                bad.append(p + " (not modified since job start)"); continue
            sha = None
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    sha = hashlib.file_digest(f, "sha256").hexdigest()
            receipts.append({"path": p, "size": s.st_size, "sha256": sha})
        if receipts:
            meta["receipts"] = receipts
        if not bad:
            return "done", text
        reason = "claimed file missing: " + ", ".join(bad)[:250]
        meta["sb_status"] = {"label": "PARTIAL", "reason": reason, "category": "missing_input"}
        return "blocked", (text or "").rstrip() + f"\n\nSB-STATUS: PARTIAL — {reason}"

    def reliability(self):
        try:
            return load_policy(self.root).get("reliability") or {}
        except Exception:
            return {}

    def verified_status(self, meta, text):
        """Completion contract (17 Nov 2026): backend exit 0 is not proof of done. Returns the job status for a result.
        Off (policy.reliability.completion_contract false) -> 'done' as before."""
        if not self.reliability().get("completion_contract"):
            return "done"
        status, label, reason = CP.verdict(text)
        meta["sb_status"] = {"label": label, "reason": reason, "category": None if status == "done" else CP.classify(text, meta)}
        return status

    def never_silent(self, meta, status):
        """Never-silent rule: any job ending other than verified COMPLETE alerts at once. alerts.jsonl here + the optional notify_cmd hook
        (per-job dedupe, lesson bump). Never raises."""
        rel = self.reliability()
        if not rel.get("never_silent"):
            return
        try:
            why = (meta.get("sb_status") or {}).get("reason") or status
            DL.alert(self.root, "JOB_" + status.upper(), meta["id"], f"{meta.get('label') or meta.get('kind')} "
                     f"(from {meta.get('submitter')}): {why}"[:300], submitter=meta.get("submitter"))
            self.notify(rel, meta)
        except Exception:
            pass

    def notify(self, rel, meta):
        """Launch policy.reliability.notify_cmd for this job (detached). Never raises."""
        try:
            cmd = [c.format(id=meta["id"]) for c in rel.get("notify_cmd", [])]
            if cmd:
                import subprocess
                subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        except Exception:
            pass

    def complete(self, jid, text, status="done"):
        """Finish a job whose result came back from an agent (or was produced outside the worker)."""
        m = self.read(jid)
        if m["status"] in TERMINAL:
            raise ValueError(f"job already {m['status']}")
        if status not in ("done", "failed", "blocked"):
            raise ValueError("status must be done, failed or blocked")
        label, reason = CP.parse(text)
        if label and self.reliability().get("completion_contract"):  # an agent reply that carries the line wins
            status = CP.TO_STATUS[label]
            m["sb_status"] = {"label": label, "reason": reason, "category": None if status == "done" else CP.classify(text, m)}
        m["backend_used"] = m.get("agent_now") or m.get("backend_used") or "external"
        status = self._finish(m, status, text)
        name = m["backend_used"] if m["backend_used"].startswith("agent:") else "agent:" + m["backend_used"]
        self.ledger.record(name, "ok" if status == "done" else "fail", jid)
        if status == "failed" and AG.CAPACITY_RE.search(text or ""):
            try:
                cd = int((load_policy(self.root).get("agents") or {}).get("capacity_cooldown_minutes", 60))
            except Exception:
                cd = 60
            self.ledger.block(name, time.time() + cd * 60, "capacity error in agent reply", "quota")
        return m

    VERIFY_LABELS = {"complete": "COMPLETE", "partial": "PARTIAL", "blocked": "BLOCKED", "failed": "FAILED"}

    def verify(self, jid, status, evidence, by):
        """Owner verification (25 Nov 2026, jobs 44f685/1a2405): the only way out of 'unverified'. Moves unverified -> the
        status for that label, nothing else. Evidence must be a readable file; COMPLETE also needs an SB-STATUS: COMPLETE
        line in it. Records evidence path/size/sha256 + who in meta, appends to RESULT.md and logs/verify.jsonl."""
        label = self.VERIFY_LABELS.get((status or "").lower())
        if not label:
            raise ValueError("status must be complete, partial, blocked or failed")
        by = (by or "").strip()
        if not by:
            raise ValueError("--by is required")
        m = self.read(jid)
        if m["status"] != "unverified":
            raise ValueError(f"job is {m['status']}, not unverified; sb verify only resolves unverified jobs")
        evidence = os.path.abspath(evidence)
        if not os.path.isfile(evidence):
            raise ValueError(f"evidence {evidence} is not a readable file")
        with open(evidence, "rb") as f:
            raw = f.read()
        found = [g[0].upper() for g in CP.STATUS_RE.findall(raw.decode("utf-8", "replace"))]
        if label == "COMPLETE" and (not found or found[-1] != "COMPLETE"):
            raise ValueError("evidence has no final SB-STATUS: COMPLETE line; refusing to verify complete")
        new = CP.TO_STATUS[label]
        rec = {"at": time.time(), "by": by, "from": m["status"], "to": new, "label": label, "evidence": evidence,
               "evidence_size": len(raw), "evidence_sha256": hashlib.sha256(raw).hexdigest(),
               "evidence_sb_status": found[-1] if found else None}
        reason = f"owner-verified by {by} from {evidence} (sha256 {rec['evidence_sha256'][:12]})"
        m["owner_verification"] = rec
        m["sb_status"] = {"label": label, "reason": reason, "category": None if new == "done" else CP.classify(raw.decode("utf-8", "replace"), m)}
        if new == "done":
            m.pop("attention", None)
        m["status"] = new
        d = self.jdir(jid)
        with open(os.path.join(d, "RESULT.md"), "a") as f:
            f.write(f"\n--- Owner verification ({by}) ---\nEvidence: {evidence} ({len(raw)} bytes, sha256 {rec['evidence_sha256']})\n"
                    f"\nSB-STATUS: {label} — {reason}\n")
        self.write(m)
        with open(os.path.join(d, "done"), "w") as f:
            f.write(new + "\n")
        os.makedirs(os.path.join(d, "logs"), exist_ok=True)
        with open(os.path.join(d, "logs", "verify.jsonl"), "a") as f:
            f.write(json.dumps(dict(rec, job=jid)) + "\n")
        os.makedirs(os.path.join(self.root, "logs"), exist_ok=True)
        with open(os.path.join(self.root, "logs", "verify.jsonl"), "a") as f:
            f.write(json.dumps(dict(rec, job=jid)) + "\n")
        if new in CP.NOT_OK:
            self.never_silent(m, new)
        return m

    def cancel(self, jid, by=None):
        m = self.read(jid)
        if m["status"] in TERMINAL:
            return m["status"]
        m["cancel_requested"] = True
        m["cancelled_by"] = by or m.get("cancelled_by") or "sb cancel"
        if m["status"] in ("queued",) + EXTERNAL:
            self._finish(m, "cancelled", "Cancelled before start.")
            return "cancelled"
        self.write(m)
        try:
            pid = int(open(os.path.join(self.jdir(jid), "logs", "current.pid")).read().strip())
        except (FileNotFoundError, ValueError):
            pid = None
        if pid:
            try:
                os.killpg(pid, 15)
            except (ProcessLookupError, PermissionError):
                pass
        return "cancelling"


def route(meta, policy, ledger, now=None, check_auth=True, allowed=None):
    """Ordered list of (backend, skip_reason_or_None), optionally limited to allowed backends."""
    chain = [meta["backend"]] if meta.get("backend") else (
        ["studio_claude", "studio_codex"] if meta.get("studio") else list(policy["routes"][meta["kind"]]))
    # Freeway (10 Dec 2026): a --public-text job with nothing pinned may try the shortlist's free picks for its kind
    # first, then its normal route. for_job() returns None whenever Freeway must stay out; every private-data guard
    # (secrets, private workdir/write-roots, allow-list) is re-checked there through B.free_model_refusal.
    fw = None
    if allowed is None and FW is not None:
        fw = FW.for_job(meta, policy, os.path.dirname(ledger.dir), B.free_model_refusal, B.FREE_BACKENDS)
    elif allowed is None and meta.get("public_text") and (policy.get("freeway") or {}).get("enabled"):
        fw = {"models": {}, "order": [], "picks": [], "reasons": ["Freeway: router module missing; free models skipped"]}
    free_now = set()
    if fw is not None:
        meta["freeway"] = {k: fw[k] for k in ("models", "order", "reasons", "picks")}
        free_now = set(fw["order"])
        chain = list(fw["order"]) + [b for b in chain if b not in free_now]
    out = []
    for b in chain:
        if (allowed is not None and b not in allowed) or (b in PINNED_ONLY and meta.get("backend") != b and b not in free_now):
            continue
        blk = ledger.blocked(b, now)
        if blk and blk.get("kind") == "disabled":
            out.append((b, f"disabled (ToS/eligibility): {blk['reason'][:80]}")); continue
        if meta.get("secrets") and b in REMOTE_ONLY:
            out.append((b, "secrets require a local child-process backend")); continue
        a = B.ADAPTERS.get(b)
        if a is None or b in policy.get("forbidden_backends", []):
            out.append((b, "forbidden/unknown")); continue
        ok, why = a.available(meta)
        if not ok:
            out.append((b, why)); continue
        if b == "cursor_cloud" and not policy["cursor_cloud"].get("enabled", True):
            out.append((b, "disabled in policy")); continue
        if meta.get("write_contract") and b in REMOTE_ONLY:
            out.append((b, "file delivery requires a local backend")); continue
        if check_auth:
            signed, detail = a.signed_in(os.path.join(ledger.dir, "auth.json"))
            if not signed:
                out.append((b, f"not signed in ({detail[:60]})")); continue
        if meta.get("writable_roots") and b in (policy.get("reliability") or {}).get("sandboxed_backends", []) \
                and not getattr(a, "add_dirs", False):
            out.append((b, "sandboxed: cannot write " + ", ".join(meta["writable_roots"])[:80])); continue
        if blk:
            out.append((b, f"blocked ({blk['kind']}) until {dt.datetime.fromtimestamp(blk['blocked_until']).strftime('%a %H:%M')}: {blk['reason'][:80]}")); continue
        cap = policy.get("daily_job_caps", {}).get(b)
        if cap is not None and ledger.jobs_today(b, now) >= cap:
            out.append((b, f"daily cap {cap} reached")); continue
        out.append((b, None))
    if policy.get("scorecard_routing"):  # learned ordering, default off (sb/scorecard.py)
        from . import scorecard as SC
        out = SC.reorder(out, meta, policy, ledger, os.path.dirname(ledger.dir), now)
    from . import pools
    return freeway_front(pools.reorder(out, meta, policy, ledger, meta.get("prompt", ""))[0], meta)


def freeway_front(order, meta):
    """Keep Freeway's free picks ahead of the subscription route, in pick order, after any pool/scorecard reordering."""
    pos = {b: i for i, b in enumerate((meta.get("freeway") or {}).get("order") or [])}
    if not pos:
        return order
    return sorted([e for e in order if e[0] in pos], key=lambda e: pos[e[0]]) + [e for e in order if e[0] not in pos]


class Worker:
    def __init__(self, root=None, policy=None, adapters=None):
        self.store = Store(root); self.root = self.store.root
        self.policy = policy or load_policy(self.root)
        B.register_configured(self.policy)
        self.adapters = adapters or B.ADAPTERS
        self.busy = {}  # backend -> count
        self.waiting = {}  # job id -> (priority, backends it would take now); see _acquire
        self.running = set()
        self.lock = threading.Lock()
        self.hb = os.path.join(self.root, "state", "worker.heartbeat")
        self.logf = os.path.join(self.root, "logs", "worker.log")

    def _handoff_cursor_cloud(self, meta, wrapped, pol, minutes):
        st = self.store; cc = pol.get("cursor_cloud") or {}
        spec = {"kind": "cursor_cloud", "job_id": meta["id"], "repo": meta["repo"], "ref": meta.get("ref"),
                "model": (cc.get("model") or {}).get("id", "composer-2"),
                "rules": "Normal effort only: never Max mode, never xhigh/extra-high/max reasoning. Included Ultra allowance only.",
                "limits": {"max_minutes": min(minutes, int(cc.get("max_minutes", 45))),
                           "max_total_tokens": int(cc.get("max_total_tokens", 25000000))},
                "auto_create_pr": bool(cc.get("auto_create_pr", False)), "prompt": wrapped}
        d = os.path.join(st.jdir(meta["id"]), "outbox"); os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "cursor_cloud.json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(spec, f, indent=1)
        meta["dispatch"] = {"kind": "cursor_cloud", "agent": "cursor_cloud", "spec": path}
        meta["agent_now"] = "cursor_cloud"
        meta["attempts"].append({"backend": "cursor_cloud", "ok": True, "seconds": 0, "rc": None, "tokens": None, "detail": "handed to Coordinator"})
        self.store.ledger.record("cursor_cloud", "start", meta["id"], kind=meta["kind"])
        with open(os.path.join(st.jdir(meta["id"]), "RESULT.md"), "w") as f:
            f.write(f"Cursor cloud job handed to Coordinator (kind cursor_cloud). Launch spec: {path}\n"
                    f"Coordinator: launch a Cursor cloud agent on {meta['repo']} with that prompt and model {spec['model']} at normal effort, "
                    f"stop at {spec['limits']['max_minutes']} min / {spec['limits']['max_total_tokens']} tokens, then "
                    f"`sb complete {meta['id']} --result-file <summary>` (or `--status failed`, then resubmit with --no-cloud to use the CLIs).\n")
        meta["status"] = "awaiting_dispatch"; st.write(meta)
        return "awaiting_dispatch"

    def recover(self):
        """Requeue jobs left 'running' by a crashed worker."""
        for m in self.store.list("running"):
            try:  # kill an orphaned backend process from the dead worker
                os.killpg(int(open(os.path.join(self.store.jdir(m["id"]), "logs", "current.pid")).read().strip()), 9)
            except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
                pass
            m["status"] = "queued"; m.setdefault("recovered", 0); m["recovered"] += 1
            if m["recovered"] > 2:
                self.store._finish(m, "failed", "Worker crashed repeatedly while running this job.")
            else:
                self.store.write(m)

    def _slot(self, backend):
        lim = self.policy.get("backend_concurrency", {}).get(backend, 1)
        return self.busy.get(backend, 0) < lim

    SLOT_POLL_S = 2

    def _acquire(self, meta, cands, first_wait_s):
        """Speed-up fix 1 (4 Dec 2026): take a slot on cands[0]; once first_wait_s has passed, take the first of cands
        with a free slot instead. A backend is left to a waiting job with higher priority (fix 4). Caller holds the
        slot on return. Returns (backend, rank in cands, seconds waited), or (None, None, seconds) when cancelled."""
        jid = meta["id"]; prio = job_priority(meta, self.policy); t0 = time.monotonic()
        try:
            while not self.store.read(jid).get("cancel_requested"):
                waited = time.monotonic() - t0
                ok = cands if waited >= first_wait_s else cands[:1]
                with self.lock:
                    self.waiting[jid] = (prio, ok)
                    for rank, b in enumerate(cands):
                        if b in ok and self._slot(b) and not any(
                                p > prio and b in w for j, (p, w) in self.waiting.items() if j != jid):
                            self.busy[b] = self.busy.get(b, 0) + 1
                            return b, rank, round(waited, 1)
                poll = min(self.SLOT_POLL_S, first_wait_s - waited) if waited < first_wait_s else self.SLOT_POLL_S
                time.sleep(poll)
            return None, None, round(time.monotonic() - t0, 1)
        finally:
            with self.lock:
                self.waiting.pop(jid, None)

    def execute_fanout(self, meta):
        """Run one research prompt on N backends with headroom, in parallel, then concatenate.

        When fanout_merge is set (the default), one extra pass on the free opencode model merges the parts.
        backend_used is that merge when it succeeds, otherwise the first part that returned text.
        """
        from .fanout import MERGE_BACKEND, concatenate, headroom, merge_prompt, select
        st = self.store; L = st.ledger; pol = self.policy
        minutes = timeout_minutes(meta, pol)
        with open(os.path.join(st.jdir(meta["id"]), "prompt.md")) as f:
            prompt = f.read()
        wrapped = B.wrap_prompt(prompt, minutes, pol["max_turns"], (pol.get("reliability") or {}).get("completion_contract"), policy=pol)
        logdir = os.path.join(st.jdir(meta["id"]), "logs")
        meta["logdir"] = logdir
        probe = dict(meta); probe["backend"] = None
        order = route(probe, pol, L)
        by_skip = dict(order)
        chosen = []
        for b in meta.get("fanout_backends") or []:
            if by_skip.get(b) is None and headroom(b, L, pol) > 0 and b not in chosen:
                chosen.append(b)
        for b in select(order, int(meta["fanout"]), L, pol):
            if len(chosen) >= int(meta["fanout"]):
                break
            if b not in chosen:
                chosen.append(b)
        if not chosen:
            st._finish(meta, "failed", "Fan-out: no research backend has headroom.")
            return "failed"
        meta["fanout_backends"] = chosen
        meta["status"] = "running"; meta["started"] = meta.get("started") or time.time()
        st.write(meta)
        bag = {}

        def run_one(backend):
            wpath = os.path.join(st.jdir(meta["id"]), f"prompt.{backend}.md")
            with open(wpath, "w") as f:
                f.write(wrapped)
            while True:
                with self.lock:
                    if self._slot(backend):
                        self.busy[backend] = self.busy.get(backend, 0) + 1
                        break
                if st.read(meta["id"]).get("cancel_requested"):
                    bag[backend] = {"ok": False, "timeout": False, "rc": None, "text": None, "tokens": None,
                                    "detail": "cancelled", "raw": "", "seconds": 0, "skipped": True}
                    return
                time.sleep(0.2)
            t0 = time.time()
            L.record(backend, "start", meta["id"], kind=meta["kind"])
            try:
                r = self.adapters[backend].run(meta, wrapped, wpath, pol, minutes * 60, logdir)
            except Exception as e:
                r = {"ok": False, "timeout": False, "rc": None, "text": None, "tokens": None,
                     "detail": f"adapter exception: {e}", "raw": traceback.format_exc()}
            finally:
                with self.lock:
                    self.busy[backend] -= 1
            r = JS.safe_result(r)
            r["seconds"] = round(time.time() - t0, 1)
            bag[backend] = r

        threads = [threading.Thread(target=contextvars.copy_context().run, args=(run_one, b), name=f"fanout-{b}") for b in chosen]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if st.read(meta["id"]).get("cancel_requested"):
            st._finish(meta, "cancelled", "Cancelled.")
            return "cancelled"
        parts, failures = [], []
        for backend in chosen:
            r = bag.get(backend) or {"ok": False, "detail": "no result", "seconds": 0, "raw": "", "timeout": False}
            if r.get("skipped"):
                continue
            secs = r.get("seconds") or 0
            text = (r.get("text") or "").strip()
            if r.get("ok") and text:
                L.record(backend, "ok", meta["id"], seconds=secs, tokens=r.get("tokens"))
                L.clear(backend)
                parts.append((backend, text))
                meta["attempts"].append({"backend": backend, "ok": True, "seconds": secs, "rc": r.get("rc"),
                                         "tokens": r.get("tokens"), "detail": "fanout"})
                continue
            blob = (r.get("detail") or "") + "\n" + (r.get("raw") or "")
            kind = "timeout" if r.get("timeout") else ("error" if r.get("ok") else classify_failure(blob, r.get("detail") or ""))
            if kind == "error" and r.get("ok"):
                r["detail"] = r.get("detail") or "empty output"
            if kind == "quota":
                until = parse_reset(blob) or time.time() + 60 * pol["default_cooldown_minutes"].get(backend, 300)
                L.block(backend, until, r.get("detail") or "quota/rate limit", "quota")
            elif kind == "auth":
                L.block(backend, time.time() + 60 * pol.get("auth_cooldown_minutes", 360), "not signed in / auth error", "auth")
            elif kind == "disabled":
                from .probe import DISABLED_FOR_S
                if not (L.blocked(backend) or {}).get("kind") == "disabled":
                    L.block(backend, time.time() + DISABLED_FOR_S, (r.get("detail") or blob)[:300], "disabled")
                    DL.alert(self.root, "DISABLED", meta["id"], f"backend {backend} returned a ToS/eligibility error; routing to it stopped")
            L.record(backend, kind if kind != "error" else "fail", meta["id"], seconds=secs, tokens=r.get("tokens"),
                     detail=(r.get("detail") or "")[:300])
            failures.append(f"- {backend}: {kind} after {secs}s ({(r.get('detail') or '').strip()[:200]})")
            meta["attempts"].append({"backend": backend, "ok": False, "seconds": secs, "rc": r.get("rc"),
                                     "tokens": r.get("tokens"), "detail": (r.get("detail") or "")[:300]})
        if not parts:
            st._finish(meta, "failed", "Fan-out: every backend failed or was unavailable:\n" + "\n".join(failures))
            return "failed"
        part_dir = os.path.join(st.jdir(meta["id"]), "fanout")
        os.makedirs(part_dir, exist_ok=True)
        for b, text in parts:
            with open(os.path.join(part_dir, b + ".md"), "w") as f:
                f.write(JS.redact(text).rstrip() + "\n")
        body = concatenate(parts)
        merged = None
        if meta.get("fanout_merge", True):
            free = (pol.get("free_models") or {}).get(MERGE_BACKEND) or []
            oc = self.adapters.get(MERGE_BACKEND)
            if free and oc is not None and headroom(MERGE_BACKEND, L, pol) > 0:
                signed, _detail = oc.signed_in(os.path.join(L.dir, "auth.json"))
                if signed:
                    mprompt = B.wrap_prompt(merge_prompt(body), min(minutes, 10), pol["max_turns"], policy=pol)
                    wpath = os.path.join(st.jdir(meta["id"]), "prompt.merge.md")
                    with open(wpath, "w") as f:
                        f.write(mprompt)
                    job = dict(meta); job["model"] = free[0]; job["backend"] = MERGE_BACKEND
                    t0 = time.time()
                    L.record(MERGE_BACKEND, "start", meta["id"], kind=meta["kind"])
                    try:
                        r = oc.run(job, mprompt, wpath, pol, min(minutes, 10) * 60, logdir)
                    except Exception as e:
                        r = {"ok": False, "text": None, "tokens": None, "rc": None, "detail": f"adapter exception: {e}"}
                    r = JS.safe_result(r)
                    secs = round(time.time() - t0, 1)
                    if r.get("ok") and (r.get("text") or "").strip():
                        merged = r["text"].strip()
                        L.record(MERGE_BACKEND, "ok", meta["id"], seconds=secs, tokens=r.get("tokens"))
                        meta["attempts"].append({"backend": MERGE_BACKEND, "ok": True, "seconds": secs, "rc": r.get("rc"),
                                                 "tokens": r.get("tokens"), "detail": "fanout merge"})
                    else:
                        L.record(MERGE_BACKEND, "fail", meta["id"], seconds=secs, detail=(r.get("detail") or "merge failed")[:300])
                        meta["attempts"].append({"backend": MERGE_BACKEND, "ok": False, "seconds": secs, "rc": r.get("rc"),
                                                 "tokens": r.get("tokens"), "detail": (r.get("detail") or "")[:300]})
        if merged:
            final = f"# Merged\n\n{merged}\n\n# Parts\n\n{body}"
            meta["backend_used"] = MERGE_BACKEND
        else:
            final = body if not failures else body + "\n# Skipped\n\n" + "\n".join(failures) + "\n"
            meta["backend_used"] = parts[0][0]
        meta["fanout_merged"] = bool(merged)
        meta.pop("backend_now", None)
        status = st.verified_status(meta, final)
        st._finish(meta, status, final)
        return status

    def execute(self, meta):
        try:
            values = JS.fetch(meta.get("secrets"), self.policy)
        except JS.SecretError as e:
            self.store._finish(meta, "failed", str(e))
            return "failed"
        token = JS._ACTIVE.set(values)
        try:
            if values:
                meta["no_agents"] = True
                if meta.get("agent") or meta.get("studio") or meta.get("backend") in REMOTE_ONLY:
                    self.store._finish(meta, "failed", "Secrets require a local child-process backend.")
                    return "failed"
            return self._execute(meta)
        except Exception:
            tb = JS.redact(traceback.format_exc())
            self.log(f"job {meta['id']} crashed:\n{tb}")
            self.store._finish(meta, "failed", "Worker error:\n" + tb)
            return "failed"
        finally:
            JS._ACTIVE.reset(token)

    def _execute(self, meta):
        """Run one job through the fallback chain. Blocking. Returns final status."""
        if meta.get("fanout"):
            return self.execute_fanout(meta)
        st = self.store; L = st.ledger; pol = self.policy
        minutes = timeout_minutes(meta, pol)
        with open(os.path.join(st.jdir(meta["id"]), "prompt.md")) as f:
            prompt = f.read()
        if meta.get("write_contract"):
            local_work = os.path.join(st.jdir(meta["id"]), "work")
            if local_work not in (meta.get("writable_roots") or []) and local_work != meta["workdir"]:
                meta["delivery_workdir"] = local_work
        meta["timeout_min_effective"] = minutes
        base_wrapped = B.wrap_prompt(prompt + delivery.instructions(meta), minutes, pol["max_turns"], (pol.get("reliability") or {}).get("completion_contract"), policy=pol)
        wpath = os.path.join(st.jdir(meta["id"]), "prompt.wrapped.md")
        meta["logdir"] = os.path.join(st.jdir(meta["id"]), "logs")
        failures = []; stalled = False; rel = pol.get("reliability") or {}; failover = None
        pl = CAP.plan(meta, prompt, pol, L, route, self.root)
        meta["plan"] = {"agent": pl["agent"], "order": [b for b, w in pl["order"] if not w], "reasons": pl["reasons"],
                        "suggestions": pl["suggestions"][:6]}
        st.write(meta)
        if pl["agent"]:
            agent = pl["agent"]["name"]; meta["agent_now"] = agent
            L.record("agent:" + agent, "start", meta["id"], kind=meta["kind"])
            spec = AG.load_agents(self.root)[agent]
            r = AG.dispatch(meta, spec, prompt, pol, minutes)
            meta.setdefault("dispatch", {}).update(r["info"])
            meta["attempts"].append({"backend": "agent:" + agent, "ok": r["status"] != "failed", "seconds": 0, "rc": None,
                                     "tokens": None, "detail": r["status"]})
            forced = bool(meta.get("agent") or meta.get("studio"))
            if r["status"] in EXTERNAL:
                with open(os.path.join(st.jdir(meta["id"]), "RESULT.md"), "w") as f:
                    f.write(r["text"] + "\n")
                meta["status"] = r["status"]; st.write(meta)
                return r["status"]
            L.record("agent:" + agent, "fail", meta["id"], detail=r["text"][:300])
            if r.get("capacity"):
                cd = int((pol.get("agents") or {}).get("capacity_cooldown_minutes", 60))
                L.block("agent:" + agent, time.time() + cd * 60, r["text"][:200], "quota")
            failures.append(f"- agent:{agent}: {r['text'][:200]}")
            if forced:
                st._finish(meta, "failed", "\n".join(failures)); return "failed"
        todo = list(pl["order"])  # May append one subscription retry for a pinned backend.
        fw_models = {b: list(ms) for b, ms in ((meta.get("freeway") or {}).get("models") or {}).items()}  # Freeway picks
        fw_cfg = FW.settings(pol) if FW is not None else {}; free_tries = 0
        sw = pol.get("slot_wait") or {}
        wait_s = max(0, float(sw.get("first_choice_max_s", 60)))
        spread = sw.get("enabled", True)
        while todo:
            failures += [f"- {b}: skipped ({skip})" for b, skip in todo if skip]
            todo = [e for e in todo if not e[1]]
            if not todo:
                break
            if st.read(meta["id"]).get("cancel_requested"):
                st._finish(meta, "cancelled", "Cancelled."); return "cancelled"
            if todo[0][0] == "cursor_cloud":  # handed to Coordinator: it launches the cloud agent on the operator's Ultra plan
                wrapped = base_wrapped + CAP.caps_block(pl["caps"].get("cursor_cloud"))
                with open(wpath, "w") as f:
                    f.write(wrapped)
                return self._handoff_cursor_cloud(meta, wrapped, pol, minutes)
            # Fix 1: first free backend in plan order; the #1 choice gets wait_s. A --backend pin is never moved.
            cands = [b for b, _ in todo if b != "cursor_cloud"]
            if meta.get("backend") or not spread:
                cands = cands[:1]
            backend, rank, waited = self._acquire(meta, cands, wait_s)
            if backend is None:  # honour cancel while waiting (14 Nov slot-wait fix)
                st._finish(meta, "cancelled", "Cancelled while waiting for a backend slot."); return "cancelled"
            todo = [e for e in todo if e[0] != backend]
            meta.setdefault("slot_picks", []).append({"backend": backend, "rank": rank, "first_choice": cands[0],
                                                      "waited_s": waited, "wait_limit_s": wait_s})
            crashed = False
            free_pick = None; run_s = minutes * 60
            if fw_models:  # Freeway: a free attempt uses the next pick for that backend and a shorter deadline
                if backend in B.FREE_BACKENDS and fw_models.get(backend):
                    free_pick = fw_models[backend].pop(0); free_tries += 1
                    run_s = min(minutes, int(fw_cfg["attempt_timeout_minutes"])) * 60
                meta["model"] = free_pick  # the job had no --model (Freeway never touches pinned jobs)
            try:
                if st.read(meta["id"]).get("cancel_requested"):
                    st._finish(meta, "cancelled", "Cancelled.")
                    return "cancelled"
                wrapped = base_wrapped + CAP.caps_block(pl["caps"].get(backend)) + B.hindsight_guidance(pol, backend, meta)
                with open(wpath, "w") as f:
                    f.write(wrapped)
                t0 = time.time()
                meta.update(status="running", backend_now=backend, attempt_started=t0, started=meta.get("started") or t0)
                if failover and backend == failover["to"]:
                    meta["failover"] = failover
                st.write(meta)
                L.record(backend, "start", meta["id"], kind=meta["kind"])
                try:
                    r = self.adapters[backend].run(meta, wrapped, wpath, pol, run_s, meta["logdir"])
                except Exception as e:  # adapter bug or network error -> fallback
                    crashed = True
                    r = {"ok": False, "timeout": False, "rc": None, "text": None, "tokens": None,
                         "detail": f"adapter exception: {e}", "raw": traceback.format_exc()}
            finally:
                with self.lock:
                    self.busy[backend] -= 1
            r = JS.safe_result(r)
            secs = round(time.time() - t0, 1)
            if free_pick and r["ok"]:  # Freeway: a free reply counts only with SB-STATUS COMPLETE; else next option
                fstatus, flabel, _ = CP.verdict(r.get("text") or "")
                if fstatus != "done":
                    # Model text stays out of the failure detail so it cannot trip the quota/auth/ToS classifiers.
                    r = dict(r, ok=False, timeout=False, raw="", text=None,
                             detail=f"freeway: free reply not verified (SB-STATUS {flabel or 'missing'})")
            meta["attempts"].append({"backend": backend, "ok": r["ok"], "seconds": secs, "rc": r.get("rc"),
                                     "tokens": r.get("tokens"), "detail": (r.get("detail") or "")[:300],
                                     **({"model": free_pick, "freeway": True} if free_pick else {})})
            if free_pick and r["ok"]:
                meta["freeway_used"] = free_pick
            if r["ok"]:
                L.record(backend, "ok", meta["id"], seconds=secs, tokens=r.get("tokens"))
                L.clear(backend)
                meta["backend_used"] = backend; meta.pop("backend_now", None)
                text = r["text"]
                if rel.get("status_every_path") and (text or "").strip() and CP.parse(text)[0] is None:  # FX6
                    if backend == "script":
                        text = text.rstrip() + "\n\nSB-STATUS: COMPLETE — script exited 0 (worker-added line)"
                    elif backend == "groq" and (meta.get("model") or "").startswith("whisper"):
                        text = text.rstrip() + "\n\nSB-STATUS: COMPLETE — audio transcribed (worker-added line)"
                    elif getattr(self.adapters.get(backend), "kind", None) == "http" or backend == "groq":
                        text = text.rstrip() + f"\n\nSB-STATUS: PARTIAL — {backend} reply had no SB-STATUS line; text returned unverified (worker-added line)"
                status = st.verified_status(meta, text)
                return st._finish(meta, status, text)
            if st.read(meta["id"]).get("cancel_requested"):
                L.record(backend, "fail", meta["id"], seconds=secs, detail="cancelled")
                st._finish(meta, "cancelled", "Cancelled during run."); return "cancelled"
            text = (r.get("detail") or "") + "\n" + (r.get("raw") or "")
            if r.get("timeout"):
                kind = "timeout"
                stalled = stalled or bool(r.get("stalled"))
                why = rel.get("salvage_stalls") and delivery.salvage(Path(st.jdir(meta["id"])) / "work", meta)
                retry_reason = "timeout"
            else:
                kind = classify_failure(text, r.get("detail") or "")
                retry_reason = None
                if rel.get("max_turns_fallback", True) and B.hit_turn_limit(r.get("detail")):
                    retry_reason = "error_max_turns"
                elif crashed or (r.get("rc") or 0) < 0:
                    retry_reason = "crash"
                why = (retry_reason == "error_max_turns" and rel.get("salvage_stalls")
                       and delivery.salvage(Path(st.jdir(meta["id"])) / "work", meta))
            if why:
                L.record(backend, kind if kind != "error" else "fail", meta["id"], seconds=secs,
                         detail=(r.get("detail") or "")[:300])
                meta["backend_used"] = backend; meta.pop("backend_now", None)
                meta["sb_status"] = {"label": "PARTIAL", "reason": why, "category": "timeout_steplimit"}
                return st._finish(meta, "blocked", f"{backend} {(r.get('detail') or 'timed out').strip()[:200]}; declared "
                                  f"outputs verified against {delivery.MANIFEST}.\n\nSB-STATUS: PARTIAL — {why}")
            if (retry_reason and rel.get("pinned_fallback") and meta.get("backend") == backend
                    and not meta.get("no_fallback") and not meta.get("failover") and meta["kind"] != "security"
                    and backend not in NO_PINNED_FALLBACK):
                if backend in PINNED_RETRY_ORDER:
                    candidates = (route(dict(meta, backend=b), pol, L)[0] for b in PINNED_RETRY_ORDER[backend])
                else:
                    candidates = route(dict(meta, backend=None), pol, L, allowed=LOCAL_SUBSCRIPTIONS - {backend})
                alts = [b for b, skip_reason in candidates if not skip_reason]
                with self.lock:  # fix 3: prefer a retry backend that is free now
                    alt = next((b for b in alts if self._slot(b)), alts[0] if alts else None)
                if alt:
                    todo.append((alt, None))
                    meta["plan"]["pinned_fallback"] = alt
                    failover = {"from": backend, "to": alt, "reason": retry_reason}
            if kind == "quota":
                until = parse_reset(text) or time.time() + 60 * pol["default_cooldown_minutes"].get(backend, 300)
                L.block(backend, until, r.get("detail") or "quota/rate limit", "quota")
            elif kind == "auth":
                L.block(backend, time.time() + 60 * pol.get("auth_cooldown_minutes", 360), "not signed in / auth error", "auth")
            elif kind == "disabled":  # ToS/eligibility: down everywhere until an owner runs `sb unblock`
                from .probe import DISABLED_FOR_S
                if not (L.blocked(backend) or {}).get("kind") == "disabled":
                    L.block(backend, time.time() + DISABLED_FOR_S, (r.get("detail") or text)[:300], "disabled")
                    DL.alert(self.root, "DISABLED", meta["id"], f"backend {backend} returned a ToS/eligibility error; routing to it stopped")
            L.record(backend, kind if kind != "error" else "fail", meta["id"], seconds=secs, tokens=r.get("tokens"),
                     detail=(r.get("detail") or "")[:300])
            failures.append(f"- {backend}{' ' + free_pick if free_pick else ''}: {kind} after {secs}s ({(r.get('detail') or '').strip()[:200]})")
            if free_pick:  # Freeway: next free pick (within max_free_attempts), then the normal route
                if free_tries >= int(fw_cfg["max_free_attempts"]):
                    todo = [e for e in todo if e[0] not in fw_models]
                elif fw_models.get(backend):
                    todo.insert(sum(1 for b, _ in todo if b in fw_models), (backend, None))
            spread = rel.get("max_turns_fallback", True)
            wait_s = max(0, float(sw.get("after_failure_max_s", 0))) if spread else 0
            meta.pop("attempt_started", None)
            st.write(meta)
        if stalled:  # L-0050: a stall with no backend left to fall through to must not end quietly
            DL.alert(self.root, "STALLED", meta["id"], f"{meta.get('label') or meta.get('kind')}: backend stalled and no "
                     "fallback succeeded:\n" + "\n".join(failures)[:400])
        text = "All backends failed or were unavailable:\n" + "\n".join(failures)
        attempted = [line for line in failures if ": skipped (" not in line]
        details = "; ".join(line.removeprefix("- ") for line in (attempted or failures))
        reason = "all backends failed or were unavailable"
        if details:
            reason += ": " + details
        reason = " ".join(JS.redact(reason).split())[:300]
        st._finish(meta, "failed", text + "\n\nSB-STATUS: FAILED — " + reason)
        return "failed"

    def log(self, msg):
        """Append to logs/worker.log (exceptions and stack dumps; never secrets)."""
        try:
            os.makedirs(os.path.dirname(self.logf), exist_ok=True)
            with open(self.logf, "a") as f:
                f.write(f"{dt.datetime.now().isoformat(timespec='seconds')} [pid {os.getpid()}] {JS.redact(msg).rstrip()}\n")
        except OSError:
            pass

    def _run_thread(self, meta):
        try:
            self.execute(meta)
        except Exception:
            tb = traceback.format_exc()
            self.log(f"job {meta['id']} crashed:\n{tb}")
            try:
                self.store._finish(meta, "failed", "Worker error:\n" + tb)
            except Exception:
                self.log(f"job {meta['id']}: could not mark failed:\n{traceback.format_exc()}")
        finally:
            try:  # fix 7 pilot: post-job Hindsight retain (best effort; never fails the job)
                from . import hindsight as HS
                HS.retain_for_job(self.store, meta["id"], self.policy)
            except Exception:
                self.log(f"job {meta['id']}: hindsight retain hook failed:\n{traceback.format_exc()}")
            with self.lock:
                self.running.discard(meta["id"])

    def _deadline_check(self):
        try:
            DL.check(self.store, self.policy)
        except Exception:
            self.log("deadline check failed:\n" + traceback.format_exc())

    def tick(self):
        HB.write(self.hb)
        # Agent-job deadlines (auto-chase once, then fail + alert). DL.check can send over the network, so it runs in
        # its own thread: a slow send must never stall the heartbeat and get the worker killed.
        dl = getattr(self, "_dl_thread", None)
        if time.time() - getattr(self, "_dl_last", 0) > 300 and not (dl and dl.is_alive()):
            self._dl_last = time.time()
            self._dl_thread = threading.Thread(target=self._deadline_check, name="deadline-check", daemon=True)
            self._dl_thread.start()
        started = {}  # fixed backend -> jobs started this tick (their threads may not have taken busy[] yet)
        with self.lock:
            busy_at_tick = dict(self.busy)
        queued = sorted(self.store.list("queued"),  # fix 4: higher priority first, then oldest first
                        key=lambda m: (-job_priority(m, self.policy), m.get("created", 0), m["id"]))
        now = time.time()
        for m in queued:
            if ready_at(m, self.policy) > now:
                continue
            fixed = m.get("backend") if not m.get("fanout") else None
            with self.lock:
                if len(self.running) >= self.policy.get("concurrency", 2) or m["id"] in self.running:
                    continue
                if fixed:  # T-1045: a job pinned to a busy backend stays queued instead of holding a global slot
                    lim = self.policy.get("backend_concurrency", {}).get(fixed, 1)
                    if not self._slot(fixed) or busy_at_tick.get(fixed, 0) + started.get(fixed, 0) >= lim:
                        continue
                    started[fixed] = started.get(fixed, 0) + 1
                self.running.add(m["id"])
            m["status"] = "running"; self.store.write(m)
            threading.Thread(target=self._run_thread, args=(m,), daemon=True).start()

    def _enable_faulthandler(self):
        """Fatal errors, and `kill -USR1 <worker>` (sent by the supervisor before a stale-heartbeat kill), dump every
        thread's stack to logs/worker.log."""
        os.makedirs(os.path.dirname(self.logf), exist_ok=True)
        self._fh = open(self.logf, "a", buffering=1)  # kept open for the life of the process
        faulthandler.enable(file=self._fh, all_threads=True)
        faulthandler.register(signal.SIGUSR1, file=self._fh, all_threads=True, chain=False)

    def loop(self, interval=2.0):
        self._enable_faulthandler()
        self.log("worker start")
        self.recover()
        while True:
            try:
                self.policy = load_policy(self.root)  # hot-reload policy edits
            except Exception:
                pass
            try:
                self.tick()
            except Exception:  # log and keep beating; a crash here would requeue every running job
                self.log("tick failed:\n" + traceback.format_exc())
            time.sleep(interval)
