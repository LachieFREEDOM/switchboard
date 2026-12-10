"""Backend adapters. Each adapter builds an argv (no shell) and parses output into RESULT text.
Subscription logins only: metered API-key env vars are stripped from every child process."""
import json, os, re, shutil, subprocess, sys, threading, time, signal, urllib.request, urllib.error, base64, tempfile
from . import job_secrets as JS
from . import providers as P
from .paths import default_root
from .fsutil import flocked, write_json_atomic

HOME = os.path.expanduser("~")
LOCAL_BIN = os.path.join(HOME, ".local", "bin")
SECRETS_FILE = os.environ.get("SB_SECRETS", os.path.join(default_root(), "secrets.env"))

# Variables never passed to children (metered keys + this host's own agent runtime vars).
STRIP_EXACT = {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
               "OPENROUTER_API_KEY", "CURSOR_API_KEY", "ANTHROPIC_AUTH_TOKEN", "BWS_ACCESS_TOKEN",
               "GROK_API_KEY"}
STRIP_SUBSTR = ("API_KEY", "SECRET", "PASSWORD", "TOKEN")
STRIP_PREFIX = ("CURSOR_", "__CURSOR")


def load_secrets(path=SECRETS_FILE):
    """KEY=VALUE file (chmod 600). Only CLAUDE_CODE_OAUTH_TOKEN and CURSOR_API_KEY are used."""
    out = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return out


def clean_env(extra=None):
    env = {}
    for k, v in os.environ.items():
        if k in STRIP_EXACT or k.startswith(STRIP_PREFIX) or any(s in k for s in STRIP_SUBSTR):
            continue
        env[k] = v
    env["PATH"] = f"{LOCAL_BIN}:{HOME}/.grok/bin:" + env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["NO_COLOR"] = "1"
    env["GEMINI_FORCE_FILE_STORAGE"] = "true"
    env["NO_OPEN_BROWSER"] = "1"
    if extra:
        env.update(extra)
    return env


def which(cmd):
    return shutil.which(cmd, path=f"{LOCAL_BIN}:{HOME}/.grok/bin:/usr/local/bin:/usr/bin:/bin")


STOP_FOOTER = """

---
Switchboard rules for this job (mandatory):
- Stop condition: when the task above is complete, or you are blocked, write your final answer as your last message and STOP. Do not start unrelated or open-ended work.
- Hard limits: about {minutes} minutes wall time and {turns} agent turns. Prefer the smallest change that satisfies the task.
- Prefer deterministic scripts/commands over model reasoning where a script does the job.
- Never use paid/metered API keys. Do not send messages, emails, or posts. Do not push to remotes unless the task explicitly says so.
- You have NO coordinating-agent connectors here (no Notion, Slack, Gmail, Calendar, Drive, X, task or handoff rows) and no access to their credentials. Never search for OAuth/token/credential files or login state. If the task asks for a connector write, put the exact content in your final answer under the heading "FOR PARENT: CONNECTOR WRITES" and stop; the parent writes it with its own connector.
"""

# Guard 9a (4 Dec 2026): blocking shell commands wasted 6.3 h of claude time in 14.6 d. These lines are appended only
# when policy.job_footer.long_process_guard / .batching are on (both default on; see policy.json).
GUARD_FOOTER = """- Never run servers in the foreground. Background long-running processes with a timeout and redirect their output, for example `timeout -k 5s 120s command >command.log 2>&1 &`.
- Never poll with a sleep longer than 60 s. Hand long waits back as BLOCKED/PARTIAL with what is done and what remains.
"""
BATCH_FOOTER = "- Batch independent reads/searches into one tool call.\n"
HINDSIGHT_MIDJOB_GUIDANCE = """- Hindsight (pilot): do NOT call Hindsight retain during this job. The switchboard retains a summary of RESULT.md after the job ends; mid-job retains only add model round trips.
"""


def job_footer(minutes, turns, policy=None):
    """STOP footer plus the policy-gated guard/batching lines (both default on when there is no policy)."""
    jf = (policy or {}).get("job_footer") or {}
    extra = ""
    if jf.get("long_process_guard", True):
        extra += GUARD_FOOTER
    if jf.get("batching", True):
        extra += BATCH_FOOTER
    return STOP_FOOTER.format(minutes=minutes, turns=turns) + extra


def hindsight_guidance(policy, backend, meta):
    """Footer line for routine codex jobs in the Hindsight retain-after-job pilot (empty otherwise)."""
    from . import hindsight
    if hindsight.endpoint(policy) and hindsight.in_scope(meta, policy, backend):
        return HINDSIGHT_MIDJOB_GUIDANCE
    return ""


def hit_turn_limit(detail):
    detail = (detail or "").lower()
    return "error_max_turns" in detail or "max turns reached" in detail
# RCA: grok spent its 40 turns hunting Notion/Claude credential files.
CONNECTOR_RE = re.compile(r"\b(notion|slack|gmail|google (calendar|drive)|handoffs?|connector)\b", re.I)


def needs_connector(prompt):
    """True when a prompt names a connector-only target that CLI backends cannot reach (preflight warning)."""
    return bool(CONNECTOR_RE.search(prompt or ""))


def wrap_prompt(prompt, minutes, turns, contract=False, policy=None):
    from .completion import CONTRACT_FOOTER
    return prompt.rstrip() + job_footer(minutes, turns, policy) + (CONTRACT_FOOTER if contract else "")


def add_dir_args(job):
    """--add-dir for each preflight writable root (meta.writable_roots, set at submit). 17 Nov 2026: codex
    workspace-write could only write the job dir, so publish jobs came back BLOCKED (f9e704)."""
    out = []
    for p in (job.get("writable_roots") or []) + ([job["delivery_workdir"]] if job.get("delivery_workdir") else []):
        if p != job.get("workdir") and os.path.isdir(p):
            out += ["--add-dir", p]
    return out


AUTH_CACHE_S = 600


