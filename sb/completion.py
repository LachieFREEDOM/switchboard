"""Completion contract + result classifier (added after a job ended done-but-BLOCKED with no alert). No AI.

Every wrapped prompt ends with CONTRACT_FOOTER. The backend must finish with one line
    SB-STATUS: COMPLETE | PARTIAL | BLOCKED | FAILED — <one-line reason>
verdict() maps it to a job status: COMPLETE -> done; PARTIAL/BLOCKED -> blocked; FAILED -> failed; missing -> unverified.
Before this, exit code 0 meant "done" even when RESULT.md said BLOCKED (95 of 749 done jobs in one audit), and nobody was alerted.

classify() puts a non-complete result into one root-cause category (regex, first match wins). Shared by the worker
alert, the optional notify hook and tools/job_audit.py, and used as the lesson category in an external lessons register.
"""
import os
import re
from .paths import WORKSPACE, default_root

CONTRACT_FOOTER = """
- Completion contract (mandatory): the LAST line of your final answer must be exactly one of
  SB-STATUS: COMPLETE — <one-line reason>
  SB-STATUS: PARTIAL — <what is left undone>
  SB-STATUS: BLOCKED — <what blocked you, e.g. could not write /path>
  SB-STATUS: FAILED — <why>
  Use COMPLETE only if every deliverable was actually done and verified. A missing line is treated as unverified and alerts.
"""

STATUS_RE = re.compile(r"^[\s>*_`#-]*SB-STATUS:?[\s*_`]*(COMPLETE|PARTIAL|BLOCKED|FAILED)\b[\s*_`]*(?:[—–:-]+\s*)?(.*)$",
                       re.I | re.M)
TO_STATUS = {"COMPLETE": "done", "PARTIAL": "blocked", "BLOCKED": "blocked", "FAILED": "failed"}
NOT_OK = ("blocked", "unverified", "failed", "cancelled")  # terminal statuses that must alert


def parse(text):
    """Read the final SB-STATUS footer, retaining legacy case, Markdown and separator tolerance."""
    found = list(STATUS_RE.finditer(text or ""))
    if not found:
        return None, None
    if (text or "")[found[-1].end():].strip():
        return None, None
    label, reason = found[-1].groups()
    return label.upper(), reason.strip().strip("*_`").strip()[:300]


def verdict(text):
    """(job_status, LABEL|None, reason). Missing line -> 'unverified'."""
    label, reason = parse(text)
    if label is None:
        return "unverified", None, "no SB-STATUS line in the result"
    return TO_STATUS[label], label, reason or label.lower()


# --- result classifier (Part A audit + lessons category) -------------------------------------------------------
# Strong "this did not get done" signals for results with no SB-STATUS line (legacy jobs).
BLOCK_RE = re.compile(
    r"(\bBLOCKED\b|\bblocked (by|on|before|at)\b|^\W*(status|result|outcome)\W+\s*(blocked|partial|failed|not done|stopped)"
    r"|\bcould not (write|access|complete|finish|reach|deploy|create|update|run|publish|apply|install|edit)\b"
    r"|\bunable to (write|access|complete|finish|reach|deploy|create|update|run|publish|apply|install|edit)\b"
    r"|\b(was|were) not (completed|done|deployed|published|applied|written|created)\b"
    r"|\bdid not (complete|finish|deploy|publish|apply)\b|\bstopp(ed|ing) (before|without|here)\b"
    r"|\bread-only file ?system\b|\bnot writable\b|\bpermission denied\b|\boperation not permitted\b"
    r"|\bPARTIAL\b|\bpartially (done|complete|completed)\b|\bno deployment\b)", re.I | re.M)
# Phrases that contain a block word but mean the opposite (regex false positives in an audit scan).
FALSE_POS_RE = re.compile(
    r"\b(not blocked|no(thing)? block(ed|ers?)|blockers?:\s*(none|n/?a|-)|unblock\w*|blocked:\s*(none|no)\b"
    r"|without being blocked|sandbox(ed)? (test|mode|account|environment|api)|could not (reproduce|find any (issue|problem)s?))",
    re.I)

