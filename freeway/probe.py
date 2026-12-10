#!/usr/bin/env python3
"""Nightly probe: fixed public prompts per free model, each checked by a regex. No AI judges anything.

Free capacity only and public text only: every prompt is a fixed public question with nothing private in it. There is
one prompt per job kind the switchboard routes (general arithmetic, coding, research over a short passage, file-format
following) so the ranker can shortlist per kind. The model's reply is checked and then dropped. Only scores are written (ran, ok, check, latency, error class),
never the raw output, so nothing a model said can end up in a published file.

Only OpenCode free models are probed (the opencode CLI runs them with no key). Models from other providers get
a "not_probed" record; Freeway never uses a paid key, and this script reads no keys.

Usage: probe.py --current CURRENT_JSON --out probes.json [--history probes.jsonl] [--context-out context.json]
                [--models ID ...] [--kinds general coding research file] [--timeout 90] [--jobs 3]
"""
import argparse, concurrent.futures as cf, datetime, inspect, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from freeway.rank import load_candidates

PROMPT_ID = "add-17-25-v1"
PROMPT = "What is 17 + 25? Reply with only the number."
EXPECT = re.compile(r"^\D*42\D*$")  # the final text holds 42 and no other digits
PASSAGE = ("The harbour town of Marrowgate kept a logbook of its works. In 1849 the council paved 12 streets and dug "
           "4 wells. In 1850 it built 31 lighthouses along the coast road, repaired 9 bridges and planted 200 trees. "
           "In 1851 three of the lighthouses were moved inland and 2 new wells were dug.")
# One fixed public prompt per job kind. Each answer is checked by a regex; no model text is kept.
PROBES = {
    "general": (PROMPT_ID, PROMPT, EXPECT),
    "coding": ("py-len-v1", "In Python 3, what does len('freeway') evaluate to? Reply with only the number.",
               re.compile(r"^\D*7\D*$")),
    "research": ("passage-count-v1", PASSAGE + "\n\nAccording to the passage above, how many lighthouses were built "
                 "in 1850? Reply with only the number.", re.compile(r"^\D*31\D*$")),
    "file": ("json-echo-v1", 'Reply with exactly this JSON object and nothing else: {"ok": true, "n": 9}',
             re.compile(r'^\s*(```(json)?\s*)?\{\s*"ok"\s*:\s*true\s*,\s*"n"\s*:\s*9\s*\}\s*(```)?\s*$')),
}
KINDS = tuple(PROBES)
RECORD_KEYS = ("model", "provider", "ran", "ok", "check", "latency_s", "error", "kind", "prompt_id")
ERRORS = ("timeout", "exit_nonzero", "no_text", "provider_error", "not_probed")
UA = {"User-Agent": "freeway-probe/1.0"}


def check(text, kind="general"):
    return bool(text) and bool(PROBES[kind][2].match(text.strip()))


def run_opencode(model, timeout, prompt=PROMPT):
    """(text, error_class). The caller checks the text and drops it."""
    exe = shutil.which("opencode") or os.path.expanduser("~/.opencode/bin/opencode")
    env = {k: v for k, v in os.environ.items() if not re.search(r"(_API_KEY|_TOKEN|_SECRET)$", k)}
    with tempfile.TemporaryDirectory(prefix="freeway-probe-") as d:
        try:
            p = subprocess.run([exe, "run", "--format", "json", "--dir", d, "-m", model, prompt], capture_output=True,
                               text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env, cwd=d)
        except subprocess.TimeoutExpired:
            return None, "timeout"
    texts, err = [], False
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        part = ev.get("part") or {}
        if ev.get("type") == "text" and part.get("text"):
            texts.append(part["text"])
        if ev.get("type") == "error":
            err = True
    if texts:
        return texts[-1], None
    return None, "provider_error" if err else ("exit_nonzero" if p.returncode else "no_text")


RUNNERS = {"opencode": run_opencode}


