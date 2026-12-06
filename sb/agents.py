"""Agent backends driven by agents.json bridge specs (no per-agent code):
  peer_webhook   -> a pinned consumer script that POSTs a signed envelope to a peer agent's webhook
  relay_callback -> a pinned consumer script that posts an envelope to a relay agent's callback endpoint
The consumers are NOT part of this repo: point SB_PEER_DIR / SB_RELAY_DIR at your own, and pin their SHA-256 with
SB_PEER_SHA256 / SB_RELAY_SHA256. Without a pin the bridge refuses to validate or send (fail closed).
The switchboard writes a mode-600 agent-message/1 envelope, validates it with the pinned consumer's own parser, and
(if agents.send_enabled) runs the consumer. Credentials: the consumer reads BWS_ACCESS_TOKEN from its environment; the
switchboard never reads, stores or logs its value, it only passes the variable through. The coordinating agent receives
the reply and runs `sb complete ID --result-file F`."""
import datetime as dt, importlib.util, json, os, re, subprocess, sys, uuid

PEER_DIR = os.path.expanduser(os.environ.get("SB_PEER_DIR", "~/.local/share/sb-peer-consumer"))
RELAY_DIR = os.path.expanduser(os.environ.get("SB_RELAY_DIR", "~/.local/share/sb-relay-consumer"))
PEER_CONSUMER = os.path.join(PEER_DIR, "peer_webhook_consume.py")
RELAY_CONSUMER = os.path.join(RELAY_DIR, "relay_consume.py")
PEER_SHA256 = os.environ.get("SB_PEER_SHA256", "")
RELAY_SHA256 = os.environ.get("SB_RELAY_SHA256", "")
PEER_PY = os.environ.get("SB_BSM_PYTHON", sys.executable)
RELAY_PY = os.environ.get("SB_RELAY_PYTHON", sys.executable)
MAX_BODY = 60000
MIN_TASK_CHARS = 20   # refuse to send a near-empty task (e.g. a stray test prompt)
MAX_ENVELOPE_BYTES = 64 * 1024
SENDABLE = ("peer_webhook", "relay_callback")
# Agent / bridge capacity signals (429/503, throttling, overloaded) -> ledger block for that agent
CAPACITY_RE = re.compile(r"ThrottlingException|ServiceUnavailable|ModelNotReady|capacity|overloaded|throttl|too many requests|"
                         r"\b(?:429|503|529)\b", re.I)
PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "USER", "LOGNAME", "BWS_ACCESS_TOKEN")


def sha256(path):
    import hashlib
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def load_agents(root):
    from .paths import config_file
    path = config_file(root, "agents")
    with open(path) as f:
        return {a["name"]: a for a in json.load(f)["agents"]}


def recipient(spec):
    return spec["bridge"].get("peer") if spec["bridge"]["kind"] == "peer_webhook" else "relay"