# An explicit "Status: DONE / done_with_findings" in the head is the agent's own verdict (relay envelopes).
HEAD_DONE_RE = re.compile(r"^\W*(status|result)\W*:?\W*(done|complete|completed|done_with_findings|ok|success)\b(?![^\n]{0,40}(blocked|partial))",
                          re.I | re.M)

CATEGORIES = [  # (category, regex) first match wins; order matters
    ("sandbox_write", r"write boundary|cannot write to|writes are (allowed|permitted) only|only permits writes|filesystem (policy|permissions)"
                      r"|user-scope writes prohibited|writable (paths|roots|root|dir)|permitted (write|writable) (area|roots?|paths?)|is read-only|\.git[^.\n]{0,20}read-only"
                      r"|outside (the|this) (session|permitted)|outside (the|this) (job|sandbox|workspace)"
                      r"|read-only file ?system|not writable|sandbox\w* (could|can|cannot|blocked|only|prevent|restrict|denied)"
                      r"|could not write|unable to write|operation not permitted|permission denied(?! \(publickey)|\bEACCES\b|\bEROFS\b"),
    ("connector_only", r"for parent: connector writes|no (notion|slack|gmail|connector)|connector[- ]only|needs? (a |the )?connector"
                       r"|(notion|slack|gmail|google drive|calendar)[^.\n]{0,40}(not available|unavailable|cannot|can't|no access)"),
    ("sandbox_network", r"dns resolution|sandbox dns|shell dns|socket permissions|network (access )?(is )?(disabled|blocked|unavailable)"
                        r"|no network|robot verification|captcha"),
    ("secrets_auth", r"not signed in|bsm (key )?(retrieval|lookup)? ?(failed|fails|unavailable)|bsm retrieval fails|\(publickey\)|missing access token|loggedin\W+false|bws_access_token|secret[^.\n]{0,30}(missing|not (set|found|available))"
                     r"|credential\w*[^.\n]{0,30}(missing|not (set|found|available)|absent)|\b401\b|\b403\b|unauthori[sz]ed"
                     r"|api key[^.\n]{0,20}(missing|not set)|token[^.\n]{0,20}(missing|expired|not set|absent)|auth(entication)? (error|failed)"),
    ("quota", r"\bquota\b|rate.?limit|usage limit|\b429\b|capacity (error|reached)|out of credits|daily cap"),
    ("timeout_steplimit", r"\btimed? ?out\b|\btimeout\b|deadline|max(imum)?[- ]turns|turn limit|step limit|ran out of (time|turns)"
                          r"|wall[- ]time|stopReason=cancel"),
    ("worker_restart", r"worker (error|crash)|worker crashed|traceback \(most recent|stale heartbeat|recovered"),
    ("fallback_exhausted", r"all backends failed|every backend failed|no research backend has headroom"),
    ("script_error", r"- script: error|exit \d+\)|empty output"),
    ("safety_stop", r"paid/metered|metered api|needs? (operator|human|owner|your)? ?(approval|sign-?off|confirmation)|awaiting (approval|confirmation)"
                    r"|approval (required|needed)|did not (deploy|send|publish|push)[^.\n]{0,40}(rule|safety|approval)"
                    r"|for safety|per (the )?rules?|not authori[sz]ed to|requires? (explicit )?approval|rule \d+"),
    ("missing_input", r"no such file|not found|does not exist|missing (input|file|repo|path)|could not find|cannot find|ambiguous"
                      r"|unclear|which (one|repo)|need(s|ed)? (more )?(info|clarification)"),
]
CATEGORIES.append(("agent_failure", r"\brelay\b|agent:|\bstudio\b|\bargus\b|\bprobe\b|envelope|inbound"))
CATEGORIES = [(c, re.compile(r, re.I)) for c, r in CATEGORIES]


def classify(text, meta=None):
    """Root-cause category for a non-complete result. 'wrong_workdir' wins over sandbox_write when the job ran in its
    default job dir but the result talks about another /workspace path."""
    t = text or ""
    for cat, rx in CATEGORIES:
        if rx.search(t):
            if cat == "sandbox_write" and meta and _default_workdir(meta) and re.search(re.escape(WORKSPACE) + r"/(?!switchboard/jobs)", t):
                return "wrong_workdir"
            return cat
    for a in (meta or {}).get("attempts") or []:
        d = a.get("detail") or ""
        for cat, rx in CATEGORIES:
            if rx.search(d):
                return cat
    return "other"


