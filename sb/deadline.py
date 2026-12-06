"""Per-job deadline for AGENT jobs (RELAY). No AI. Added 2026-10-15 (RSI after job 64505680 went silent).
Rule: dispatched agent job past its deadline -> auto-chase ONCE (a plain message to the same agent, reply_to the
original envelope). If still no reply after the grace window -> mark the job failed and raise an alert.
Alerts go to state/alerts.log (human) and state/alerts.jsonl (machine-readable, one JSON object per line).
Deadline = meta.timeout_min or policy.agents.deadline_minutes[kind] or policy.timeouts_minutes[kind].
This is the ONLY stale-job check (2026-10-17: route_guard `stale` and the cli OVERDUE banner were removed). Jobs stuck in
awaiting_dispatch (waiting on a human approval) past their deadline get one OVERDUE alert; nothing is sent for them."""
import json, os, time, datetime as dt
from . import agents as AG

def _now_iso():
    return dt.datetime.now().isoformat(timespec="seconds")

def alert(root, level, job_id, msg, **extra):
    st = os.path.join(root, "state"); os.makedirs(st, exist_ok=True)
    rec = {"at": _now_iso(), "level": level, "job_id": job_id, "msg": msg, "acked": False, **extra}
    with open(os.path.join(st, "alerts.log"), "a") as f:
        f.write(f"{rec['at']} {level} job {job_id}: {msg}\n")
    with open(os.path.join(st, "alerts.jsonl"), "a") as f:
        f.write(json.dumps(rec) + "\n")
    return rec

def deadline_min(meta, policy):
    ag = (policy.get("agents") or {}).get("deadline_minutes") or {}
    return int(meta.get("timeout_min") or ag.get(meta.get("kind")) or policy["timeouts_minutes"].get(meta.get("kind"), 30))

def check(store, policy, now=None, sender=None, send_ok=None):
    """One pass. Returns list of actions. sender/send_ok injectable for tests."""
    now = now or time.time(); actions = []
    specs = AG.load_agents(store.root)
    for m in store.list("awaiting_dispatch"):
        lim = deadline_min(m, policy) * 60
        if not m.get("overdue_alerted") and now - m.get("created", now) > lim:
            m["overdue_alerted"] = now; store.write(m)
            alert(store.root, "OVERDUE", m["id"], f"{m.get('label')} ({m.get('agent_now')}) awaiting_dispatch "
                  f"{int((now - m['created']) / 60)} min > {lim // 60} min: dispatch, complete or cancel it")
            actions.append(("overdue", m["id"], ""))
    for m in store.list("dispatched"):
        name = m.get("agent_now") or (m.get("plan") or {}).get("agent", {}).get("name") or m.get("agent")
        spec = specs.get(name or "")
        if not spec:
            continue
        lim = deadline_min(m, policy) * 60
        sent_at = m.get("dispatched_at") or m.get("created", now)
        ch = m.get("chase")
        if not ch and now - sent_at > lim:
            orig = None
            try: orig = json.load(open(os.path.join(store.jdir(m["id"]), "outbox", "envelope.json")))["message_id"]
            except Exception: pass
            text = (f"Chase (automatic, once) for switchboard job {m['id']} ({m.get('label') or '-'}): no result after "
                    f"{int((now-sent_at)/60)} min (deadline {lim//60} min). Reply now with ONE result envelope "
                    f"(reply_to {orig}, body.job_id {m['id']}): the result, or status=failed with the reason "
                    f"(timeout, preflight FAIL, context overflow). If none arrives within {max(15, lim//120)} min the job is marked failed.")
            env = AG.build_envelope(spec, m["id"], "", 0, etype="question", text=text); env["reply_to"] = orig
            d = os.path.join(store.jdir(m["id"]), "outbox"); os.makedirs(d, exist_ok=True)
            p = os.path.join(d, "chase.json"); AG.write_envelope(env, p)
            allowed = (policy.get("agents") or {}).get("send_enabled") if send_ok is None else send_ok
            argv = AG.send_argv(spec, p, policy); res = "not sent (sending disabled or no send command)"
            if allowed and argv:
                rc, out, err = (sender or AG.send)(argv)
                res = f"rc={rc} http={out.get('http_status')} {err[-150:] if rc else ''}".strip()
            m["chase"] = {"at": now, "message_id": env["message_id"], "result": res}
            store.write(m)
            alert(store.root, "CHASE", m["id"], f"{m.get('label')} ({name}) past {lim//60}min deadline; auto-chased once: {res}")
            actions.append(("chase", m["id"], res))
        elif ch and now - ch["at"] > max(15 * 60, lim // 2):
            txt = (f"FAILED by switchboard deadline: no reply from {name} {int((now-sent_at)/60)} min after dispatch "
                   f"(deadline {lim//60} min, auto-chased at {dt.datetime.fromtimestamp(ch['at']).isoformat(timespec='minutes')}, "
                   f"chase {ch.get('result')}). Resubmit or chase by hand; a late reply can still be read in the inbox.")
            store.complete(m["id"], txt, status="failed")
            alert(store.root, "FAILED", m["id"], f"{m.get('label')} ({name}) marked failed after deadline + one chase")
            actions.append(("failed", m["id"], txt))
    return actions
