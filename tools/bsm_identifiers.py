"""Resolve requested BSM keys using metadata only. No values or auth state persisted."""
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import bitwarden_sdk as sdk

logging.disable(logging.CRITICAL)
try:
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'BWS_ACCESS_TOKEN') if k in os.environ}
    r = subprocess.run(['bws', 'project', 'list', '--output', 'json', '--config-file',
                        str(Path(__file__).with_name('bws-no-state.toml'))],
                       env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    if r.returncode:
        raise ValueError('project lookup failed')
    orgs = {p['organizationId'] for p in json.loads(r.stdout)}
    client = sdk.BitwardenClient(sdk.client_settings_from_dict({
        'apiUrl': 'https://api.bitwarden.com', 'identityUrl': 'https://identity.bitwarden.com',
        'deviceType': sdk.DeviceType.SDK, 'userAgent': 'switchboard'}))
    client.auth().login_access_token(env['BWS_ACCESS_TOKEN'])  # no state_file
    wanted = set(sys.argv[1:]); found = {}
    for org in orgs:
        for item in client.secrets().list(org).data.data:
            if item.key in wanted:
                found[item.key] = None if item.key in found else str(item.id)
    # Missing names are reported individually by the caller, without values.
    sys.stdout.write(json.dumps(found))
except Exception:
    sys.exit('BSM identifier lookup failed')
