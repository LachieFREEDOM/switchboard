"""Hindsight retain-after-job pilot (approved 4 Dec 2026).

Fix 7: after a routine codex job finishes, retain a short summary of RESULT.md in Hindsight. This is a post-job hook:
the job has already written RESULT.md and its status is final, so a Hindsight outage must never fail the job. Every
attempt (success or failure) is appended to the job's logs/hindsight_retain.jsonl. Rollback: policy.hindsight_retain.pilot_enabled = false.
"""
import json
import os
import time
import urllib.request
from urllib.parse import quote
from . import job_secrets as JS

RETENTION_TAG = "switchboard-post-job"


def endpoint(policy):
    return (policy.get("hindsight_retain") or {}).get("unmetered_api")


def in_scope(meta, policy, backend):
    from .core import requested_priority
    cfg = policy.get("hindsight_retain") or {}
    return (cfg.get("pilot_enabled", False) and backend == "codex"
            and requested_priority(meta, policy) <= 0 and not meta.get("secrets")
            and not meta.get("fanout"))


def should_retain(meta, policy):
    backend = meta.get("backend_used") or meta.get("backend_now")
    return meta.get("status") in ("done", "blocked", "failed") and in_scope(meta, policy, backend)


def build_summary(meta, text, policy):
    """A compact, human-readable summary: identity + final SB-STATUS line + the head of RESULT.md."""
    cfg = policy.get("hindsight_retain") or {}
    limit = int(cfg.get("max_summary_chars", 1500))
    body = (text or "").strip()
    status_line = next((ln.strip() for ln in reversed(body.splitlines()) if "SB-STATUS" in ln), "")
    if len(body) > limit:
        body = body[:limit].rstrip() + "…"
    label = f", label {meta['label']}" if meta.get("label") else ""
    head = (f"Switchboard job {meta.get('id')} ({meta.get('kind')}{label}) ended {meta.get('status')} "
            f"on {meta.get('backend_used') or meta.get('backend_now')}.")
    return "\n".join(part for part in (head, status_line, body) if part)


def _post(url, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        receipt = json.load(response)
        if not receipt.get("success") or not receipt.get("operation_id"):
            raise ValueError("Hindsight did not accept the retain operation")
        return receipt["operation_id"]


def _log(logdir, record):
    try:
        os.makedirs(logdir, exist_ok=True)
        with open(os.path.join(logdir, "hindsight_retain.jsonl"), "a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def retain_result(meta, policy, root, logdir=None, sender=None):
    """Retain a RESULT.md summary. Never raises: any failure is logged and returns False."""
    jid = meta.get("id")
    logdir = logdir or os.path.join(root, "jobs", jid or "", "logs")
    try:
        if not should_retain(meta, policy):
            return False
        cfg = policy.get("hindsight_retain") or {}
        api = endpoint(policy)
        if not api:
            _log(logdir, {"at": time.time(), "job": jid, "ok": False,
                          "error": "no unmetered Hindsight endpoint configured"})
            return False
        result_path = os.path.join(root, "jobs", jid, "RESULT.md")
        with open(result_path, errors="replace") as f:
            text = f.read()
        summary = JS.redact(build_summary(meta, text, policy))
        bank = cfg.get("bank", "fleet")
        url = api.rstrip("/") + f"/v1/default/banks/{quote(bank, safe='')}/memories"
        backend = meta.get("backend_used") or meta.get("backend_now")
        body = {"async": True, "items": [{
            "content": summary,
            "context": f"switchboard post-job summary for {jid}",
            "document_id": f"sb-job-{jid}",
            "tags": [RETENTION_TAG, backend, str(meta.get("kind") or "")],
            "metadata": {"job": str(jid), "status": meta.get("status"), "backend": backend,
                         "kind": meta.get("kind") or "", "label": meta.get("label") or "", "bank": bank,
                         "result_path": result_path},
        }]}
        operation = (sender or _post)(url, body, float(cfg.get("timeout_s", 8)))
        _log(logdir, {"at": time.time(), "job": jid, "ok": True, "bank": bank,
                      "chars": len(summary), "state": "submitted", "operation_id": operation})
        return True
    except Exception as e:  # never let the post-job hook break _run_thread
        _log(logdir, {"at": time.time(), "job": jid, "ok": False,
                      "error": f"{type(e).__name__}: {str(e)[:300]}"})
        return False


def retain_for_job(store, jid, policy, sender=None):
    """Worker entry: read the final meta and retain (best effort)."""
    meta = store.read(jid)
    return retain_result(meta, policy, store.root, os.path.join(store.jdir(jid), "logs"), sender=sender)
