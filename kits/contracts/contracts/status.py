#!/usr/bin/env python3
"""Status contract: every task ends with one line, `STATUS: COMPLETE|PARTIAL|BLOCKED|FAILED - reason`.

A missing status line counts as not done. Only COMPLETE is success; anything else (including no line at all) is a
failure that must be reported to whoever asked. Reads text on stdin or from a file; exit code 0 only for COMPLETE.
The switchboard's `SB-STATUS:` line is the same contract and is accepted as is.

  status.py RESULT.md
  echo "STATUS: PARTIAL - 3 of 5 done" | status.py -
"""
import re
import sys

LABELS = ('COMPLETE', 'PARTIAL', 'BLOCKED', 'FAILED')
STATUS_RE = re.compile(r'^[\s>*_`#-]*(?:SB-)?STATUS:?[\s*_`]*(COMPLETE|PARTIAL|BLOCKED|FAILED)\b[\s*_`]*(?:[-:\u2014\u2013]+\s*)?(.*)$',
                       re.I | re.M)


def parse(text):
    """(LABEL, reason) from the LAST status line, or (None, None) when there is none."""
    found = list(STATUS_RE.finditer(text or ''))
    if not found:
        return None, None
    m = found[-1]
    return m.group(1).upper(), m.group(2).strip()


def verdict(text):
    """('ok'|'not_ok'|'unverified', label, reason). A missing line is 'unverified', never 'ok'."""
    label, reason = parse(text)
    if label is None:
        return 'unverified', None, 'no status line in the result'
    return ('ok' if label == 'COMPLETE' else 'not_ok'), label, reason


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    text = sys.stdin.read() if argv[0] == '-' else open(argv[0]).read()
    state, label, reason = verdict(text)
    print(f'{state}: {label or "NONE"} {reason or ""}'.strip())
    return 0 if state == 'ok' else 1


if __name__ == '__main__':
    sys.exit(main())