def build_envelope(spec, job_id, prompt, minutes, etype=None, text=None):
    """Job envelope (body = JSON switchboard_job) or, with text=..., a plain message (e.g. an fyi ping)."""
    b = spec["bridge"]
    if text is not None:
        body = text
    else:
        target = b.get("target_agent") or spec["name"]
        body = json.dumps({"kind": "switchboard_job", "version": 1, "job_id": job_id, "target_agent": target,
                           "task": prompt, "limits": {"minutes": minutes},
                           "stop_condition": "Do the task, then send ONE result envelope (reply_to = this message_id, body.job_id = job_id) and stop. "
                                             "The envelope summary itself must end with your exact SB-STATUS line (as in the full RESULT.md), "
                                             "plus the full RESULT.md path, byte size and sha256.",
                           "rules": "Subscriptions only; no metered APIs. No sends/posts/purchases beyond the reply. Keep body free of secrets."},
                          ensure_ascii=False)
    return {"schema": "agent-message/1", "message_id": str(uuid.uuid4()), "reply_to": None,
            "sender": "coordinator", "recipient": recipient(spec), "type": etype or b.get("task_type", "question"),
            "sent_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "body": body}


def write_envelope(env, path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(env, f, indent=1)
    os.chmod(path, 0o600)


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def validate(spec, env_path):
    """Validate with the pinned consumer's own load_envelope (no secrets, no network). Returns (ok, detail)."""
    from pathlib import Path
    kind = spec["bridge"]["kind"]
    try:
        if kind == "peer_webhook":
            if not PEER_SHA256 or sha256(PEER_CONSUMER) != PEER_SHA256:
                return False, "peer consumer hash mismatch (not pinned)"
            m = _load(PEER_CONSUMER, "peer_consumer"); m.load_envelope(Path(env_path), m.PEER_ROUTES[spec["bridge"]["peer"]])
        elif kind == "relay_callback":
            if not RELAY_SHA256 or sha256(RELAY_CONSUMER) != RELAY_SHA256:
                return False, "RELAY consumer hash mismatch (not pinned)"
            m = _load(RELAY_CONSUMER, "relay_consumer"); m.load_envelope(Path(env_path), "coordinator")
        else:
            return False, f"agent {spec['name']} is {spec.get('status')}: bridge not built ({spec['bridge'].get('needs', '')})"
        return True, "envelope valid per pinned consumer"
    except Exception as e:  # ConsumerError etc.
        return False, f"invalid: {e}"


def send_argv(spec, env_path, policy):
    b = spec["bridge"]
    if spec.get("status") != "live":
        return None
    if b["kind"] == "peer_webhook":
        return [PEER_PY, PEER_CONSUMER, "--peer", b["peer"], "--url-secret-id", b["url_secret_id"],
                "--platform-auth-secret-id", b["platform_auth_secret_id"], "--auth-proof-secret-id", b["auth_proof_secret_id"],
                "--body-file", env_path]
    if b["kind"] == "relay_callback":
        sid = b.get("secret_id") or (policy.get("agents") or {}).get("relay", {}).get("callback_secret_id")
        return [RELAY_PY, RELAY_CONSUMER, "--bot", "coordinator", "--secret-id", sid, "--body-file", env_path] if sid else None
    return None


def send(argv, timeout=120):
    """Run a consumer. Only BWS_ACCESS_TOKEN (by name) + basics pass through. Returns (rc, out_dict, err)."""
    env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
    if "BWS_ACCESS_TOKEN" not in env:
        return 2, {}, "BWS_ACCESS_TOKEN not in the worker environment: export it and run bin/sb-restart"
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        out = {}
    keep = ("http_status", "mode", "callback_egress", "message_id", "peer", "bot", "url_host", "url", "credential_echoed_in_response")
    return r.returncode, {k: out[k] for k in keep if k in out}, (r.stderr or "")[-400:]


def dispatch(job, spec, prompt, policy, minutes, send_ok=None, sender=None):
    """Build + validate; send if allowed. Returns {status: awaiting_dispatch|dispatched|failed, info, text, capacity}."""
    agent = spec["name"]; d = os.path.join(job["logdir"], "..", "outbox"); os.makedirs(d, exist_ok=True)
    env = build_envelope(spec, job["id"], prompt, minutes)
    path = os.path.abspath(os.path.join(d, "envelope.json")); write_envelope(env, path)
    ok, detail = validate(spec, path)
    task = (prompt or "").strip()
    size = len(json.dumps(env, ensure_ascii=False).encode("utf-8"))
    if ok and len(task) < MIN_TASK_CHARS:
        ok, detail = False, f"task text is only {len(task)} chars (< {MIN_TASK_CHARS}); refusing to send a near-empty job"
    elif ok and (len(task) > MAX_BODY - 2000 or size > MAX_ENVELOPE_BYTES - 1024):
        ok, detail = False, f"task too long for the bridge ({len(task)} chars, envelope {size} bytes); shorten it or point to a shared file"
    argv = send_argv(spec, path, policy)
    info = {"agent": agent, "message_id": env["message_id"], "envelope": path, "valid": ok, "validation": detail,
            "send_command": " ".join(argv) if argv else None, "send_result": None}
    if not ok:
        return {"status": "failed", "info": info, "text": f"Envelope for {agent} not sendable: {detail}", "capacity": False}
    allowed = (policy.get("agents") or {}).get("send_enabled") if send_ok is None else send_ok
    if not allowed or not argv:
        why = "agent sending disabled (agents.send_enabled=false)" if not allowed else "no send command (missing secret id)"
        return {"status": "awaiting_dispatch", "info": info, "capacity": False,
                "text": f"Envelope for {agent} built and validated, NOT sent ({why}).\nEnvelope: {path}\n"
                        f"Send after approval: sb dispatch {job['id']} --yes\nWhen the reply arrives: sb complete {job['id']} --result-file <file>"}
    rc, out, err = (sender or send)(argv)
    info["send_result"] = out
    st = int(out.get("http_status") or 0)
    if rc == 0 and 200 <= st < 300:
        return {"status": "dispatched", "info": info, "capacity": False,
                "text": f"Sent to {agent} (HTTP {st}, message_id {env['message_id']}). Waiting for the reply; "
                        f"finish with: sb complete {job['id']} --result-file <file>"}
    msg = f"Send to {agent} failed: rc={rc} http={st or '-'} {err}"
    return {"status": "failed", "info": info, "text": msg, "capacity": bool(CAPACITY_RE.search(f"{st} {err}"))}
