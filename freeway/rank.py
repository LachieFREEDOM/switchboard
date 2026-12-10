#!/usr/bin/env python3
"""Rank free models into a shortlist per data-policy tier. Arithmetic only; no AI in the nightly path.

Score (0..1) = 0.35 availability + 0.30 probe pass rate + 0.15 latency + 0.10 context + 0.10 allow-list.
- availability: share of the last 7 nights the watcher listed the model (rebuilt from changes.jsonl; with no
  history only tonight is known)
- probe pass rate and median latency of passing probes over the same nights (probe history JSONL)
- context: log scale from 8k (0) to 1M tokens (1); unknown is 0
- allow-list: 1 if listed. Listing also gates routing: an unlisted model can rank but is never routable.
Ties break on model id, so the same inputs always give the same shortlist.

The shortlist is for jobs already pinned to free with public text only. It never applies to paid-key or
hand-pinned jobs, and a ZDR or no-training tier never clears private data. pick_order puts the best OpenCode
model first (default provider), then the best Groq model (secondary), then the rest by rank.

by_kind ranks the same models once per job kind (coding, research, file) using that kind's probe records, so the
router can pick the best free model for the kind of job in hand. Same weights, same tie-break.

Usage: rank.py --current CURRENT_JSON [--changes changes.jsonl] [--probes probes.jsonl] [--allowlist FILE]
               [--context context.json] [--policy free_data_policy.json] [--out-dir DIR] [--top 5]
"""
import argparse, datetime, json, math, os, statistics, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from freeway import policy

WEIGHTS = {"availability": 0.35, "probe": 0.30, "latency": 0.15, "context": 0.10, "allowlist": 0.10}
WINDOW = 7
PROVIDER_OF_SOURCE = {"opencode_cli": "opencode", "opencode_zen_api": "opencode", "openrouter_free": "openrouter",
                      "venice_free": "venice", "chutes_free": "chutes", "groq_free": "groq"}
SKIP_SOURCES = {"opencode_zen_docs"}  # display names from the docs table, same models as the opencode id lists
PICK_PROVIDERS = ("opencode", "groq")
KINDS = ("general", "coding", "research", "file")  # probe kinds; the switchboard maps long_context -> research


def load_candidates(current):
    """{model_id: {"provider", "sources"}} from the watcher's current.json."""
    out = {}
    for src, ids in sorted((current.get("sources") or {}).items()):
        if src in SKIP_SOURCES:
            continue
        prov = PROVIDER_OF_SOURCE.get(src, src.split("_")[0])
        for m in ids:
            c = out.setdefault(m, {"provider": prov, "sources": []})
            c["sources"].append(src)
    return out


def _date(iso):
    return datetime.datetime.fromisoformat(iso).date()


def availability(current, changes=None, window=WINDOW):
    """{model_id: (nights_listed, nights_known)}. Walks back from tonight's lists, undoing each night's diff."""
    state = {s: set(v) for s, v in (current.get("sources") or {}).items() if s not in SKIP_SOURCES}
    if changes is None:
        return {m: (1, 1) for ids in state.values() for m in ids}
    today = _date(current["fetched_at"])
    recs = sorted(changes, key=lambda r: r["run_at"], reverse=True)
    seen, i = {}, 0
    for k in range(window):
        night = today - datetime.timedelta(days=k)
        while i < len(recs) and _date(recs[i]["run_at"]) > night:  # undo runs after this night
            for s, d in (recs[i].get("diff") or {}).items():
                if s in state:
                    state[s] = (state[s] - set(d.get("added") or [])) | set(d.get("removed") or [])
            i += 1
        for m in set().union(*state.values()) if state else ():
            seen[m] = seen.get(m, 0) + 1
    return {m: (n, window) for m, n in seen.items()}


def probe_stats(history, today, window=WINDOW, kind="general"):
    """{model_id: (runs, passes, median latency of passes or None)} over the last `window` nights, for one probe
    kind. Records without a kind come from the v1 probe and count as general."""
    start = today - datetime.timedelta(days=window - 1)
    acc = {}
    for run in history:
        if not start <= _date(run["run_at"]) <= today:
            continue
        for r in run.get("results", []):
            if not r.get("ran") or r.get("kind", "general") != kind:
                continue
            a = acc.setdefault(r["model"], [0, 0, []])
            a[0] += 1
            if r.get("ok"):
                a[1] += 1
                if isinstance(r.get("latency_s"), (int, float)):
                    a[2].append(float(r["latency_s"]))
    return {m: (n, p, statistics.median(l) if l else None) for m, (n, p, l) in acc.items()}


def load_allowlist(data):
    """A list of ids, or a policy file with free_models.{provider: [ids]} (private_ok and _ keys ignored)."""
    if isinstance(data, list):
        return set(data)
    fm = data.get("free_models", data)
    return {m for k, v in fm.items() if not k.startswith("_") and k != "private_ok" and isinstance(v, list) for m in v}


def context_score(ctx):
    if not ctx:
        return 0.0
    return max(0.0, min(1.0, math.log(ctx / 8192) / math.log(1_000_000 / 8192)))


def latency_score(sec):
    return 0.0 if sec is None else 10.0 / (10.0 + sec)  # 10 s scores 0.5