def _default_workdir(meta):
    wd = meta.get("workdir") or ""
    return wd.endswith(os.path.join(meta.get("id", "?"), "work"))


def looks_blocked(text):
    """Legacy heuristic for results without a contract line: True when a strong block signal survives false-positive
    phrases. Only the head (first 1500 chars) and tail (last 1200) are read: that is where agents put the outcome."""
    t = text or ""
    window = t[:1500] + "\n" + t[-1200:]
    if HEAD_DONE_RE.search(t[:400]):
        return False
    cleaned = FALSE_POS_RE.sub(" ", window)
    return bool(BLOCK_RE.search(cleaned))


# --- preflight: writes outside the job dir ----------------------------------------------------------------------
HOME = os.path.expanduser("~")
PATH_RE = re.compile(r"(?<![\w.-])((?:" + re.escape(WORKSPACE) + "|" + re.escape(HOME) + r")/[A-Za-z0-9._/-]+)")


def writable_roots(prompt, workdir, job_dir, policy):
    """Top-level project dirs the prompt names (plus --workdir) that lie outside the job dir and inside
    policy.writable_roots.allowed_prefixes, minus .deny. Sorted, de-duplicated. Existing dirs only."""
    cfg = policy.get("writable_roots") or {}
    allowed = cfg.get("allowed_prefixes", [WORKSPACE + "/"])
    deny = set(cfg.get("deny", []))
    found = set()
    for m in PATH_RE.findall(prompt or ""):
        full = os.path.abspath(m.rstrip("./"))
        if full.startswith(os.path.abspath(job_dir)) or full.startswith(os.path.join(default_root(), "jobs")):
            continue
        found.add("/".join(full.split("/")[:3]))  # top-level project dir, e.g. /workspace/app
    if workdir:
        found.add(os.path.abspath(workdir))
    out = []
    for p in sorted(found):
        if not any(p.startswith(a) for a in allowed) or any(p == d or p.startswith(d.rstrip("/") + "/") for d in deny):
            continue
        if os.path.isdir(p) and p not in out:
            out.append(p)
    return out


# --- FX5 / FX6 (22 Nov 2026, AUTONOMY-GAPS.md) ----------------------------------------------------------------------
CLAIM_RE = re.compile(r"\b(?:wrote|written|created|saved|updated)\b[^/\n]{0,40}?((?:" + re.escape(WORKSPACE) + "|" + re.escape(HOME) + r"|/tmp)/[A-Za-z0-9._/-]+)", re.I)


def claimed_paths(text):
    """Absolute paths the result says it wrote ("wrote /x", "created `/y`", "saved to /z"). De-duplicated, in order."""
    out = []
    for m in CLAIM_RE.finditer(text or ""):
        p = m.group(1).rstrip(".,;:)/")
        if p and p not in out:
            out.append(p)
    return out


WORKER_LABEL = {"blocked": "PARTIAL", "unverified": "PARTIAL", "failed": "FAILED", "cancelled": "FAILED"}


def ensure_line(text, status, meta=None):
    """FX6: a non-done RESULT with no SB-STATUS line gets a worker-added one. Never changes the job status; done results
    are left alone (only the backend can claim COMPLETE; script/groq lines are added in the worker)."""
    if status not in WORKER_LABEL or parse(text)[0]:
        return text
    meta = meta or {}
    if status == "cancelled":
        reason = "cancelled by " + str(meta.get("cancelled_by") or "request")
    elif status == "unverified":
        reason = "no SB-STATUS line in the reply; result unverified"
    else:
        first = next((l.strip() for l in (text or "").splitlines() if l.strip()), "")
        reason = (meta.get("sb_status") or {}).get("reason") or first or status
    return (text or "").rstrip() + f"\n\nSB-STATUS: {WORKER_LABEL[status]} — {reason[:200]} (worker-added line)"
