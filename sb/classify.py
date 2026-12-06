"""Deterministic task class rules for `sb do`. No model call.

Rules fire in order: an explicit flag, a known file recipe (transcribe, pdftotext, convert),
coding, long-context, then research. When every rule abstains, the caller routes the job to
the free opencode backend and must not call a paid model to classify it.
"""
import re
import shlex

LONG_CHARS = 12000
FREE_BACKEND = "opencode"

# A path we are willing to put in a shell command: no spaces, quotes, or metacharacters.
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_./~+-]+$")
_AUDIO = r"(?:mp3|wav|m4a|flac|ogg|opus)"

CODING_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:implement|refactor|bugfix|debug|compile)\b"
    r"|\bpull request\b"
    r"|\b(?:fix|patch|edit|write|add|update|change)\b(?:\s+\w+){0,8}\s+"
    r"\b(?:bug|code|function|class|test|tests|module|parser|endpoint|file)\b"
    r"|\b(?:function|class|method)\s+[A-Za-z_]\w*\s*\("
    r")"
)
RESEARCH_RE = re.compile(
    r"(?i)\b(?:research|compare|investigate|survey|summarize|summarise|explain|"
    r"what is|why does|how does|find out|look up)\b"
)
LONG_RE = re.compile(
    r"(?i)\b(?:long[- ]context|entire (?:book|paper|document|transcript)|full (?:paper|book|transcript))\b"
)


def _quote_path(path):
    if not path or not _SAFE_PATH.match(path):
        return None
    return shlex.quote(path)


def recipe(prompt):
    """Return (reason, shell command or None) for a known no-AI file recipe, else None."""
    m = re.search(r"(?i)\bpdftotext\b(?:\s+(\S+\.pdf))?", prompt)
    if m:
        q = _quote_path(m.group(1)) if m.group(1) else None
        return "recipe:pdftotext", (f"pdftotext {q} -" if q else None)
    m = re.search(rf"(?i)\btranscribe\b(?:\s+(\S+\.{_AUDIO}))?", prompt)
    if m or re.search(rf"(?i)\bwhisper\b\s+(\S+\.{_AUDIO})", prompt):
        path = m.group(1) if m and m.group(1) else None
        if path is None:
            w = re.search(rf"(?i)\bwhisper\b\s+(\S+\.{_AUDIO})", prompt)
            path = w.group(1) if w else None
        q = _quote_path(path) if path else None
        return "recipe:transcribe", (f"whisper {q} --output_format txt" if q else None)
    m = re.search(r"(?i)\bconvert\s+(\S+\.[A-Za-z0-9]+)\s+(?:to\s+)?(\S+\.[A-Za-z0-9]+)", prompt)
    if m or re.search(r"(?i)\bffmpeg\b\s+-i\s+(\S+)", prompt):
        if m:
            src, dst = _quote_path(m.group(1)), _quote_path(m.group(2))
            cmd = f"ffmpeg -y -i {src} {dst}" if src and dst else None
        else:
            fm = re.search(r"(?i)\bffmpeg\b\s+-i\s+(\S+)", prompt)
            src = _quote_path(fm.group(1)) if fm else None
            cmd = f"ffmpeg -y -i {src}" if src else None
        return "recipe:convert", cmd
    return None


def infer(prompt, kind=None, cmd=None, repo=None, backend=None):
    """Pick kind, and a command or backend when a rule says so.

    Explicit kind / --cmd / --repo win. `backend` is filled with the free backend only when the
    rules abstain and the caller did not already force one. Returns
    {kind, cmd, backend, reason, abstained}. `cmd` and `backend` are None when the rule does not set them.
    """
    prompt = prompt or ""
    if kind:
        return {"kind": kind, "cmd": cmd, "backend": backend, "reason": "kind flag", "abstained": False}
    if cmd:
        return {"kind": "file", "cmd": cmd, "backend": backend, "reason": "--cmd", "abstained": False}
    if repo:
        return {"kind": "coding", "cmd": None, "backend": backend, "reason": "--repo", "abstained": False}
    hit = recipe(prompt)
    if hit:
        reason, built = hit
        return {"kind": "file", "cmd": built, "backend": backend, "reason": reason, "abstained": False}
    if CODING_RE.search(prompt):
        return {"kind": "coding", "cmd": None, "backend": backend, "reason": "rule:coding", "abstained": False}
    if LONG_RE.search(prompt) or len(prompt) >= LONG_CHARS:
        return {"kind": "long_context", "cmd": None, "backend": backend, "reason": "rule:long_context", "abstained": False}
    if RESEARCH_RE.search(prompt):
        return {"kind": "research", "cmd": None, "backend": backend, "reason": "rule:research", "abstained": False}
    return {"kind": "research", "cmd": None, "backend": backend or FREE_BACKEND,
            "reason": "rules abstained; free model only", "abstained": True}
