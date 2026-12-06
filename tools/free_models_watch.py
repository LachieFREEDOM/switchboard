#!/usr/bin/env python3
"""Hardcoded (no AI) watcher for FREE model listings. Polls public lists, diffs against saved state.

Sources (all keyless, read-only): `opencode models opencode` (ids ending -free or big-pickle), OpenCode Zen
/inference/v1/models + docs pricing table (rows priced Free), OpenRouter /api/v1/models (:free or zero price),
Chutes /v1/models (zero price).

Output dir: <root>/state/free_models/
  current.json      {source: [model ids]} + fetched_at + errors
  diff-latest.json  last run's added/removed per source (changed=true/false)
  changes.jsonl     one line per run that had a change (append-only history for a weekly review)
  watch.log         run log
Usage: free_models_watch.py [--print] [--json]
"""
import json, os, re, subprocess, sys, time, urllib.request, datetime
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb.fsutil import write_json_atomic
OUT = os.path.join(os.environ.get("SB_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "free_models")
UA = {"User-Agent": "free-models-watch/1.0"}

def get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")

def is_zero(*vals):
    try: return all(v is not None and float(v) == 0 for v in vals)
    except (TypeError, ValueError): return False

def src_opencode_cli():
    exe = os.path.expanduser("~/.opencode/bin/opencode")
    if not os.path.exists(exe): exe = "opencode"
    out = subprocess.run([exe, "models", "opencode"], capture_output=True, text=True, timeout=120,
                         stdin=subprocess.DEVNULL).stdout
    ids = [l.strip() for l in out.splitlines() if l.strip().startswith("opencode/")]
    return sorted(i for i in ids if i.endswith("-free") or i == "opencode/big-pickle")

def src_opencode_api():
    d = json.loads(get("https://opencode.ai/inference/v1/models"))["data"]
    return sorted("opencode/" + m["id"] for m in d if m["id"].endswith("-free") or m["id"] == "big-pickle")

def src_opencode_docs():
    html = get("https://opencode.ai/docs/zen/")
    txt = re.sub(r"<[^>]+>", "|", html)
    rows = re.findall(r"\|\s*([A-Za-z0-9 .\-]+?)\s*\|+\s*Free\s*\|+\s*Free\s*\|", txt)
    return sorted(set(r.strip() for r in rows))

def src_openrouter():
    d = json.loads(get("https://openrouter.ai/api/v1/models"))["data"]
    out = []
    for m in d:
        p = m.get("pricing") or {}
        if m["id"].endswith(":free") or is_zero(p.get("prompt"), p.get("completion")):
            out.append(m["id"])
    return sorted(out)

def src_chutes():
    d = json.loads(get("https://llm.chutes.ai/v1/models"))["data"]
    out = []
    for m in d:
        p = m.get("pricing") or {}
        if "free" in m["id"].lower() or is_zero(p.get("prompt"), p.get("completion")): out.append(m["id"])
    return sorted(out)

def src_github_models():
    d = json.loads(get("https://models.github.ai/catalog/models"))
    return sorted(m["id"] for m in d if isinstance(m, dict) and m.get("id"))

SOURCES = {"opencode_cli": src_opencode_cli, "opencode_zen_api": src_opencode_api, "opencode_zen_docs": src_opencode_docs,
           "openrouter_free": src_openrouter, "chutes_free": src_chutes}
KEYLESS = {"opencode_cli", "opencode_zen_api", "opencode_zen_docs"}  # usable in switchboard with no key

def main():
    os.makedirs(OUT, exist_ok=True)
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    prev_path = os.path.join(OUT, "current.json")
    prev = json.load(open(prev_path)) if os.path.exists(prev_path) else {"sources": {}}
    cur, errors = {}, {}
    for name, fn in SOURCES.items():
        try: cur[name] = fn()
        except Exception as e:
            errors[name] = f"{type(e).__name__}: {e}"[:300]
            cur[name] = prev["sources"].get(name, [])  # keep last known on error so no false removals
    diff, changed = {}, False
    for name, ids in cur.items():
        if name in errors: continue
        old = set(prev["sources"].get(name, [])); new = set(ids)
        first = name not in prev["sources"]
        a, r = sorted(new - old), sorted(old - new)
        diff[name] = {"added": [] if first else a, "removed": [] if first else r, "count": len(ids), "first_run": first,
                      "keyless_switchboard_usable": name in KEYLESS}
        if not first and (a or r): changed = True
    state = {"fetched_at": now, "sources": cur, "errors": errors}
    write_json_atomic(prev_path, state, indent=1)
    rec = {"run_at": now, "changed": changed, "diff": diff, "errors": errors}
    write_json_atomic(os.path.join(OUT, "diff-latest.json"), rec, indent=1)
    if changed:
        with open(os.path.join(OUT, "changes.jsonl"), "a") as f: f.write(json.dumps(rec) + "\n")
    with open(os.path.join(OUT, "watch.log"), "a") as f:
        f.write(f"{now} changed={changed} counts={ {k: len(v) for k, v in cur.items()} } errors={list(errors)}\n")
    if "--json" in sys.argv: print(json.dumps(rec, indent=1))
    elif "--print" in sys.argv:
        print(f"run {now} changed={changed}")
        for k, v in diff.items():
            print(f"  {k}: {v['count']} free" + (f" +{v['added']}" if v['added'] else "") + (f" -{v['removed']}" if v['removed'] else ""))
        for k, e in errors.items(): print(f"  {k}: ERROR {e}")
    return 0

if __name__ == "__main__": sys.exit(main())
