"""Atomic file writes shared by every writer of state/ (unique temp name + os.replace, optional flock)."""
import json, os, tempfile, fcntl
from contextlib import contextmanager


@contextmanager
def flocked(lock_path):
    """Exclusive fcntl lock on lock_path (works across threads and processes)."""
    with open(lock_path, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def write_text_atomic(path, text):
    """Write via mkstemp in the same dir, then os.replace. Readers never see a partial file."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        try:  # mkstemp is 0600; keep the target's mode (default 0644) so other readers are unaffected
            os.fchmod(fd, os.stat(path).st_mode & 0o777)
        except FileNotFoundError:
            os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json_atomic(path, obj, **dump_kw):
    write_text_atomic(path, json.dumps(obj, **dump_kw))
