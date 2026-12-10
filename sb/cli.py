"""sb: switchboard CLI. One command to submit, then come back later for the result.

`sb do` / `sb get` are the short forms. The older subcommands (submit, result, wait, dispatch,
complete, ping, capacity, health, registry, free-models) stay as aliases.
"""
import argparse, json, os, re, sys, time, datetime as dt, subprocess
from .core import Store, load_policy, route, ready_at, ROOT, KINDS, TERMINAL, EXTERNAL, PRIORITY
from . import capabilities as CAP
from pathlib import Path
from . import delivery
from . import agents as AG
from . import backends as B
from . import heartbeat as HB
from .classify import infer


def ensure_daemon():
    """Start the supervisor if it is not running (cheap; called on every sb invocation)."""
    ens = os.path.join(ROOT, "bin", "sb-ensure")
    if os.path.exists(ens) and not os.environ.get("SB_NO_ENSURE"):
        subprocess.run([ens], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def fmt_t(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M %Z") if ts else "-"


SUBMIT_DEDUPE_S = 600  # same submitter+prompt+workdir within 10 min returns the existing job id


def resolve_submitter(explicit):
    """--from, else SB_FROM, else FLEET_BOT, else 'unknown'. Returns (name, warned)."""
    if explicit and explicit.strip():
        return explicit.strip(), False
    for var in ("SB_FROM", "FLEET_BOT"):
        v = (os.environ.get(var) or "").strip()
        if v:
            return v, False
    return "unknown", True


def preflight_roots(st, a, prompt):
    """17 Nov 2026 RCA (f9e704): paths the job must write outside its own job dir. Off unless
    policy.reliability.preflight_writes. Script/agent/cloud jobs are not sandboxed CLI runs: skipped."""
    from . import completion as _C
    try:
        pol = load_policy(st.root)
        if not (pol.get("reliability") or {}).get("preflight_writes") or a.cmd or a.agent or a.backend == "cursor_cloud":
            return []
        return _C.writable_roots(prompt, a.workdir, os.path.join(st.root, "jobs"), pol)
    except Exception:
        return []


def _submit(a, st):
    pol = load_policy()
    a.submitter, unknown = resolve_submitter(getattr(a, "submitter", None))
    if a.model and (a.backend == "opencode"):
        fm_ok = set(pol.get("free_models", {}).get("opencode", []))
        if a.model not in fm_ok and not (a.model.startswith("opencode/") and (a.model.endswith("-free") or a.model == "opencode/big-pickle")):
            print(f"refused: opencode model {a.model} is not a free model (policy free_models.opencode)", file=sys.stderr); return 2
    if a.model and (a.backend == "groq"):
        if a.model not in set(pol.get("free_models", {}).get("groq", [])):
            print(f"refused: groq model {a.model} is not in policy free_models.groq", file=sys.stderr); return 2
    if a.backend in B.FREE_BACKENDS:
        probe = {"backend": a.backend, "model": a.model, "workdir": a.workdir,
                 "writable_roots": list(getattr(a, "write_roots", None) or []),
                 "secrets": getattr(a, "secrets", None), "public_text": getattr(a, "public_text", False)}
        reason = B.free_model_refusal(probe, pol, a.backend)
        if reason:
            print(f"refused: {reason}", file=sys.stderr); return 2
    if a.prompt_file:
        prompt = open(a.prompt_file).read()
    elif a.prompt is not None:
        prompt = a.prompt
    elif not sys.stdin.isatty():
        prompt = sys.stdin.read()
    else:
        prompt = ""

    def plan_fn(meta):  # runs before the job dir exists, so a planning error creates nothing
        pl = CAP.plan(meta, prompt, pol, st.ledger, route, ROOT)
        if meta.get("fanout"):
            from .fanout import select
            chosen = select(pl["order"], int(meta["fanout"]), st.ledger, pol)
            if len(chosen) < int(meta["fanout"]):
                raise ValueError(f"fanout: only {len(chosen)} research backend(s) have headroom, need {meta['fanout']}")
            meta["fanout_backends"] = chosen
            pl["reasons"] = [f"fanout {meta['fanout']} -> {', '.join(chosen)} "
                             f"(of {meta['fanout']} requested)"] + list(pl["reasons"])
        first = pl["agent"]["name"] if pl["agent"] else next((b for b, w in pl["order"] if not w), None)
        return {"primary": first, "agent": pl["agent"], "order": pl["order"], "reasons": pl["reasons"],
                "suggestions": pl["suggestions"], "injected": CAP.caps_block(pl["caps"].get(first)) if first else ""}
    t0 = time.time()
    extra = {}
    hid = (getattr(a, "handoff", None) or os.environ.get("HANDOFF_ID") or "").strip()
    if hid:
        if not re.fullmatch(r"H-\d{8}-[0-9a-f]{4}", hid):
            raise ValueError(f"--handoff/HANDOFF_ID must look like H-20261117-ab12, got {hid[:40]!r}")
        extra["handoff"] = hid  # stored in meta.json for external trackers; sb itself does nothing else with it
    pid = (getattr(a, "promise", None) or "").strip()
    if pid:
        extra["promise"] = pid  # FX7: an external watcher can close this promise when the job ends COMPLETE
    if getattr(a, "no_fallback", False):
        extra["no_fallback"] = True
    if getattr(a, "public_text", False):
        extra["public_text"] = True
    if getattr(a, "priority", None):
        extra["priority"] = a.priority  # fix 4: queue order (operator-facing work ahead of routine jobs)
    if getattr(a, "inferred", None):
        extra["inferred"] = a.inferred
    n = getattr(a, "fanout", None)
    if n:
        if n < 2:
            raise ValueError("--fanout N needs N >= 2")
        if a.kind != "research":
            raise ValueError("--fanout is only for research")
        if a.backend or a.agent:
            raise ValueError("--fanout chooses the backends; do not combine it with --backend or --agent")
        a.no_agents = True
        extra["fanout"] = n
        extra["fanout_merge"] = not getattr(a, "no_merge", False)
    explicit = getattr(a, "write_roots", None)
    roots = []
    if not a.cmd and (explicit or a.kind == "file"):
        if a.agent or a.studio or a.repo or a.backend in B.ADAPTERS.remote:
            raise ValueError("file delivery requires a local backend")
        a.no_agents = True
        roots = sorted({str(delivery.allowed_root(p, pol)) for p in (explicit or [])})
        extra.update(write_contract=True, writable_roots=roots, needs_apply=not roots)
        if a.workdir:
            original = delivery.allowed_root(a.workdir, pol)
            if not roots:
                extra["apply_target"] = str(original)
                a.workdir = None
            elif not any(original.is_relative_to(Path(p)) for p in roots):
                raise ValueError("--workdir must be inside a declared root")
    else:
        roots = preflight_roots(st, a, prompt)
        if roots:
            extra["writable_roots"] = roots
    jid = st.submit(a.kind, prompt, a.workdir, a.repo, a.ref, a.cmd, a.backend, a.timeout_min, a.studio, a.submitter, a.label,
                    agent=a.agent, no_agents=a.no_agents, model=a.model, plan_fn=plan_fn, dedupe_s=SUBMIT_DEDUPE_S,
                    extra=extra or None, secrets=getattr(a, "secrets", None))
    if unknown:
        print("submitter 'unknown': pass --from BOT (or set SB_FROM / FLEET_BOT)", file=sys.stderr)
    if not a.cmd and not a.agent and a.backend != "cursor_cloud":
        from . import backends as _B
        if _B.needs_connector(prompt):  # preflight: CLI backends have no Notion/Slack/Gmail connectors
            print("preflight WARNING: prompt names a connector target (Notion/Slack/Gmail/Calendar/Drive/Handoffs). "
                  "Switchboard CLI backends cannot reach connectors; the job will return the content under "
                  "'FOR PARENT: CONNECTOR WRITES' and the parent must do the write with its own connector.", file=sys.stderr)
    if roots:
        print("preflight: job writes outside its job dir: " + ", ".join(roots) + ". codex/claude get --add-dir for these; "
              "sandboxed backends without it (policy.reliability.sandboxed_backends) are skipped.", file=sys.stderr)
    if st.read(jid)["created"] < t0:
        print(f"duplicate submit: returning existing job {jid} (same submitter+prompt+workdir within "
              f"{SUBMIT_DEDUPE_S // 60} min)", file=sys.stderr)
    if a.json:
        print(json.dumps({"id": jid, "dir": st.jdir(jid)}))
    else:
        print(jid)
    return 0


def _read_prompt_args(a):
    if getattr(a, "prompt_file", None):
        return open(a.prompt_file).read()
    if getattr(a, "prompt", None) is not None:
        return a.prompt
    if getattr(a, "task", None):
        return a.task
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def _prepare_do(a):
    """Fill kind/cmd/backend from the deterministic rules. A free model is never set here."""
    prompt = _read_prompt_args(a)
    inf = infer(prompt, kind=a.kind, cmd=a.cmd, repo=a.repo, backend=a.backend)
    a.kind = inf["kind"]
    forced_backend = a.backend
    if not a.cmd and inf["cmd"]:
        a.cmd = inf["cmd"]
    if not a.backend and inf["backend"] and inf["backend"] not in B.FREE_BACKENDS:
        a.backend = inf["backend"]
    # Free models are explicit opt-in only: --backend opencode|groq --model <id> --public-text, or Freeway.
    # Fan-out picks its own backends.
    if getattr(a, "fanout", None) and not forced_backend:
        a.backend = None
    a.prompt = prompt
    a.prompt_file = None
    a.inferred = {"kind": inf["kind"], "reason": inf["reason"], "abstained": inf["abstained"] and not getattr(a, "fanout", None)}
    return a


def show_capacity(st, pol):
    s = st.ledger.summary(list(B.ADAPTERS))
    for b in B.ADAPTERS:
        o = s[b]; blk = o["blocked"]
        line = (f"{b:<13} today: {o['today_start']} started, {o['today_ok']} ok, {o['today_fail']} failed, "
                f"{round(o['today_seconds']/60,1)} min, {o['today_tokens']} tok | cap {pol['daily_job_caps'].get(b,'-')}/day")
        if blk:
            line += f" | BLOCKED ({blk['kind']}) until {fmt_t(blk['blocked_until'])}"
        print(line)


def show_health(st, pol):
    hb = os.path.join(ROOT, "state", "worker.heartbeat")
    age = HB.age(hb)
    print(f"worker: {'UP' if age is not None and age < 30 else 'DOWN'} (heartbeat {round(age,1) if age is not None else '-'}s ago)")
    for b, ad in B.ADAPTERS.items():
        inst = "n/a" if not ad.binary else (B.which(ad.binary) or "MISSING")
        if b.startswith("studio_"):
            from .studio import BINARIES
            inst = "Studio SSH " + BINARIES[b] + (" enabled" if pol.get("studio_runners", {}).get(b, {}).get("enabled") else " DISABLED (live login/smoke pending)")
        blk = st.ledger.blocked(b)
        print(f"{b:<13} {inst}{'  BLOCKED ' + blk['kind'] if blk else ''}")
    print("cursor_cloud: via the coordinator (built-in cloud-agent tool; no key on the box)")
    print("agent sending:", "ON" if (pol.get("agents") or {}).get("send_enabled") else "off")
    print("claude oauth token:", "set" if B.load_secrets().get("CLAUDE_CODE_OAUTH_TOKEN") else "not set (or use `claude auth login`)")
    print("bws token set in worker:", worker_bws_token())


def worker_bws_token():
    """yes/no from the live worker's /proc environ (name check only; value never read out). """
    try:
        pid = int(json.load(open(os.path.join(ROOT, "state", "supervisor_status.json")))["worker_pid"])
        with open(f"/proc/{pid}/environ", "rb") as f:
            env = f.read().split(b"\0")
    except (OSError, ValueError, KeyError, TypeError) as e:
        return f"no (worker environ unreadable: {type(e).__name__})"
    return "yes" if any(x.startswith(b"BWS_ACCESS_TOKEN=") and len(x) > 17 for x in env) else "no"


def show_freeway(pol, as_json=False):
    """`sb freeway`: shortlist file, age, and the per-kind picks the router would offer right now."""
    from freeway import router as FW
    cfg = FW.settings(pol)
    path = cfg["shortlist"] if os.path.isabs(cfg["shortlist"]) else os.path.join(ROOT, cfg["shortlist"])
    sl = FW.load_shortlist(path)
    age = FW.age_hours(sl)
    kinds = {k: FW.picks(sl, k, pol) for k in cfg["kinds"]}
    if as_json:
        print(json.dumps({"enabled": cfg["enabled"], "shortlist": path, "age_hours": age, "stale_hours": cfg["stale_hours"],
                          "ranked_at": (sl or {}).get("ranked_at"), "kinds": kinds}, indent=1)); return
    print(f"freeway routing: {'ON' if cfg['enabled'] else 'off'} (policy freeway.enabled)")
    print(f"shortlist: {path} " + ("MISSING" if sl is None else f"ranked {(sl or {}).get('ranked_at')} "
          f"({'?' if age is None else round(age, 1)} h old, stale after {cfg['stale_hours']} h)"))
    for k, res in kinds.items():
        line = ", ".join(f"{p['backend']} {p['model']} ({p['score']}, probe {p['probe_pass']})" for p in res["picks"]) or "none"
        print(f"  {k:<13} -> {line}")
        if not res["picks"]:
            for why in res["reasons"]:
                print(f"      {why}")
    print("rules: --public-text jobs only; never --secrets, private paths, pinned backend/model, agent/studio/script jobs.")


def show_registry(type_=None):
    for e in CAP.load_registry(ROOT):
        if type_ and e["type"] != type_:
            continue
        avail = e.get("status") or ("yes" if e.get("available") else "NO")
        print(f"{e['name']:<30} {e['type']:<8} {e['cost_class']:<12} {avail:<8} {e['when_to_use'][:70]}")


def show_free_models(refresh=False, as_json=False, list_all=False):
    d = os.path.join(ROOT, "state", "free_models")
    if refresh or not os.path.exists(os.path.join(d, "diff-latest.json")):
        subprocess.run([sys.executable, os.path.join(ROOT, "tools", "free_models_watch.py")], check=False)
    diff = json.load(open(os.path.join(d, "diff-latest.json"))); cur = json.load(open(os.path.join(d, "current.json")))
    pol = load_policy().get("free_models", {})
    if as_json:
        print(json.dumps({"diff": diff, "current": cur, "policy_free_models": pol, "dir": d}, indent=1)); return
    print(f"last run {diff['run_at']}  changed={diff['changed']}  (state: {d})")
    for k, v in diff["diff"].items():
        tag = " [keyless, sb-usable]" if v.get("keyless_switchboard_usable") else " [needs key]"
        print(f"  {k:<20} {v['count']:>3} free{tag}" + (f"  +{v['added']}" if v["added"] else "") + (f"  -{v['removed']}" if v["removed"] else ""))
        if list_all:
            print("      " + ", ".join(cur["sources"].get(k, [])))
    for k, e in diff.get("errors", {}).items():
        print(f"  {k}: ERROR {e}")
    print("policy free_models.opencode (sb --backend opencode --model X):")
    for m in pol.get("opencode", []):
        print(f"  {m}")
    print("policy free_models.groq (sb --backend groq --model X; ~30 req/min, 1000/day):")
    for m in pol.get("groq", []):
        print(f"  {m}")


def show_status_overview(st, pol):
    """`sb status` with no id: probe, capacity, health, free-models, registry. The old commands stay."""
    from . import probe as P
    print(P.fmt_table(P.load(ROOT)))
    print("\n# capacity")
    show_capacity(st, pol)
    print("\n# health")
    show_health(st, pol)
    print("\n# free-models")
    snap = os.path.join(ROOT, "state", "free_models", "diff-latest.json")
    if os.path.exists(snap):
        try:
            show_free_models()
        except (OSError, ValueError, KeyError) as e:
            print(f"free-models unavailable: {type(e).__name__}")
    else:
        print("no free-models snapshot (sb free-models --refresh)")
    print("\n# registry")
    show_registry()


def add_job_flags(p, kind_required):
    if kind_required:
        p.add_argument("--kind", required=True, choices=KINDS)
    else:
        p.add_argument("--kind", choices=KINDS)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--prompt-file"); g.add_argument("--prompt", help="inline prompt text")
    p.add_argument("--workdir", help="directory the agent works in (default: jobs/ID/work)")
    p.add_argument("--write-roots", nargs="+", metavar="DIR", help="declared writable roots for file/coding jobs")
    p.add_argument("--repo", help="git remote URL; enables Cursor cloud agent for coding")
    p.add_argument("--ref", help="branch/commit for --repo")
    p.add_argument("--public-text", action="store_true",
                   help="confirm the job holds no private data; required for every free-model job and for Freeway routing")
    p.add_argument("--secrets", help="comma-separated BSM key names from policy secrets.injectable")
    p.add_argument("--cmd", help="file jobs: deterministic shell command tried first (no AI)")
    p.add_argument("--backend", help="pin the first backend (pinned_fallback allows one retry on turn limit, timeout or crash)")
    p.add_argument("--no-fallback", action="store_true", help="with --backend: disable the subscription retry")
    p.add_argument("--promise", help="external promise id; closed with this job id as evidence when the job ends COMPLETE")
    p.add_argument("--timeout-min", type=int)
    p.add_argument("--model", help="model override for backends that support it (opencode: provider/model)")
    p.add_argument("--studio", action="store_true", help="job needs studio host: merit/capacity routing across RELAY and Studio subscription CLIs")
    p.add_argument("--agent", help="force an agent backend: a name from agents.json")
    p.add_argument("--no-agents", action="store_true", help="never auto-route to agents")
    p.add_argument("--from", dest="submitter", help="who submitted (bot name)")
    p.add_argument("--priority", choices=sorted(PRIORITY),
                   help="queue priority: high = on the operator's behalf (starts ahead of routine/background jobs)")
    p.add_argument("--label")
    p.add_argument("--handoff", help="external handoff id; default env HANDOFF_ID; stored in meta.json")
    p.add_argument("--json", action="store_true")
    p.add_argument("--fanout", type=int, help="research only: run on N backends with headroom, then merge")
    p.add_argument("--no-merge", action="store_true", help="fanout: concatenate only, skip the free-model merge pass")


def add_complete(p):
    p.add_argument("id"); p.add_argument("--result-file", required=True)
    p.add_argument("--status", default="done", choices=["done", "failed"])


def add_dispatch(p):
    p.add_argument("id"); p.add_argument("--yes", action="store_true")


def add_ping(p):
    p.add_argument("agent"); p.add_argument("--text", required=True)
    p.add_argument("--type", default="fyi"); p.add_argument("--yes", action="store_true")



def mark_picked_up(st, m, how):
    """FX1: first pickup of a finished job's result (sb result / sb ack). Later reads keep the first time."""
    m = st.read(m["id"])
    if not m.get("picked_up_at"):
        m["picked_up_at"] = time.time(); m["picked_up_by"] = how
        st.write(m)
    return m["picked_up_at"]

def main(argv=None):
    ap = argparse.ArgumentParser(prog="sb", description="Switchboard: hand heavy work to flat-rate subscription CLIs.")
    sp = ap.add_subparsers(dest="action", required=True)
    s = sp.add_parser("submit", help="queue a job, print its id, return immediately")
    add_job_flags(s, kind_required=True)
    d = sp.add_parser("do", help="infer the kind and queue a job (alias of submit with rules)")
    d.add_argument("task", nargs="?", help="task text; --prompt / --prompt-file override it")
    add_job_flags(d, kind_required=False)
    for name in ("status", "cancel", "wait"):
        x = sp.add_parser(name); x.add_argument("id", nargs="?" if name == "status" else None,
                                                help="job id (status with no id: probe, capacity, health, free-models, registry)")
        if name == "wait":
            x.add_argument("--timeout", type=int, default=600)
    for name, help_ in (("result", "print RESULT.md; --wait blocks first"), ("get", "alias of result")):
        x = sp.add_parser(name, help=help_)
        x.add_argument("id")
        x.add_argument("--wait", action="store_true")
        x.add_argument("--timeout", type=int, default=600)
    sp.add_parser("ack", help="mark a finished job's result as picked up").add_argument("id")
    sp.add_parser("list").add_argument("--status")
    apply = sp.add_parser("apply", help="verify and land a staged file delivery")
    apply.add_argument("id")
    apply.add_argument("--target", help="reviewed target root when no target was supplied at submit")
    sp.add_parser("roots", help="print the permitted --workdir/--write-root prefixes and denies (pick --workdir from these)")
    sp.add_parser("capacity", help="per-backend usage ledger and blocks (also part of `sb status`)")
    r = sp.add_parser("route", help="preview backend + skills/tools with reasons (no job created)")
    r.add_argument("--kind", required=True, choices=KINDS); r.add_argument("--prompt-file"); r.add_argument("--prompt")
    r.add_argument("--repo"); r.add_argument("--cmd"); r.add_argument("--studio", action="store_true"); r.add_argument("--agent")
    r.add_argument("--backend"); r.add_argument("--no-agents", action="store_true"); r.add_argument("--json", action="store_true")
    r.add_argument("--public-text", action="store_true", help="preview the Freeway free-model pick for a public-text job")
    r.add_argument("--workdir", help="working directory the job would use (private paths refuse free models)")
    fw = sp.add_parser("freeway", help="Freeway: current free-model shortlist per job kind, age, and routing flag")
    fw.add_argument("--json", action="store_true")
    add_complete(sp.add_parser("complete", help="finish an agent job with the reply"))
    vf = sp.add_parser("verify", help="owner verification: move an unverified job to its checked status (logged)")
    vf.add_argument("id"); vf.add_argument("--status", required=True, choices=sorted(Store.VERIFY_LABELS))
    vf.add_argument("--evidence", required=True, help="file holding the full result (COMPLETE needs its SB-STATUS line)")
    vf.add_argument("--by", required=True, help="bot or person doing the verification")
    add_dispatch(sp.add_parser("dispatch", help="send a built agent envelope (needs the operator's approval)"))
    sp.add_parser("registry", help="list the capability registry (also part of `sb status`)").add_argument("--type")
    add_ping(sp.add_parser("ping", help="send one plain message to an agent (dry run unless --yes)"))
    ag = sp.add_parser("agent", help="dispatch, complete, or ping (the old top-level commands stay)")
    asp = ag.add_subparsers(dest="agent_action", required=True)
    add_complete(asp.add_parser("complete"))
    add_dispatch(asp.add_parser("dispatch"))
    add_ping(asp.add_parser("ping"))
    u = sp.add_parser("unblock", help="clear a backend's quota/auth block"); u.add_argument("backend")
    sp.add_parser("health", help="service + backend install status (also part of `sb status`)")
    fm = sp.add_parser("free-models", help="free model watcher: latest diff + allowlist (also part of `sb status`)")
    fm.add_argument("--json", action="store_true"); fm.add_argument("--refresh", action="store_true", help="poll sources now")
    fm.add_argument("--all", action="store_true", help="list every free id per source")
    a = ap.parse_args(argv)
    if a.action == "agent":
        a.action = a.agent_action
    if a.action == "get":
        a.action = "result"
    if a.action == "roots":
        pol = load_policy(); cfg = pol.get("writable_roots") or {}
        for p_ in cfg.get("allowed_prefixes", [os.path.dirname(ROOT)]): print("allow (existing dir strictly under):", p_)
        for p_ in cfg.get("deny", []): print("deny:", p_)
        print("protected names:", ", ".join(sorted(delivery.PROTECTED)))
        return 0
    if a.action == "apply":
        try:
            st = Store()
            delivery.apply(st, a.id, load_policy(st.root), a.target)
            print(f"{a.id}: applied and verified")
            return 0
        except (ValueError, OSError, KeyError) as error:
            print(f"sb apply failed: {error}", file=sys.stderr)
            return 2
    ensure_daemon()
    st = Store()
    if a.action == "free-models":
        show_free_models(refresh=a.refresh, as_json=a.json, list_all=a.all); return 0
    if a.action == "do":
        try:
            _prepare_do(a)
            return _submit(a, st)
        except Exception as e:
            print(f"sb do failed: {type(e).__name__}: {' '.join(str(e).split())[:300]}", file=sys.stderr); return 2
    if a.action == "submit":
        try:
            return _submit(a, st)
        except Exception as e:  # never a traceback, never a half-made job (Store.submit cleans up after itself)
            print(f"sb submit failed: {type(e).__name__}: {' '.join(str(e).split())[:300]}", file=sys.stderr); return 2
    if a.action == "status" and not a.id:
        show_status_overview(st, load_policy()); return 0
    if a.action == "ack":
        try:
            m = st.read(a.id)
        except FileNotFoundError:
            print(f"no such job {a.id}", file=sys.stderr); return 2
        if m["status"] not in TERMINAL:
            print(f"not finished (status: {m['status']})", file=sys.stderr); return 3
        print(fmt_t(mark_picked_up(st, m, "ack"))); return 0
    if a.action in ("status", "result", "cancel", "wait"):
        try:
            m = st.read(a.id)
        except FileNotFoundError:
            print(f"no such job {a.id}", file=sys.stderr); return 2
        if a.action == "cancel":
            print(st.cancel(a.id, by=os.environ.get("SB_FROM") or os.environ.get("USER") or "sb cancel")); return 0
        if a.action == "wait" or (a.action == "result" and getattr(a, "wait", False)):
            t0 = time.time()
            timeout = getattr(a, "timeout", 600)
            while m["status"] not in TERMINAL + EXTERNAL and time.time() - t0 < timeout:
                time.sleep(5); m = st.read(a.id)
            if a.action == "wait":
                print(m["status"]); return 0 if m["status"] == "done" else 1
        if a.action == "status":
            out = {k: m.get(k) for k in ("id", "kind", "status", "backend_now", "backend_used", "label", "submitter")}
            out["created"] = fmt_t(m.get("created")); out["finished"] = fmt_t(m.get("finished"))
            out["attempts"] = m.get("attempts"); out["dir"] = st.jdir(a.id)
            if m.get("priority"):
                out["priority"] = m["priority"]
            if m["status"] == "queued":
                eligible = ready_at(m, load_policy())
                if eligible > time.time():
                    out["eligible_at"] = fmt_t(eligible)
            if m.get("slot_picks"):
                out["slot_picks"] = m["slot_picks"]
            if m.get("plan"):
                out["plan"] = m["plan"]
            if m.get("inferred"):
                out["inferred"] = m["inferred"]
            if m.get("dispatch"):
                out["dispatch"] = {k: m["dispatch"].get(k) for k in ("agent", "message_id", "envelope", "valid", "send_result")}
            if m.get("_cloud"):
                out["cursor_agent"] = m["_cloud"].get("url")
            print(json.dumps(out, indent=1)); return 0
        if a.action == "result":
            p = os.path.join(st.jdir(a.id), "RESULT.md")
            if m["status"] in EXTERNAL and os.path.exists(p):
                sys.stdout.write(f"<!-- status: {m['status']} (waiting on agent/approval) -->\n" + open(p).read()); return 4
            if m["status"] not in TERMINAL or not os.path.exists(p):
                print(f"not finished (status: {m['status']})", file=sys.stderr); return 3
            sys.stdout.write(f"<!-- status: {m['status']} backend: {m.get('backend_used','-')} -->\n" + open(p).read())
            if st.reliability().get("track_pickup"):  # FX1: reading the result counts as pickup
                mark_picked_up(st, m, "result")
            return 0 if m["status"] == "done" else 1
    if a.action == "list":
        for m in st.list(a.status):
            print(f"{m['id']}  {m['status']:<12} {m['kind']:<12} {m.get('backend_used') or m.get('backend_now') or '-':<12} {m.get('label') or ''}")
        return 0
    pol = load_policy()
    if a.action == "capacity":
        show_capacity(st, pol); return 0
    if a.action == "route":
        prompt = open(a.prompt_file).read() if a.prompt_file else (a.prompt or "")
        meta = {"kind": a.kind, "repo": a.repo, "cmd": a.cmd, "studio": a.studio, "agent": a.agent, "backend": a.backend,
                "no_agents": a.no_agents, "public_text": a.public_text, "workdir": a.workdir}
        if not prompt and not a.repo and not a.cmd:  # legacy availability view
            meta.update({"repo": "x", "cmd": "x"})
        pl = CAP.plan(meta, prompt, pol, st.ledger, route, ROOT)
        if a.json:
            print(json.dumps(pl, indent=1)); return 0
        first = next((b for b, w in pl["order"] if not w), None)
        print(f"PRIMARY: {('agent:' + pl['agent']['name']) if pl['agent'] else first}")
        for r_ in pl["reasons"]:
            print(f"  reason: {r_}")
        if pl["agent"]:
            print(f"  (agent jobs build a agent-message/1 envelope; sent only if agents.send_enabled)")
        fwp = (meta.get("freeway") or {}).get("picks") or []
        print("FREEWAY: " + (", ".join(f"{p['backend']} {p['model']}" for p in fwp) if fwp else
                             ("no free pick" if meta.get("freeway") else "off (needs --public-text, nothing pinned, policy freeway.enabled)")))
        print("FALLBACK ORDER:")
        for b, why in pl["order"]:
            caps = ", ".join(c["name"] for c in pl["caps"].get(b, [])) if not why else ""
            print(f"  {b:<13} {'eligible' if not why else 'skip: ' + why}{('  caps: ' + caps) if caps else ''}")
        if first and pl["caps"].get(first):
            print(f"INJECTED FOR {first}:" + CAP.caps_block(pl["caps"][first]).split(":", 1)[1].rstrip())
        for sgg in pl["suggestions"]:
            print(f"  note: {sgg}")
        return 0
    if a.action == "freeway":
        show_freeway(pol, a.json); return 0
    if a.action == "registry":
        show_registry(a.type); return 0
    if a.action == "complete":
        st.complete(a.id, open(a.result_file).read(), a.status); print(a.status); return 0
    if a.action == "verify":
        try:
            m = st.verify(a.id, a.status, a.evidence, a.by)
        except ValueError as e:
            print(f"sb verify: {e}", file=sys.stderr); return 2
        print(m["status"]); return 0
    if a.action == "dispatch":
        m = st.read(a.id)
        if m["status"] != "awaiting_dispatch":
            print(f"job is {m['status']}, not awaiting_dispatch", file=sys.stderr); return 2
        if not a.yes:
            print("Refusing without --yes. Sending to an agent needs the operator's approval.\n" + (m.get("dispatch") or {}).get("send_command", ""), file=sys.stderr); return 2
        spec = AG.load_agents(ROOT)[m["agent_now"]]
        argv = AG.send_argv(spec, m["dispatch"]["envelope"], pol)
        if not argv:
            print("no send command for this agent (planned, or missing agents.relay.callback_secret_id)", file=sys.stderr); return 2
        rc, out, err = AG.send(argv)
        print(json.dumps(out) if out else err)
        if rc == 0:
            m["status"] = "dispatched"; m["dispatch"]["send_result"] = out; st.write(m)
        return rc
    if a.action == "ping":
        spec = AG.load_agents(ROOT).get(a.agent)
        if not spec or spec.get("status") != "live":
            print(f"agent {a.agent} is not live", file=sys.stderr); return 2
        os.makedirs(os.path.join(ROOT, "state", "outbox"), exist_ok=True)
        env = AG.build_envelope(spec, None, "", 0, etype=a.type, text=a.text)
        path = os.path.join(ROOT, "state", "outbox", f"ping-{env['message_id']}.json"); AG.write_envelope(env, path)
        ok, detail = AG.validate(spec, path)
        print(json.dumps({"agent": a.agent, "type": a.type, "message_id": env["message_id"], "valid": ok, "detail": detail}))
        if not ok or not a.yes:
            if ok: print("dry run (add --yes to send)", file=sys.stderr)
            return 0 if ok else 2
        rc, out, err = AG.send(AG.send_argv(spec, path, pol))
        print(json.dumps(out) if out else err)
        return rc
    if a.action == "unblock":
        st.ledger.clear(a.backend)
        try:
            os.remove(os.path.join(st.ledger.dir, "auth.json"))
        except FileNotFoundError:
            pass
        print("cleared"); return 0
    if a.action == "health":
        show_health(st, pol); return 0


if __name__ == "__main__":
    sys.exit(main())