def score_all(current, changes=None, probes=(), allow=(), context=None, rows=(), window=WINDOW, kind="general"):
    cands = load_candidates(current)
    avail = availability(current, changes, window)
    stats = probe_stats(probes, _date(current["fetched_at"]), window, kind)
    context = context or {}
    out = []
    for m, c in cands.items():
        listed, known = avail.get(m, (1, 1))
        runs, passes, lat = stats.get(m, (0, 0, None))
        tier, row = policy.lookup(m, rows)
        parts = {"availability": listed / known, "probe": passes / runs if runs else 0.0,
                 "latency": latency_score(lat), "context": context_score(context.get(m)),
                 "allowlist": 1.0 if m in allow else 0.0}
        out.append({"model": m, "provider": c["provider"], "tier": tier,
                    "score": round(sum(WEIGHTS[k] * v for k, v in parts.items()), 4),
                    "availability": f"{listed}/{known}", "probe_pass": f"{passes}/{runs}",
                    "latency_s": None if lat is None else round(lat, 2), "context_length": context.get(m),
                    "allowlisted": m in allow, "routable": m in allow, "policy_doc": row["doc_url"] if row else None})
    out.sort(key=lambda e: (-e["score"], e["model"]))
    for i, e in enumerate(out, 1):
        e["rank"] = i
    return out


def pick_order(entries):
    """Routable models: best OpenCode, then best Groq, then the rest by rank."""
    routable = [e for e in entries if e["routable"]]
    first = [next(e for e in routable if e["provider"] == p) for p in PICK_PROVIDERS
             if any(e["provider"] == p for e in routable)]
    return [e["model"] for e in first + [e for e in routable if e not in first]]


def by_kind(current, changes=None, probes=(), allow=(), context=None, rows=(), window=WINDOW, top=5):
    """{kind: {"top": entries, "pick_order": ids, "picks": routable entries in pick order}} across all tiers. The
    tier is public-text information only, so a kind's picks are ordered by score, OpenCode first, Groq second."""
    out = {}
    for k in KINDS:
        scored = score_all(current, changes, probes, allow, context, rows, window, k)
        order = pick_order(scored)
        by_id = {e["model"]: e for e in scored}
        out[k] = {"probe": PROBE_IDS.get(k), "top": scored[:top], "pick_order": order,
                  "picks": [{kk: by_id[m][kk] for kk in ("model", "provider", "tier", "score", "probe_pass", "latency_s")}
                            for m in order]}
    return out


PROBE_IDS = {"general": "add-17-25-v1", "coding": "py-len-v1", "research": "passage-count-v1", "file": "json-echo-v1"}


def shortlist(scored, top=5, generated_at=None, kinds=None, ranked_at=None):
    tiers = {}
    for t in policy.TIERS:
        es = [e for e in scored if e["tier"] == t]
        tiers[t] = {"top": es[:top], "pick_order": pick_order(es)}
    return {"generated_at": generated_at, "ranked_at": ranked_at, "weights": WEIGHTS, "window_nights": WINDOW,
            "rules": "Public text only; only for jobs already pinned to free; never paid-key or hand-pinned jobs; "
                     "ZDR/no-training never clears private data; allow-list gates routing.",
            "tiers": tiers, "top_overall": scored[:10], "by_kind": kinds or {}}


def to_markdown(sl):
    lines = ["# Freeway shortlist", "", f"Generated {sl['generated_at']}. Ranked by score; top per data-policy tier.",
             "", "Public text only, for jobs already pinned to free. A ZDR or no-training tier never clears private "
             "data. Only allow-listed models are routable.", ""]
    for t in policy.TIERS:
        lines += [f"## {t}", ""]
        top = sl["tiers"][t]["top"]
        if not top:
            lines += ["None.", ""]
            continue
        lines += ["| # | model | provider | score | nights listed | probe pass | latency s | context | routable |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for e in top:
            lines.append(f"| {e['rank']} | {e['model']} | {e['provider']} | {e['score']:.3f} | {e['availability']} | "
                         f"{e['probe_pass']} | {e['latency_s'] if e['latency_s'] is not None else '-'} | "
                         f"{e['context_length'] or '-'} | {'yes' if e['routable'] else 'no'} |")
        lines.append("")
    for k, d in (sl.get("by_kind") or {}).items():
        lines += [f"## kind: {k}", "", f"Probe `{d.get('probe')}`. Pick order (routable only): "
                  + (", ".join(d["pick_order"]) or "none"), ""]
    return "\n".join(lines)


def read_jsonl(path):
    with open(path) as f:
        return [json.loads(l) for l in f if l.strip()]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--current", required=True, help="watcher output current.json")
    ap.add_argument("--changes", help="watcher changes.jsonl (7-night availability)")
    ap.add_argument("--probes", help="probe history JSONL from probe.py --history")
    ap.add_argument("--allowlist", help="JSON list of ids, or a policy file with free_models")
    ap.add_argument("--context", help="context.json from probe.py --context-out")
    ap.add_argument("--policy", default=policy.DEFAULT_PATH)
    ap.add_argument("--out-dir", default=".")
    ap.add_argument("--top", type=int, default=5)
    a = ap.parse_args(argv)
    current = json.load(open(a.current))
    changes = read_jsonl(a.changes) if a.changes and os.path.exists(a.changes) else None
    probes = read_jsonl(a.probes) if a.probes and os.path.exists(a.probes) else []
    allow = load_allowlist(json.load(open(a.allowlist))) if a.allowlist else set()
    context = json.load(open(a.context)) if a.context else {}
    scored = score_all(current, changes, probes, allow, context, policy.load(a.policy))
    kinds = by_kind(current, changes, probes, allow, context, policy.load(a.policy), top=a.top)
    sl = shortlist(scored, a.top, current.get("fetched_at"), kinds,
                   datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
    os.makedirs(a.out_dir, exist_ok=True)
    with open(os.path.join(a.out_dir, "shortlist.json"), "w") as f:
        json.dump(sl, f, indent=1)
    with open(os.path.join(a.out_dir, "shortlist.md"), "w") as f:
        f.write(to_markdown(sl) + "\n")
    print(f"ranked {len(scored)} models -> {a.out_dir}/shortlist.json, shortlist.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
