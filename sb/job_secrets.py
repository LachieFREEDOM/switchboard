"""Per-execution secrets. Values live in memory, never in job records or global env."""
import contextvars
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

_ACTIVE = contextvars.ContextVar('job_secrets', default={})
TOOLS = Path(__file__).resolve().parent.parent / 'tools'
BSM_PY = os.environ.get('SB_BSM_PYTHON', sys.executable)  # a Python that can import the Bitwarden SDK


class SecretError(ValueError):
    pass


def validate(names, policy):
    if isinstance(names, str):
        names = names.split(',')
    names = list(dict.fromkeys(n.strip() for n in (names or [])))
    allowed = policy.get('secrets', {}).get('injectable', [])
    seen = set()
    for name in names:
        var = re.sub('[^A-Z0-9]', '_', name.upper())
        if not name or name not in allowed:
            raise SecretError(f"secret {name!r} is not in policy secrets.injectable")
        if var in ('BWS_ACCESS_TOKEN', 'SB_SECRETS_INJECTED'):
            raise SecretError(f'secret {name!r} is reserved and cannot be injected')
        if not re.fullmatch('[A-Z_][A-Z0-9_]*', var) or var in seen:
            raise SecretError(f'secret {name!r} has an invalid or colliding environment name')
        seen.add(var)
    return names


def _run(argv, env):
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL, cwd='/tmp')


def fetch(names, policy):
    names = validate(names, policy)
    if not names:
        return {}
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'BWS_ACCESS_TOKEN') if k in os.environ}
    name = names[0]
    try:
        if not env.get('BWS_ACCESS_TOKEN'):
            raise ValueError('missing master token')
        r = _run([BSM_PY, str(TOOLS / 'bsm_identifiers.py'), *names], env)
        if r.returncode:
            raise ValueError('identifier lookup failed')
        ids = json.loads(r.stdout)
        out = {}
        for name in names:
            sid = str(uuid.UUID(ids[name]))
            r = _run(['bws', 'secret', 'get', sid, '--output', 'json',
                      '--config-file', str(TOOLS / 'bws-no-state.toml')], env)
            if r.returncode:
                raise ValueError('read failed')
            secret = json.loads(r.stdout)
            value = secret.get('value')
            if secret.get('key') != name or not isinstance(value, str) or not value or '\0' in value:
                raise ValueError('invalid secret response')
            if value == env['BWS_ACCESS_TOKEN']:
                raise ValueError('master token cannot be injected')
            out[name] = value
        return out
    except Exception:
        # Never include CLI output, exception text, or partial fetched values.
        raise SecretError(f'BSM fetch failed for secret {name!r}') from None


def child_env():
    values = _ACTIVE.get()
    if not values:
        return {}
    out = {re.sub('[^A-Z0-9]', '_', name.upper()): value for name, value in values.items()}
    out['SB_SECRETS_INJECTED'] = ','.join(out)
    return out


def redact(text):
    replacements = {}
    for name, value in _ACTIVE.get().items():
        marker = f'[REDACTED:{name}]'
        replacements.setdefault(value, marker)
        replacements.setdefault(json.dumps(value)[1:-1], marker)
        replacements.setdefault(json.dumps(value, ensure_ascii=False)[1:-1], marker)
    if not replacements:
        return text
    # One pass avoids replacing inside markers; longest match handles shared prefixes.
    pattern = '|'.join(re.escape(v) for v in sorted(replacements, key=len, reverse=True))
    return re.sub(pattern, lambda m: replacements[m.group()], text)


def safe_result(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: safe_result(v) for k, v in value.items()}
    if isinstance(value, list):
        return [safe_result(v) for v in value]
    return value
