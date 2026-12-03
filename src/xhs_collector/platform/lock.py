import errno
import hashlib
import os
import sys
from contextlib import contextmanager

from ..contract import Code, CollectorError
from .paths import canonical_path


def lock_key(kind, path):
    digest = hashlib.sha256(os.fsencode(canonical_path(path))).hexdigest()
    return f"{kind}-{digest}.lock"


@contextmanager
def hold_lock(path, platform=None, driver=None, *, create=True):
    platform = sys.platform if platform is None else platform
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    try:
        stream = path.open("a+b" if create else "rb")
    except FileNotFoundError:
        if create:
            raise
        yield
        return
    with stream:
        if platform == "win32":
            if driver is None:
                import msvcrt as driver
            stream.seek(0)
            try:
                driver.locking(stream.fileno(), driver.LK_NBLCK, 1)
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                raise CollectorError(Code.LOCK_BUSY, "LOCK_IN_USE") from None
            try:
                yield
            finally:
                stream.seek(0)
                driver.locking(stream.fileno(), driver.LK_UNLCK, 1)
        else:
            if driver is None:
                import fcntl as driver
            try:
                driver.flock(stream.fileno(), driver.LOCK_EX | driver.LOCK_NB)
            except BlockingIOError:
                raise CollectorError(Code.LOCK_BUSY, "LOCK_IN_USE") from None
            try:
                yield
            finally:
                driver.flock(stream.fileno(), driver.LOCK_UN)


def profile_lock(paths):
    return hold_lock(paths.locks / lock_key("profile", paths.browser))
