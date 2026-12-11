# Switchboard receipts in Pulse

## Offline example

With Switchboard and Pulse checked out side by side, run from the Switchboard directory:

```bash
(
    set -e
    demo=$(mktemp -d)
    trap 'rm -rf "$demo"' EXIT
    bash tools/smoke.sh --result-out "$demo/RESULT.md"
    cat > "$demo/pulse.json" <<'JSON'
{"items":[{"name":"smoke","every":"1h"}]}
JSON
    python3 ../pulse/pulse.py receipt smoke --config "$demo/pulse.json" --from-result "$demo/RESULT.md"
)
```

Pulse prints a JSON receipt with `"item": "smoke"` and `"ok": true`. This demo passes the output of a known
successful worker run. For a general hook, use Switchboard's stored verdict because a backend can print a
`COMPLETE` footer even if the job later fails an exit or delivery check.

## Notification hook

Set `reliability.notify_cmd` to `["python3", "/path/to/pulse-hook.py", "{id}"]`, using an absolute path to a
wrapper such as the one below. Set `SB_ROOT` in the worker environment if using a custom root. Adjust the explicit
job-label to Pulse-item mapping and Pulse paths for your deployment. The example records both outcomes for a tracked
job. Pulse only counts successful receipts toward the schedule.

```python
import json
import os
from pathlib import Path
import subprocess
import sys

job_id = sys.argv[1]
root = Path(os.environ.get("SB_ROOT", Path(__file__).resolve().parent))
job = json.loads((root / "jobs" / job_id / "meta.json").read_text(encoding="utf-8"))
item = {"scheduled-backup": "daily-backup"}.get(job.get("label"))
if item:
    footer = job.get("sb_status") or {}
    status = job["status"]
    category = footer.get("category") or "none"
    note = f"Switchboard job {job_id}; status={status}; category={category}; item={item}"
    cmd = [sys.executable, "/path/to/pulse/pulse.py", "receipt", item,
           "--config", "/path/to/pulse.json", "--note", note]
    if status != "done" or footer.get("label") != "COMPLETE":
        cmd.append("--fail")
    subprocess.run(cmd, check=True)
```

Place the wrapper in the Switchboard root when relying on its default path. The hook is best-effort and can
run on success via `reliability.done_wake`. A lessons subscriber can use the same job ID and classifier category
along with its own required fields, such as the caller identity and evidence reference.
