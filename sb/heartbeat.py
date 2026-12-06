"""Worker heartbeat: atomic write, tolerant read. No AI.
The supervisor runs `python3 -m sb.heartbeat check PATH MAX_AGE_S`: exit 1 = stale or missing (kill the worker),
exit 0 = alive. Prints the age in seconds. An empty or partial read is retried and then falls back to the file mtime,
so a read that races a write can never look like a 1.79e9 s stale heartbeat (15 false kills, 12-17 Oct)."""
import os, sys, time
from .fsutil import write_text_atomic


def write(path, now=None):
    write_text_atomic(path, str(now or time.time()))


def _parse(s, now):
    try:
        ts = float(s)
    except ValueError:
        return None
    return ts if 1e9 < ts < now + 86400 else None  # a truncated "17921" parses but is not a real timestamp


def read(path, retries=3, delay=0.5, now=None):
    """Heartbeat timestamp, or None if the file is missing."""
    for i in range(retries):
        try:
            with open(path) as f:
                ts = _parse(f.read().strip(), now or time.time())
        except FileNotFoundError:
            return None
        if ts is not None:
            return ts
        if i < retries - 1:
            time.sleep(delay)
    try:  # still unreadable: the write itself proves the worker is alive
        return os.stat(path).st_mtime
    except FileNotFoundError:
        return None


def age(path, now=None, **kw):
    ts = read(path, **kw)
    return None if ts is None else (now or time.time()) - ts


def main(argv):
    if len(argv) != 4 or argv[1] != "check":
        print("usage: python3 -m sb.heartbeat check PATH MAX_AGE_S", file=sys.stderr); return 2
    a = age(argv[2])
    print("missing" if a is None else int(a))
    return 1 if a is None or a > float(argv[3]) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
