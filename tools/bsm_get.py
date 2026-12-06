"""Print one BSM secret value to stdout (pipe only; caller keeps it in memory). Usage: bsm_get.py SECRET_ID EXPECTED_KEY
Runs under a Python with bitwarden-sdk (SB_BSM_PYTHON), reads BWS_ACCESS_TOKEN from env. Never logs the value."""
import logging, os, sys
import bitwarden_sdk as sdk
logging.disable(logging.CRITICAL)
sid, want = sys.argv[1], sys.argv[2]
c = sdk.BitwardenClient(sdk.client_settings_from_dict({"apiUrl": "https://api.bitwarden.com",
    "identityUrl": "https://identity.bitwarden.com", "deviceType": sdk.DeviceType.SDK, "userAgent": "switchboard"}))
c.auth().login_access_token(os.environ["BWS_ACCESS_TOKEN"])
d = c.secrets().get(sid).data
if d.key != want:
    sys.exit("secret key mismatch")
sys.stdout.write(d.value)