def _call(runner, model, timeout, prompt):
    """Runners take (model, timeout[, prompt]); a two-argument runner only serves the general probe."""
    if len(inspect.signature(runner).parameters) >= 3:
        return runner(model, timeout, prompt)
    return runner(model, timeout)


def probe_one(model, provider, timeout, runners=RUNNERS, kind="general"):
    prompt_id, prompt, _ = PROBES[kind]
    rec = dict.fromkeys(RECORD_KEYS)
    rec.update(model=model, provider=provider, ran=False, ok=False, check=False, kind=kind, prompt_id=prompt_id)
    runner = runners.get(provider)
    if not runner:
        rec["error"] = "not_probed"
        return rec
    t0 = time.monotonic()
    text, err = _call(runner, model, timeout, prompt)
    rec["latency_s"] = round(time.monotonic() - t0, 2)
    rec["ran"] = True
    rec["check"] = check(text, kind)
    rec["ok"] = err is None and rec["check"]
    rec["error"] = err if err in ERRORS else (None if err is None else "provider_error")
    return rec  # text goes out of scope here; it is never stored


def probe_all(candidates, timeout=90, jobs=3, runners=RUNNERS, now=None, kinds=("general",)):
    """One record per (model, kind). Records without a kind (v1 history) are general."""
    now = now or datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    with cf.ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        futs = [ex.submit(probe_one, m, c["provider"], timeout, runners, k)
                for k in kinds for m, c in sorted(candidates.items())]
        results = [f.result() for f in futs]
    return {"run_at": now, "prompt_id": PROMPT_ID, "prompts": {k: PROBES[k][0] for k in kinds}, "results": results}


def get_json(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def fetch_context():
    """Context length per model id from the public, keyless model lists (OpenCode Zen, OpenRouter)."""
    out = {}
    try:
        for m in get_json("https://opencode.ai/inference/v1/models")["data"]:
            ctx = (m.get("limit") or {}).get("context")
            if ctx:
                out["opencode/" + m["id"]] = int(ctx)
    except Exception as e:
        print(f"context: opencode list failed: {type(e).__name__}", file=sys.stderr)
    try:
        for m in get_json("https://openrouter.ai/api/v1/models")["data"]:
            if m.get("context_length"):
                out[m["id"]] = int(m["context_length"])
    except Exception as e:
        print(f"context: openrouter list failed: {type(e).__name__}", file=sys.stderr)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--current", required=True, help="watcher output current.json")
    ap.add_argument("--out", required=True, help="tonight's scores (JSON)")
    ap.add_argument("--history", help="append tonight's scores as one line to this JSONL file")
    ap.add_argument("--context-out", help="write context lengths from the public model lists to this JSON file")
    ap.add_argument("--models", nargs="*", help="probe only these ids")
    ap.add_argument("--kinds", nargs="*", default=list(KINDS), choices=KINDS, help="job kinds to probe (default all)")
    ap.add_argument("--timeout", type=int, default=90)
    ap.add_argument("--jobs", type=int, default=3)
    a = ap.parse_args(argv)
    cands = load_candidates(json.load(open(a.current)))
    if a.models:
        cands = {m: c for m, c in cands.items() if m in a.models}
    run = probe_all(cands, a.timeout, a.jobs, kinds=tuple(a.kinds))
    with open(a.out, "w") as f:
        json.dump(run, f, indent=1)
    if a.history:
        with open(a.history, "a") as f:
            f.write(json.dumps(run) + "\n")
    if a.context_out:
        with open(a.context_out, "w") as f:
            json.dump(fetch_context(), f, indent=1, sort_keys=True)
    ran = [r for r in run["results"] if r["ran"]]
    per_kind = ", ".join(f"{k} {sum(r['ok'] for r in ran if r['kind'] == k)}/{sum(r['kind'] == k for r in ran)}" for k in a.kinds)
    print(f"probed {len(ran)}/{len(run['results'])} records, passed {sum(r['ok'] for r in ran)} ({per_kind})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
