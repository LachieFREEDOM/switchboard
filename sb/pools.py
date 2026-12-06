"""Shared subscription capacity and task fit. Unknown quotas remain labelled estimates."""
import datetime as dt
import hashlib
import json
import os
import time

POOLS = {'grok':'x', 'cursor_cli':'x', 'cursor_cloud':'x',
         'codex':'chatgpt', 'studio_codex':'chatgpt',
         'claude':'claude', 'studio_claude':'claude', 'agent:relay':'relay'}


def pool_for(backend):
    return POOLS.get(backend, backend)


def headroom(backend, policy, ledger, now=None):
    now = time.time() if now is None else now
    cfg = policy.get('capacity_pools', {})
    pool = pool_for(backend)
    members = [b for b,p in POOLS.items() if p == pool] or [backend]
    if any((ledger.blocked(b, now) or {}).get('kind') == 'quota' for b in members):
        return 0.0, 'shared quota cooldown'
    budget = cfg.get('daily_job_budgets', {}).get(pool, 40)
    used = sum(ledger.jobs_today(b, now) for b in members)
    estimate = max(0.0, 1.0 - used / max(1, budget))
    paths = [os.path.join(ledger.dir, 'pool_headroom.json')]
    if pool == 'x':
        paths += [os.path.join(ledger.dir, 'x_usage.json'),
                  cfg.get('usage_snapshot_path', '')]
    for path in paths:
        try:
            with open(path) as f: data = json.load(f)
            row = data.get(pool, {}) if path.endswith('pool_headroom.json') else data
            stamp = row.get('updated')
            if isinstance(stamp, str): stamp = dt.datetime.fromisoformat(stamp.replace('Z','+00:00')).timestamp()
            if stamp is None or not 0 <= now-float(stamp) <= cfg.get('snapshot_max_age_seconds', 86400): continue
            pct = row.get('pct_used')
            if pct is None: continue
            pct = float(pct)
            if not 0 <= pct <= 100: continue
            return min(estimate, 1-pct/100), f'observed {pct:g}% used; daily budget estimate {used}/{budget}'
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return estimate, f'quota unknown; daily budget estimate {used}/{budget}'


def rank(backend, meta, policy, ledger, prompt, affinity=0):
    remaining, source = headroom(backend, policy, ledger)
    # Capability matches are evidence of task fit. Quality history adds a bounded signal.
    fit = min(affinity, 6) / 6
    if backend == 'agent:relay' and any(w in prompt.lower() for w in ('gateway', 'studio service', 'relay')):
        fit = max(fit, 1.0)
    starts = [e for e in ledger.iter_events() if e.get('backend') == backend and e.get('kind') == meta.get('kind') and e.get('event') == 'start']
    ids = {e.get('job') for e in starts}
    outcomes = [e for e in ledger.iter_events() if e.get('backend') == backend and e.get('job') in ids and e.get('event') in ('ok','fail')]
    quality = (1 + sum(e['event']=='ok' for e in outcomes)) / (2 + len(outcomes))
    score = 0.6*remaining + 0.3*fit + 0.1*quality
    tie = hashlib.sha256((prompt+'\0'+meta.get('kind','')+'\0'+backend).encode()).hexdigest()
    return (score, tie), f'{backend}: pool={pool_for(backend)}, headroom={remaining:.0%} ({source}), fit={fit:.2f}, quality={quality:.2f}'


def reorder(order, meta, policy, ledger, prompt='', affinities=None):
    if meta.get('backend') or meta.get('agent'): return order, []
    affinities = affinities or {}
    scores, reasons = {}, []
    for b,why in order:
        if why: continue
        scores[b], reason = rank(b,meta,policy,ledger,prompt,affinities.get(b,0))
        reasons.append(reason)
    eligible = sorted((v for v in order if not v[1]), key=lambda v:scores[v[0]], reverse=True)
    # A deterministic file command avoids model capacity entirely.
    eligible.sort(key=lambda v:v[0]!='script')
    return eligible+[v for v in order if v[1]], reasons