def _probe(argv, env_extra=None, timeout=25):
    try:
        r = subprocess.run(argv, env=clean_env(env_extra), capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, cwd="/tmp")
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (subprocess.TimeoutExpired, OSError) as e:
        return -1, str(e)


# L-0050 (19 Nov 2026): job 610db0 ran opencode 73 min; its last step never returned and nothing failed it over.
# Stall watchdog: no new stdout/stderr bytes for policy.stall_watchdog.minutes -> kill the attempt's process tree.
# Backends that print nothing until they finish (json/text one-shot output, scripts, HTTP adapters) are skipped.
STALL_DEFAULT_MINUTES = 15
STALL_DEFAULT_SKIP = ["claude", "cursor_cli", "agy", "script", "studio_claude", "cursor_cloud", "groq"]


def stall_minutes(backend, policy):
    """Speed-up fix 3 (4 Dec 2026): stall_watchdog.cover_backends are watched even when listed in skip_backends
    (claude: Claude.argv switches to stream-json so every turn prints a line)."""
    sw = policy.get("stall_watchdog") or {}
    if backend in sw.get("skip_backends", STALL_DEFAULT_SKIP) and backend not in sw.get("cover_backends", []):
        return None
    return sw.get("minutes", STALL_DEFAULT_MINUTES) or None


def _descendants(pid):
    kids = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                kids.setdefault(int(open(f"/proc/{d}/stat").read().rsplit(")", 1)[1].split()[1]), []).append(int(d))
            except (OSError, ValueError, IndexError):
                pass
    out, todo = [], [pid]
    while todo:
        for c in kids.get(todo.pop(), []):
            out.append(c); todo.append(c)
    return out


def _alive(pid):
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def kill_tree(pid, grace=5.0):
    """SIGTERM then SIGKILL the attempt's process group and every descendant, including children that moved to their own
    group/session (dev servers). Descendants are snapshotted first: once the leader dies they reparent and can't be found."""
    seen = set(_descendants(pid))
    own = os.getpgrp()
    for sig in (signal.SIGTERM, signal.SIGKILL):
        seen |= set(_descendants(pid))
        groups = {pid}
        for c in seen:
            try:
                groups.add(os.getpgid(c))
            except OSError:
                pass
        for g in groups - {own}:
            try:
                os.killpg(g, sig)
            except (ProcessLookupError, PermissionError):
                pass
        for c in seen:
            try:
                os.kill(c, sig)
            except (ProcessLookupError, PermissionError):
                pass
        end = time.monotonic() + grace
        while sig == signal.SIGTERM and time.monotonic() < end and any(_alive(x) for x in seen | {pid}):
            time.sleep(0.1)



# Free-model guard: no free model is cleared for private data, whatever its provider says about retention.
# Every free-model job is explicit opt-in public text (--public-text). Secrets and private paths are refused even then.
FREE_BACKENDS = frozenset(("opencode", "groq"))
OPENCODE_DEFAULT_MODEL = "opencode/deepseek-v4.1-flash-free"
PRIVATE_PATH_WORDS = ("notion",)  # plus policy writable_roots.deny and free_models.private_paths


def _realpath(value):
    try:
        return os.path.realpath(os.path.expanduser(str(value)))
    except (OSError, ValueError):
        return str(value)


def is_private_path(path, policy=None):
    """True for a workdir/write-root that holds private data (policy deny lists, or a path naming a private store)."""
    if not path:
        return False
    real = _realpath(path).lower()
    pol = policy or {}
    prefixes = [_realpath(p).lower() for p in (pol.get("writable_roots") or {}).get("deny", [])]
    prefixes += [_realpath(p).lower() for p in (pol.get("free_models") or {}).get("private_paths", [])]
    for prefix in prefixes:
        if real == prefix or real.startswith(prefix.rstrip("/") + "/"):
            return True
    return any(word in real for word in PRIVATE_PATH_WORDS)


def free_model_refusal(job, policy, backend):
    """Reason a free-model job must be refused, or None. Free models are public-text only; private paths and
    injected secrets are never allowed, even with --public-text."""
    free = policy.get("free_models") or {}
    model = job.get("model") or (policy.get("models") or {}).get(backend)
    if backend == "opencode" and not model:
        model = OPENCODE_DEFAULT_MODEL
    if backend == "groq" and not model:
        model = (policy.get("groq") or {}).get("default_model")
    allowed = free.get(backend) or []
    if allowed and model not in allowed:
        return f"{backend} model {model} is not an allowlisted free model (policy free_models.{backend})"
    if job.get("secrets"):
        return "free models are public-text only; --secrets is not allowed"
    if not job.get("public_text"):
        return "free models are public-text only; pass --public-text to confirm the work is not private"
    for path in (job.get("workdir"), job.get("delivery_workdir"), job.get("apply_target"),
                 *(job.get("writable_roots") or [])):
        if is_private_path(path, policy):
            return f"free models cannot run on private path {path} (--public-text does not override this)"
    return None


