#!/usr/bin/env bash
# Offline smoke test: no CLI, network or secret needed. Uses a throwaway SB_ROOT with the example config, queues a
# deterministic `script` job through the real CLI, runs it once through the real worker code, and checks that
# RESULT.md ends with a valid SB-STATUS line and the job is `done`.
set -euo pipefail
HERE=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
export SB_ROOT=$(mktemp -d); export SB_NO_ENSURE=1; trap 'rm -rf "$SB_ROOT"' EXIT
cp "$HERE/policy.example.json" "$SB_ROOT/policy.json"; cp "$HERE/agents.example.json" "$SB_ROOT/agents.json"
# the example policy enables the completion contract and has no notify hook, which is what we want to exercise
ID=$("$HERE/bin/sb" submit --kind file --backend script --cmd 'printf "hello from the switchboard smoke test\n\nSB-STATUS: COMPLETE — printed one line\n"' --prompt "smoke test" --from smoke --label smoke)
echo "submitted $ID"
PYTHONPATH="$HERE" python3 - "$ID" <<'PY'
import sys
from sb.core import Worker
w = Worker(); jid = sys.argv[1]
print("worker status:", w.execute(w.store.read(jid)))
PY
"$HERE/bin/sb" status "$ID" | python3 -c 'import json,sys; m=json.load(sys.stdin); print("status:", m["status"], "backend:", m.get("backend_used")); sys.exit(0 if m["status"]=="done" else 1)'
"$HERE/bin/sb" result "$ID" | tail -2
echo "SMOKE OK"
