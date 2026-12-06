"""Inline-bypass job records: one source of truth for work the operator chose to run outside the queue.

When the operator says "don't use the switchboard" for one specific job, Coordinator runs it inline and writes the SAME records the
switchboard would: Store.submit() for the submission record (meta.json, prompt.md) and Store.complete() for RESULT.md,
the final SB-STATUS line, never_silent alerting and the lessons hook. This module adds NO record format of its own and
changes NO core code: it only makes the job be born as 'dispatched' with agent_now='inline' instead of 'queued', so the
worker never picks it up and the agent-deadline check (which only acts on registered agents) never chases or fails it.

  sb-inline start  --label L --prompt-file F|--prompt T [--submitter Coordinator] [--kind coding] [--dry-run]
  sb-inline finish JOB --status COMPLETE|PARTIAL|BLOCKED|FAILED --reason R [--evidence-file F]
"""
import argparse, json, os, sys
from .core import Store, KINDS, ROOT

LABELS = {"COMPLETE": "done", "PARTIAL": "blocked", "BLOCKED": "blocked", "FAILED": "failed"}


class InlineStore(Store):
    """Store whose submit() creates the job already in the 'dispatched' (inline) state, never 'queued'."""

    def write(self, meta):
        if meta.get("inline_bypass") and meta.get("status") == "queued":
            meta["status"] = "dispatched"
            meta["agent_now"] = "inline"
            meta["dispatched_at"] = meta.get("created")
        super().write(meta)


def start(label, prompt, submitter="Coordinator", kind="coding", root=None, dry_run=False):
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if not (prompt or "").strip():
        raise ValueError("empty prompt")
    if not (label or "").strip():
        raise ValueError("label is required")
    if dry_run:
        return {"dry_run": True, "would_write": {"kind": kind, "label": label, "submitter": submitter,
                                                 "status": "dispatched", "agent_now": "inline", "inline_bypass": True,
                                                 "prompt_chars": len(prompt)}}
    store = InlineStore(root)
    return store.submit(kind, prompt, submitter=submitter, label="[inline bypass] " + label,
                        extra={"inline_bypass": True, "bypass_by": "operator (explicit words)"})


def finish(jid, status, reason, evidence="", root=None):
    status = status.upper()
    if status not in LABELS:
        raise ValueError(f"status must be one of {sorted(LABELS)}")
    if not (reason or "").strip():
        raise ValueError("reason is required")
    store = InlineStore(root)
    meta = store.read(jid)
    if not meta.get("inline_bypass"):
        raise ValueError("not an inline-bypass job; use sb complete")
    text = "Inline bypass job (operator bypass; run inline, not through the queue)."
    if evidence:
        text += "\n\nVerification evidence:\n" + evidence.strip()
    text += f"\n\nSB-STATUS: {status} — {reason.strip()}\n"
    m = store.complete(jid, text, status=LABELS[status])
    return {"id": jid, "status": m["status"], "sb_status": m.get("sb_status")}


def main(argv=None):
    p = argparse.ArgumentParser(prog="sb-inline")
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("start")
    s.add_argument("--label", required=True); s.add_argument("--prompt"); s.add_argument("--prompt-file")
    s.add_argument("--submitter", default="Coordinator"); s.add_argument("--kind", default="coding")
    s.add_argument("--dry-run", action="store_true"); s.add_argument("--root", default=None)
    f = sp.add_parser("finish")
    f.add_argument("id"); f.add_argument("--status", required=True); f.add_argument("--reason", required=True)
    f.add_argument("--evidence-file"); f.add_argument("--root", default=None)
    a = p.parse_args(argv)
    try:
        if a.cmd == "start":
            prompt = a.prompt if a.prompt else (open(a.prompt_file).read() if a.prompt_file else "")
            print(json.dumps(start(a.label, prompt, a.submitter, a.kind, a.root, a.dry_run), indent=1)
                  if a.dry_run else start(a.label, prompt, a.submitter, a.kind, a.root))
        else:
            ev = open(a.evidence_file).read() if a.evidence_file else ""
            print(json.dumps(finish(a.id, a.status, a.reason, ev, a.root)))
    except (ValueError, OSError) as e:
        print(f"sb-inline: {e}", file=sys.stderr); return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