class Adapter:
    """Base class for a provider (see sb/providers.py for the interface)."""
    name = "base"
    binary = None
    kind = "cli"  # "cli" | "http" | "cloud"
    pinned_only = False  # True: only runs when asked for with --backend; never in auto-routes or fallbacks
    remote = False  # True: runs off-host (no local files, no job secrets, no write delivery)
    auth_argv = None  # read-only status command (no model call)
    POLL_S = 1.0  # deadline/stall check interval in run()

    def auth_ok(self, out, rc):
        return rc == 0

    def signed_in(self, cache_path=None, now=None, force=False):
        """(bool, detail). Read-only login probe, cached for AUTH_CACHE_S. No inference. force=True (the capacity
        probe) skips the cache read but still refreshes the cache."""
        if not self.auth_argv:
            return True, "n/a"
        now = now or time.time(); cache = {}
        if cache_path and not force:
            try:
                cache = json.load(open(cache_path))
            except (OSError, json.JSONDecodeError):
                cache = {}
            c = cache.get(self.name)
            # 9 Nov 2026 RCA: a negative result must not outlive a fix. Ignore the cached entry when secrets.env (where a
            # CLAUDE_CODE_OAUTH_TOKEN is saved) changed after it was cached, and never trust a cached "not signed in" for
            # more than 60s (positive results keep the full AUTH_CACHE_S).
            try:
                sec_m = os.path.getmtime(SECRETS_FILE)
            except OSError:
                sec_m = 0
            ttl = AUTH_CACHE_S if (c or {}).get("ok") else 60
            if c and now - c["ts"] < ttl and c["ts"] >= sec_m:
                return c["ok"], c["detail"]
        if self.binary and not which(self.binary):
            return False, "not installed"
        rc, out = _probe([which(self.binary)] + self.auth_argv[1:], self.extra_env())
        ok = bool(self.auth_ok(out, rc))
        detail = " ".join(out.split())[:160]
        if cache_path:
            # Worker threads and CLI processes share this cache: lock, re-read, merge, write via a unique temp file.
            # The cache is an optimisation only, so a failed write must never crash the caller.
            try:
                with flocked(cache_path + ".lock"):
                    try:
                        cache = json.load(open(cache_path))
                    except (FileNotFoundError, json.JSONDecodeError):
                        cache = {}
                    cache[self.name] = {"ts": now, "ok": ok, "detail": detail}
                    write_json_atomic(cache_path, cache)
            except OSError:
                pass
        return ok, detail

    def available(self, job):
        """(ok, reason) static eligibility: installed + job compatible. Login is detected at run time."""
        if self.binary and not which(self.binary):
            return False, f"{self.binary} not installed"
        return True, ""

    def argv(self, job, wrapped_path, policy):
        raise NotImplementedError

    def stdin_text(self, job, wrapped):
        return None

    def extra_env(self):
        return {}

    def child_env(self):
        return clean_env(self.extra_env())

    def tool_env(self, policy):
        return {}

    def parse(self, job, stdout, stderr, outfile):
        """Return (result_text, tokens_or_None, error_or_None)."""
        text = stdout.strip()
        return (text, None, None) if text else (None, None, "empty output")

    def progress(self, key, chunk, state):
        """True when a pipe chunk counts as forward progress. Default: any byte on stdout/stderr.
        state is scratch owned by this attempt (never shared between concurrent jobs)."""
        return True

    def terminal_reason(self, stdout_text):
        """Fix 3 (4 Dec 2026): a streaming adapter can report a final failure before the process exits. Returning a
        reason makes run() kill the lingering process at once (CLIs that print error_max_turns then hang)."""
        return None

    def run(self, job, wrapped, wrapped_path, policy, timeout_s, logdir):
        argv = self.argv(job, wrapped_path, policy)
        out_p = os.path.join(logdir, f"{self.name}.stdout"); err_p = os.path.join(logdir, f"{self.name}.stderr")
        env = self.child_env()
        env.update(JS.child_env())  # scoped values are added only after stripping the worker environment
        env.update(self.tool_env(policy))
        stdin_text = self.stdin_text(job, wrapped)
        p = subprocess.Popen(argv, cwd=job["workdir"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL, start_new_session=True)
        with open(os.path.join(logdir, "current.pid"), "w") as pf:
            pf.write(str(p.pid))
        # Pipes are drained by threads and the deadline/stall checks poll here, so a grandchild that keeps a pipe open
        # (dev server) can never block the attempt past its deadline (L-0050).
        # 19 Nov 2026 (L-0050 recurrence, job fb7612): the box's CLOCK_REALTIME steps forward by tens of minutes
        # (verified: a worker with 3h42m of monotonic uptime had 8h26m of wall uptime, BOOTTIME == MONOTONIC so it was
        # not suspend). Monotonic-only timers therefore saw far less elapsed/silence than the wall-clock logs the
        # operator sees, so an 86-wall-minute opencode run never reached 15m or 60m of monotonic time. Track both
        # clocks and use the larger delta: wall time is the budget, monotonic is the fallback if wall steps backward.
        bufs = {"out": [], "err": []}; state = {}
        start_mono = time.monotonic(); start_wall = time.time()
        last = {"mono": start_mono, "wall": start_wall}
        max_turns_fallback = (policy.get("reliability") or {}).get("max_turns_fallback", True)

        def pump(f, key):
            for chunk in iter(lambda: os.read(f.fileno(), 65536), b""):
                bufs[key].append(chunk)
                if (key == "out" and max_turns_fallback and "early" not in state
                        and type(self).terminal_reason is not Adapter.terminal_reason):
                    lines, sep, state["terminal_pending"] = (state.get("terminal_pending", b"") + chunk).rpartition(b"\n")
                    if sep:
                        reason = self.terminal_reason(lines.decode("utf-8", "replace"))
                        if reason:
                            state["early"] = reason
                if self.progress(key, chunk, state):
                    last["mono"] = time.monotonic(); last["wall"] = time.time()

        def feed():
            try:
                p.stdin.write(stdin_text.encode()); p.stdin.close()
            except OSError:
                pass

        threads = [threading.Thread(target=pump, args=(p.stdout, "out"), daemon=True),
                   threading.Thread(target=pump, args=(p.stderr, "err"), daemon=True)]
        if stdin_text is not None:
            threads.append(threading.Thread(target=feed, daemon=True))
        for t in threads:
            t.start()
        stall_m = stall_minutes(self.name, policy)
        stop = None; stamped = 0
        stamp = os.path.join(logdir, "progress")
        while p.poll() is None:
            if last["wall"] - stamped >= 15:
                stamped = last["wall"]
                try:
                    if job.get("backend_now") == self.name and stall_m:
                        write_json_atomic(stamp, {"backend": self.name,
                                                 "attempt_started": job.get("attempt_started"),
                                                 "last_output": stamped, "minutes": stall_m})
                except OSError:
                    pass
            now_mono = time.monotonic(); now_wall = time.time()
            elapsed = max(now_mono - start_mono, now_wall - start_wall)
            silent = max(now_mono - last["mono"], now_wall - last["wall"])
            if state.get("early"):
                break
            if elapsed >= timeout_s:
                stop = f"timeout after {timeout_s}s"
            elif stall_m and silent >= stall_m * 60:
                stop = f"stalled: no output {stall_m:g}m"
            if stop:
                break
            time.sleep(self.POLL_S)
        if stop or state.get("early"):
            kill_tree(p.pid)
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        for t, f in zip(threads, (p.stdout, p.stderr)):
            t.join(timeout=5)
            if not t.is_alive():  # a pipe still held by an escaped grandchild is left to its daemon thread
                f.close()
        stdout = JS.redact(b"".join(bufs["out"]).decode(errors="replace"))
        stderr = JS.redact(b"".join(bufs["err"]).decode(errors="replace"))
        with open(out_p, "w") as so, open(err_p, "w") as se:
            so.write(stdout); se.write(stderr)
        outfile = os.path.join(logdir, f"{self.name}.last.md")
        if stop:
            return {"ok": False, "timeout": True, "stalled": stop.startswith("stalled"), "rc": None, "text": None,
                    "tokens": None, "detail": stop, "raw": stdout[-4000:] + stderr[-4000:]}
        text, tokens, err = self.parse(job, stdout, stderr, outfile)
        ok = p.returncode == 0 and text is not None and err is None and not state.get("early")
        return {"ok": ok, "timeout": False, "rc": p.returncode, "text": text, "tokens": tokens,
                "detail": state.get("early") or err or (f"exit {p.returncode}" if p.returncode else ""),
                "raw": (stdout[-6000:] + "\n" + stderr[-6000:])}


class Codex(Adapter):
    name = "codex"; binary = "codex"; auth_argv = ["codex", "login", "status"]
    add_dirs = True  # codex >=0.169 exec --add-dir: extra writable roots under workspace-write
    DEFAULT_SECURITY_MODEL = "gpt-daybreak-blue-latest"

    def auth_ok(self, out, rc):  # must be a ChatGPT subscription login, never an API key
        return rc == 0 and "chatgpt" in out.lower() and "api key" not in out.lower()

    def argv(self, job, wrapped_path, policy):
        logdir = job["logdir"]
        security = job["kind"] == "security"
        # workspace-write blocks all network by default (Codex sandbox_workspace_write.network_access=false),
        # which broke deploy/API jobs (deploy and API jobs). Jobs need network like the other backends.
        # Security jobs are read-only by default; set --model only when a non-default cyber model is wanted.
        a = [which("codex"), "exec", "--skip-git-repo-check", "-s",
             "read-only" if security else "workspace-write", "-C", job["workdir"]]
        if not security:
            a += ["-c", "sandbox_workspace_write.network_access=true"] + add_dir_args(job)
        a += ["--json"]
        if not JS.child_env():
            a += ["-o", os.path.join(logdir, "codex.last.md")]
        eff = policy["reasoning_effort"].get("codex")
        if eff:
            a += ["-c", f'model_reasoning_effort="{eff}"']
        if job["kind"] == "research":
            a += ["-c", "tools.web_search=true"]
        if security:
            # Codex >=0.169 forwards the cyber access program per turn (16 Nov 2026, T-1099).
            a += ["-m", job.get("model") or policy["models"].get("codex_security") or self.DEFAULT_SECURITY_MODEL,
                  "--cyber-access-program", policy.get("codex_cyber_access_program", "daybreak_blue"),
                  "-c", "tools.web_search=true"]
        elif policy["models"].get("codex"):
            a += ["-m", policy["models"]["codex"]]
        return a + ["-"]

    def stdin_text(self, job, wrapped):
        return wrapped

    def parse(self, job, stdout, stderr, outfile):
        tokens = 0
        final = None
        completed = False; transient = None
        for line in stdout.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            item = ev.get("item") or {}
            if ev.get("type") == "item.completed" and item.get("type") == "agent_message":
                final = item.get("text")
            u = ev.get("usage") or (ev.get("msg") or {}).get("usage") or {}
            if isinstance(u, dict):
                tokens += int(u.get("input_tokens", 0) or 0) + int(u.get("output_tokens", 0) or 0)
            if ev.get("type") == "turn.completed":
                completed = True
            if ev.get("type") in ("error", "turn.failed"):
                msg = json.dumps(ev)[:500]
                # 9 Nov 2026 RCA: "Reconnecting... n/5 (stream disconnected ... idle timeout waiting for websocket)" is a
                # transient the CLI retries itself; jobs 20261108-124851-5a0f9b and 20261109-123041-44edfd completed their
                # turn afterwards but were marked failed. Only a terminal error (or turn.failed) fails the job.
                if ev.get("type") == "error" and str(ev.get("message", "")).startswith("Reconnecting"):
                    transient = msg
                    continue
                return None, tokens or None, msg
        if transient and not completed:
            return None, tokens or None, transient
        if JS.child_env():
            text = JS.redact(final or "").strip()
            if text:
                with open(outfile, "w") as f:
                    f.write(text)
            return (text or None, tokens or None, None if text else "codex wrote no final message")
        try:
            text = open(outfile, errors="replace").read().strip()
        except FileNotFoundError:
            text = ""
        return (text, tokens or None, None) if text else (None, tokens or None, "codex wrote no final message")


class Claude(Adapter):
    name = "claude"; binary = "claude"; auth_argv = ["claude", "auth", "status"]
    add_dirs = True
    plan_in_status = True  # `claude auth status` JSON names the plan (subscriptionType) past the cached detail cut

    def auth_ok(self, out, rc):
        if load_secrets().get("CLAUDE_CODE_OAUTH_TOKEN"):
            return True
        try:
            d = json.loads(out[out.index("{"):])
        except ValueError:
            return False
        return d.get("loggedIn") is True and d.get("authMethod") not in ("api_key", "apiKey", "console")

    def extra_env(self):
        tok = load_secrets().get("CLAUDE_CODE_OAUTH_TOKEN")  # subscription token from `claude setup-token`
        return {"CLAUDE_CODE_OAUTH_TOKEN": tok} if tok else {}

    def tool_env(self, policy):
        footer = policy.get("job_footer") or {}
        cap = int(footer.get("claude_bash_timeout_ms", 0))
        if not footer.get("long_process_guard", True) or cap <= 0:
            return {}
        return {"BASH_DEFAULT_TIMEOUT_MS": str(cap), "BASH_MAX_TIMEOUT_MS": str(cap)}

    def argv(self, job, wrapped_path, policy):
        tools = "Read,Write,Edit,Glob,Grep,Bash"
        if job["kind"] == "research":
            tools += ",WebSearch,WebFetch"
        # Fix 3: under the stall watchdog, stream-json (needs --verbose) prints each turn; the last line is still the
        # same result object parse() reads. Not watched -> one-shot json as before.
        fmt = ["stream-json", "--verbose"] if stall_minutes(self.name, policy) else ["json"]
        a = [which("claude"), "-p", "--output-format", *fmt, "--permission-mode", "acceptEdits",
             "--max-turns", str(policy["max_turns"]), "--allowedTools", tools, "--add-dir", job["workdir"]] + add_dir_args(job)
        if policy["models"].get("claude"):
            a += ["--model", policy["models"]["claude"]]
        return a

    def stdin_text(self, job, wrapped):
        return wrapped

    def parse(self, job, stdout, stderr, outfile):
        try:
            d = json.loads(stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return None, None, (stdout + stderr)[-500:] or "no json output"
        u = d.get("usage") or {}
        tokens = sum(int(u.get(k, 0) or 0) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")) or None
        if d.get("subtype") == "error_max_turns":
            return None, tokens, "error_max_turns"
        if d.get("is_error") or d.get("subtype") not in (None, "success"):
            return None, tokens, str(d.get("result") or d.get("subtype"))[:500]
        return (d.get("result") or "").strip() or None, tokens, None

    def terminal_reason(self, stdout_text):
        """error_max_turns is final: fall back now instead of waiting out the process timeout (fix 3)."""
        for line in stdout_text.splitlines():
            try:
                d = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(d, dict) and d.get("subtype") == "error_max_turns":
                return "error_max_turns"
        return None


class Grok(Adapter):
    name = "grok"; binary = "grok"; auth_argv = ["grok", "models"]

    def signed_in(self, cache_path=None, now=None, force=False):
        # 9 Nov 2026 RCA: every ~6 h the first `grok models` after the access token lapses prints "You are not
        # authenticated" while it refreshes ~/.grok/auth.json; the next call is signed in. probe_history shows ~4
        # false "blocked" windows a day (up to ~10 min, jobs skipped grok). One immediate re-check absorbs it.
        ok, detail = Adapter.signed_in(self, cache_path, now, force)
        if not ok and "not authenticated" in (detail or "").lower():
            time.sleep(2)
            ok, detail = Adapter.signed_in(self, cache_path, now, True)
        return ok, detail

    def auth_ok(self, out, rc):
        return rc == 0 and "logged in" in out.lower() and "api key" not in out.lower()

    def argv(self, job, wrapped_path, policy):
        # 'auto' = Grok's classifier approves safe tool calls; 'acceptEdits' cancels writes when headless (tested 2026-10-12)
        a = [which("grok"), "--prompt-file", wrapped_path, "--output-format", "streaming-json", "--permission-mode", "auto",
             "--no-subagents", "--max-turns", str(policy["max_turns"]), "--cwd", job["workdir"]]
        eff = policy["reasoning_effort"].get("grok")
        if eff:
            a += ["--reasoning-effort", eff]
        if job["kind"] != "research":
            a += ["--disable-web-search"]
        if policy["models"].get("grok"):
            a += ["-m", policy["models"]["grok"]]
        return a

    def parse(self, job, stdout, stderr, outfile):
        segs, cur, end = [], [], None
        for line in stdout.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = ev.get("type")
            if t == "text":
                cur.append(ev.get("data") or "")
            elif t == "tool_call" and cur:
                segs.append("".join(cur)); cur = []
            elif t == "end":
                end = ev
        if cur:
            segs.append("".join(cur))
        tokens = int(((end or {}).get("usage") or {}).get("total_tokens") or 0) or None
        if not end:
            return None, tokens, "no end event: " + (stderr or stdout)[-300:]
        if end.get("stopReason") == "max_turns":
            return None, tokens, "max turns reached"
        if end.get("stopReason") not in ("end_turn", "max_tokens"):
            # 9 Nov 2026 RCA: grok reports hitting --max-turns as stopReason=cancelled + stderr "max turns reached",
            # and a headless auto-permission refusal as a cancelled tool call. Name the real cause in the detail.
            why = "max turns reached" if "max turns reached" in (stderr or "").lower() else (
                "tool call cancelled by auto-permission" if "User cancelled the execution for tool" in stdout[-20000:] else "")
            return None, tokens, f"grok stopReason={end.get('stopReason')}" + (f" ({why})" if why else "")
        text = (segs[-1] if segs else "").strip()
        return (text, tokens, None) if text else (None, tokens, "empty final message")


class CursorCLI(Adapter):
    name = "cursor_cli"; binary = "cursor-agent"; auth_argv = ["cursor-agent", "status"]

    def auth_ok(self, out, rc):
        o = out.lower()
        return rc == 0 and "not logged in" not in o and ("logged in" in o or "@" in o)

    def extra_env(self):
        # Uses the `cursor-agent login` session; API key deliberately not passed.
        # GIT_SSH_COMMAND=false: cursor-agent's plugin-marketplace git fetch over ssh hangs forever on this box
        # (no port-22 egress), which blocked every headless run (found 2026-10-12). Failing it fast fixes that.
        return {"GIT_SSH_COMMAND": "false", "GIT_TERMINAL_PROMPT": "0"}

    def argv(self, job, wrapped_path, policy):
        a = [which("cursor-agent"), "--print", "--output-format", "text", "--workspace", job["workdir"], "--trust",
             "--sandbox", "enabled"]
        m = policy["models"].get("cursor_cli")
        if m:
            a += ["--model", m]
        return a

    def stdin_text(self, job, wrapped):
        return wrapped


class Agy(Adapter):
    name = "agy"; binary = "agy"; auth_argv = ["agy", "models"]

    def auth_ok(self, out, rc):
        o = out.lower()
        return rc == 0 and "sign in" not in o and "authentication required" not in o

    def argv(self, job, wrapped_path, policy):
        a = [which("agy"), "--print=" + f"Read the file {wrapped_path} and carry out the task it describes. Follow its stop condition.",
             # headless agy soft-denies shell commands unless permissions are pre-approved (found 2026-10-12);
             # --sandbox keeps terminal restrictions on while --dangerously-skip-permissions stops the auto-deny.
             "--output-format", "text", "--mode", "accept-edits", "--sandbox", "--dangerously-skip-permissions",
             "--disable-slash-commands",
             "--add-dir", os.path.dirname(wrapped_path), "--log-file", os.path.join(job["logdir"], "agy.log")]
        eff = policy["reasoning_effort"].get("agy")
        if eff:
            a += ["--effort", eff]
        if policy["models"].get("agy"):
            a += ["--model", policy["models"]["agy"]]
        return a


class OpenCode(Adapter):
    """opencode CLI (sst/opencode), user-level install at ~/.opencode/bin. Default model is the free, keyless
    opencode/deepseek-v4.1-flash-free (OpenCode Zen). Model: per-job `sb submit --model`, else policy models.opencode,
    else DEFAULT_MODEL. No provider keys are passed (clean_env strips them). stdin must be /dev/null or `run` hangs."""
    name = "opencode"; binary = "opencode"; auth_argv = ["opencode", "models", "opencode"]
    DEFAULT_MODEL = "opencode/deepseek-v4.1-flash-free"
    # A JSON event of one of these kinds is real model/tool progress. Anything else on stdout (unknown/keepalive
    # events) and all stderr noise must not keep a stuck job alive (L-0050: watchdog is meant to catch a dead step).
    PROGRESS_TYPES = ("step_start", "step_finish", "tool_use", "text", "reasoning", "error")

    def auth_ok(self, out, rc):
        return rc == 0 and "opencode/" in out

    def progress(self, key, chunk, state):
        if key != "out":
            return False
        state["pend"] = state.get("pend", b"") + chunk
        active = False
        while b"\n" in state["pend"]:
            line, state["pend"] = state["pend"].split(b"\n", 1)
            try:
                ev = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(ev, dict) and ev.get("type") in self.PROGRESS_TYPES:
                active = True
        return active

    def model(self, job, policy):
        return job.get("model") or policy["models"].get("opencode") or self.DEFAULT_MODEL

    def argv(self, job, wrapped_path, policy):
        a = [which("opencode"), "run", "--format", "json", "--auto", "--dir", job["workdir"],
             "-m", self.model(job, policy), "--title", f"sb {job.get('id', '')}"]
        eff = policy["reasoning_effort"].get("opencode")
        if eff:
            a += ["--variant", eff]
        return a + [f"Read the file {wrapped_path} and carry out the task it describes. Follow its stop condition."]

    def parse(self, job, stdout, stderr, outfile):
        texts, tokens, err = [], 0, None
        for line in stdout.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            part = ev.get("part") or {}
            if ev.get("type") == "text" and part.get("text"):
                texts.append(part["text"])
            t = part.get("tokens") or {}
            if ev.get("type") == "step_finish" and isinstance(t, dict):
                tokens += int(t.get("input", 0) or 0) + int(t.get("output", 0) or 0)
            if ev.get("type") == "error":
                err = json.dumps(ev)[:500]
        text = (texts[-1] if texts else "").strip()
        if text:
            open(outfile, "w").write(text)
        if err and not text:
            return None, tokens or None, err
        return (text, tokens or None, None) if text else (None, tokens or None, "opencode wrote no text")

    def run(self, job, wrapped, wrapped_path, policy, timeout_s, logdir):
        reason = free_model_refusal(job, policy, "opencode")
        if reason:
            return {"ok": False, "timeout": False, "rc": None, "text": None, "tokens": None, "detail": reason, "raw": reason}
        return super().run(job, wrapped, wrapped_path, policy, timeout_s, logdir)


class Script(Adapter):
    """Deterministic, no-AI path for file jobs: runs the --cmd given at submit (bash -c) in workdir."""
    name = "script"; binary = None

    def available(self, job):
        return (True, "") if job.get("cmd") else (False, "no --cmd given")

    def argv(self, job, wrapped_path, policy):
        return ["bash", "-c", job["cmd"]]

    def parse(self, job, stdout, stderr, outfile):
        # 9 Nov 2026 RCA (job 20261109-100155-69f028): a script that redirects its output and exits 0 is a success,
        # not "empty output" (which wrongly fell through to an AI backend). Non-zero exit still fails in run().
        text = stdout.strip()
        from .completion import parse
        if parse(text)[0] is None:
            text = (text + "\n\n" if text else "") + "SB-STATUS: COMPLETE — script exited 0"
        return text, None, None


class CursorCloud(Adapter):
    """Cursor Cloud Agents API v1 (uses the Cursor plan via a user API key in secrets.env).
    Guards: non-Max model at normal effort only, explicit stop condition, wall-time + token caps, cancel on breach."""
    name = "cursor_cloud"; binary = None
    kind = "cloud"; remote = True
    API = "https://api.cursor.com"

    def __init__(self, opener=None):
        self._opener = opener  # injectable for tests

    def key(self):
        # Either source works: process environment (as seen by the worker) first, then secrets.env.
        return os.environ.get("CURSOR_API_KEY") or load_secrets().get("CURSOR_API_KEY")

    def available(self, job):
        if not job.get("repo"):
            return False, "no --repo URL (cloud agents need a git remote)"
        return True, ""  # launched by the coordinating agent with its built-in cloud-agent tool (no API key on the box)

    def signed_in(self, cache_path=None, now=None, force=False):
        return True, "via the coordinating agent"

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.API + path, data=data, method=method)
        r.add_header("Authorization", "Basic " + base64.b64encode((self.key() + ":").encode()).decode())
        r.add_header("Content-Type", "application/json")
        op = self._opener or urllib.request.urlopen
        try:
            with op(r, timeout=60) as resp:
                raw = resp.read().decode() or "{}"
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            return e.code, {"error": e.read().decode(errors="replace")[:1000]}

    @staticmethod
    def check_model(model, forbidden):
        mid = (model or {}).get("id", "")
        if re.search(r"\bmax\b|-max|max-", mid, re.I):
            raise ValueError(f"Max-mode model refused: {mid}")
        for p in (model or {}).get("params", []) or []:
            if str(p.get("value", "")).lower() in forbidden or str(p.get("id", "")).lower() == "max":
                raise ValueError(f"forbidden model param refused: {p}")

    def run(self, job, wrapped, wrapped_path, policy, timeout_s, logdir):
        cfg = policy["cursor_cloud"]
        model = cfg.get("model") or {"id": "composer-2"}
        self.check_model(model, set(policy["forbidden_effort_values"]))
        max_s = min(timeout_s, int(cfg.get("max_minutes", 45)) * 60)
        body = {"prompt": {"text": wrapped}, "model": model, "name": f"switchboard {job['id']}"[:100],
                "repos": [{"url": job["repo"], **({"startingRef": job["ref"]} if job.get("ref") else {})}],
                "autoCreatePR": bool(cfg.get("auto_create_pr", False)), "mode": "agent"}
        st, d = self._req("POST", "/v1/agents", body)
        log = open(os.path.join(logdir, "cursor_cloud.log"), "a")
        log.write(json.dumps({"create_status": st, "resp": d})[:4000] + "\n")
        if st >= 300:
            return {"ok": False, "timeout": False, "rc": st, "text": None, "tokens": None,
                    "detail": f"create HTTP {st}: {json.dumps(d)[:400]}", "raw": json.dumps(d)}
        aid = d["agent"]["id"]; rid = d["run"]["id"]; job["_cloud"] = {"agent": aid, "run": rid, "url": d["agent"].get("url")}
        t0 = time.time(); tokens = 0; run = {}
        while True:
            time.sleep(int(cfg.get("poll_seconds", 30)))
            st, run = self._req("GET", f"/v1/agents/{aid}/runs/{rid}")
            su, use = self._req("GET", f"/v1/agents/{aid}/usage?runId={rid}")
            if su < 300:
                tokens = int(((use.get("totalUsage") or {}).get("totalTokens")) or 0)
            log.write(json.dumps({"t": round(time.time() - t0), "status": run.get("status"), "tokens": tokens}) + "\n"); log.flush()
            status = run.get("status")
            if status in ("FINISHED", "ERROR", "CANCELLED", "EXPIRED"):
                break
            breach = None
            if time.time() - t0 > max_s:
                breach = f"wall-time cap {max_s}s"
            elif tokens > int(cfg.get("max_total_tokens", 25_000_000)):
                breach = f"token cap {cfg.get('max_total_tokens')} (used {tokens})"
            if breach:
                self._req("POST", f"/v1/agents/{aid}/runs/{rid}/cancel")
                return {"ok": False, "timeout": True, "rc": None, "text": None, "tokens": tokens,
                        "detail": f"cancelled: {breach}; agent {job['_cloud'].get('url')}", "raw": json.dumps(run)[:4000]}
        branches = (run.get("git") or {}).get("branches") or []
        text = (run.get("result") or "").strip()
        if branches:
            text += "\n\nBranches:\n" + "\n".join(f"- {b.get('repoUrl')} {b.get('branch','')} {b.get('prUrl','')}".rstrip() for b in branches)
        text += f"\n\nCursor agent: {job['_cloud'].get('url')}"
        ok = run.get("status") == "FINISHED"
        return {"ok": ok, "timeout": False, "rc": 0 if ok else 1, "text": text if ok else None, "tokens": tokens,
                "detail": "" if ok else f"run {run.get('status')}: {json.dumps(run)[:400]}", "raw": json.dumps(run)[:4000]}


class RateLimited(Exception):
    pass


class Groq(Adapter):
    """Groq free tier via its OpenAI-compatible API (policy groq.base_url). Explicit only: sb submit --backend groq
    [--model X]; never in auto-routes. GROQ_API_KEY is fetched from BSM at run time (tools/bsm_get.py under the BSM venv,
    BWS_ACCESS_TOKEN from the worker env, ), held in memory, and sent only in this
    adapter's own Authorization header. It is never written to disk, logs, job files, or child-process env.
    Single shot (no tools): the wrapped prompt goes in as one user message; the reply text is the result.
    whisper-* models: the prompt's first line is an audio file path (absolute or relative to workdir) -> transcription.
    Limiter: sliding window in state/groq_rate.json, policy groq.rate_limit (default 30/min, 1000/day)."""
    name = "groq"; binary = None
    kind = "http"; pinned_only = True; remote = True
    DEFAULT_MODEL = "openai/gpt-oss-120b"
    BSM_PY = os.environ.get("SB_BSM_PYTHON", sys.executable)
    BSM_GET = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "bsm_get.py")

    def __init__(self, opener=None, key_fn=None, state_dir=None):
        self._opener = opener; self._key_fn = key_fn; self._state_dir = state_dir

    def cfg(self, policy):
        return policy.get("groq") or {}

    def model(self, job, policy):
        return job.get("model") or policy["models"].get("groq") or self.cfg(policy).get("default_model") or self.DEFAULT_MODEL

    def available(self, job):
        if self._key_fn is None and "BWS_ACCESS_TOKEN" not in os.environ:
            return False, "BWS_ACCESS_TOKEN not in worker env (export it and run bin/sb-restart)"
        return True, ""

    def key(self, policy):
        if self._key_fn:
            return self._key_fn()
        c = self.cfg(policy)
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "BWS_ACCESS_TOKEN") if k in os.environ}
        r = subprocess.run([self.BSM_PY, self.BSM_GET, c["bsm_secret_id"], c.get("bsm_secret_key", "GROQ_API_KEY")],
                           env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        k = (r.stdout or "").strip()
        if r.returncode != 0 or not k:
            raise RuntimeError(f"BSM read of GROQ_API_KEY failed (rc {r.returncode})")
        return k

    def acquire(self, policy, now=None):
        """Record one request if under the free-tier limits, else raise RateLimited."""
        lim = self.cfg(policy).get("rate_limit") or {}
        per_min, per_day = int(lim.get("per_minute", 30)), int(lim.get("per_day", 1000))
        d = self._state_dir or os.path.join(default_root(), "state")
        os.makedirs(d, exist_ok=True); path = os.path.join(d, "groq_rate.json"); now = now or time.time()
        import fcntl
        with open(path + ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                ts = [t for t in json.load(open(path)) if now - t < 86400]
            except (FileNotFoundError, ValueError):
                ts = []
            if len([t for t in ts if now - t < 60]) >= per_min:
                raise RateLimited(f"groq limiter: {per_min} requests/min reached (rate limit)")
            if len(ts) >= per_day:
                raise RateLimited(f"groq limiter: {per_day} requests/day reached (rate limit)")
            ts.append(now); write_json_atomic(path, ts)

    def _post(self, url, key, data, ctype, timeout):
        r = urllib.request.Request(url, data=data, method="POST")
        r.add_header("Authorization", "Bearer " + key); r.add_header("Content-Type", ctype)
        r.add_header("User-Agent", "switchboard-groq")
        op = self._opener or urllib.request.urlopen
        try:
            with op(r, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, {"error": e.read().decode(errors="replace")[:1000]}

    def run(self, job, wrapped, wrapped_path, policy, timeout_s, logdir):
        c = self.cfg(policy); base = c.get("base_url", "https://api.groq.com/openai/v1").rstrip("/")
        model = self.model(job, policy)
        allowed = set((policy.get("free_models") or {}).get("groq", []))
        fail = lambda d, rc=None: {"ok": False, "timeout": False, "rc": rc, "text": None, "tokens": None, "detail": d, "raw": d}
        reason = free_model_refusal(job, policy, "groq")
        if reason:
            return fail(reason)
        if allowed and model not in allowed:
            return fail(f"groq model {model} not in policy free_models.groq")
        try:
            self.acquire(policy)
            key = self.key(policy)
        except (RateLimited, RuntimeError, KeyError, OSError, subprocess.TimeoutExpired) as e:
            return fail(str(e))
        t = min(int(timeout_s), 600)
        if model.startswith("whisper"):
            ap = wrapped.strip().splitlines()[0].strip()
            ap = ap if os.path.isabs(ap) else os.path.join(job["workdir"], ap)
            if not os.path.isfile(ap):
                return fail(f"whisper: first prompt line must be an audio file path; not found: {ap}")
            if is_private_path(ap, policy):
                return fail(f"free models cannot run on private path {ap} (--public-text does not override this)")
            bnd = "sb" + os.urandom(8).hex()
            parts = [f'--{bnd}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'.encode(),
                     f'--{bnd}\r\nContent-Disposition: form-data; name="response_format"\r\n\r\njson\r\n'.encode(),
                     f'--{bnd}\r\nContent-Disposition: form-data; name="file"; filename="{os.path.basename(ap)}"\r\n'
                     f'Content-Type: application/octet-stream\r\n\r\n'.encode() + open(ap, "rb").read() + b"\r\n",
                     f"--{bnd}--\r\n".encode()]
            st, d = self._post(base + "/audio/transcriptions", key, b"".join(parts), f"multipart/form-data; boundary={bnd}", t)
            text = (d.get("text") or "").strip() if st < 300 else None; tokens = None
        else:
            body = {"model": model, "messages": [{"role": "user", "content": wrapped}]}
            st, d = self._post(base + "/chat/completions", key, json.dumps(body).encode(), "application/json", t)
            text = None; tokens = None
            if st < 300:
                text = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                tokens = int((d.get("usage") or {}).get("total_tokens") or 0) or None
        del key
        safe = json.dumps({"status": st, "model": model, "resp": d})[:4000]
        open(os.path.join(logdir, "groq.log"), "a").write(safe + "\n")
        if text:
            if model.startswith("whisper"):
                # The transcription API returns transcript data, not an agent verdict.
                text += "\n\nSB-STATUS: COMPLETE — audio transcribed"
            open(os.path.join(logdir, "groq.last.md"), "w").write(text)
            return {"ok": True, "timeout": False, "rc": 0, "text": text, "tokens": tokens, "detail": "", "raw": safe}
        return fail(f"groq HTTP {st}: {json.dumps(d)[:400]}" if st >= 300 else "groq returned empty text", st)


ADAPTERS = P.REGISTRY  # the one provider registry; a dict, so ADAPTERS[name] / .get / .items keep working
for _a in (CursorCloud(), Codex(), Claude(), Grok(), CursorCLI(), Agy(), OpenCode(), Script(), Groq()):
    ADAPTERS.register(_a)
BUILTIN = frozenset(ADAPTERS)


def register_configured(policy):
    """Register the generic HTTP providers declared in policy["providers"] (see sb/http_provider.py). Built-in names
    cannot be replaced. Safe to call repeatedly (a configured provider is replaced by its latest definition)."""
    cfg = (policy or {}).get("providers") or {}
    if not cfg:
        return []
    from .http_provider import OpenAICompatible
    out = []
    for name, c in cfg.items():
        if name.startswith("_"):
            continue  # "_comment" and similar
        if name in BUILTIN:
            raise ValueError(f"providers.{name}: name is a built-in backend")
        ADAPTERS.register(OpenAICompatible.from_config(name, c), replace=True); out.append(name)
    return out


# Imported after Adapter/Claude definitions to avoid a circular initialization.
from .studio import Studio
ADAPTERS.update({name: Studio(name) for name in ("studio_claude", "studio_codex")})
