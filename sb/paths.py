"""Where configuration lives. A deployment keeps its own policy.json / agents.json next to the code (git-ignored).
A fresh checkout has only the *.example.json files, so every loader falls back to them. Nothing here reads secrets."""
import os
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# Root under which agents are allowed to write outside a job dir (policy.writable_roots narrows it further).
WORKSPACE = os.environ.get("SB_WORKSPACE", "/workspace").rstrip("/")


def default_root():
    return os.environ.get("SB_ROOT") or str(REPO)


def config_file(root, name, repo_fallback=True):
    """root/NAME.json if present, else root/NAME.example.json. With repo_fallback, the same two names in the code
    directory are tried next (agents and the registry always had this; policy does not, so a stray root without a
    policy fails loudly instead of silently running on the example policy)."""
    bases = [Path(root or default_root())] + ([REPO] if repo_fallback else [])
    for base in bases:
        for fname in (f"{name}.json", f"{name}.example.json"):
            if (base / fname).is_file():
                return str(base / fname)
    return str(Path(root or default_root()) / f"{name}.json")  # nonexistent: the caller raises the usual error
