import hashlib
import os
import re
import tempfile
import unicodedata
from pathlib import Path

from ..contract import Code, CollectorError
from ..platform.cloud_fs import is_placeholder


def _failure(reason):
    return CollectorError(Code.PERSIST_FAILED, reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _fold(value):
    return unicodedata.normalize("NFC", value).casefold()


def _check_conflicts(path, *, numbered=False):
    if is_placeholder(path) or any(is_placeholder(parent) for parent in path.parents):
        raise _failure("CLOUD_FILE_NOT_LOCAL")
    stem = _fold(path.stem)
    suffix = path.suffix.casefold()
    try:
        for sibling in path.parent.iterdir():
            if sibling.name == path.name or sibling.suffix.casefold() != suffix:
                continue
            other = _fold(sibling.stem)
            if numbered and re.fullmatch(r"-(?:[2-9]|[1-9][0-9]+)", other[len(stem):]) and other.startswith(stem):
                continue
            if other == stem or (other.startswith(stem) and other[len(stem):len(stem) + 1] in (
                "-", "_", ".", " ", "(",
            )):
                raise _failure("PUBLISH_CONFLICT_COPY")
    except FileNotFoundError:
        pass


def current_hash(path, shared, *, numbered=False):
    if path.is_symlink():
        raise _failure("PUBLISH_TARGET_SYMLINK")
    if shared:
        _check_conflicts(path, numbered=numbered)
    if path.exists():
        if not path.is_file():
            raise _failure("PUBLISH_TARGET_NOT_FILE")
        return file_digest(path)
    return None


def preflight(path, previous, target=None, *, shared=True, numbered=False):
    current = current_hash(path, shared, numbered=numbered)
    if current != previous and (target is None or current != target):
        raise _failure("PUBLISH_TARGET_CHANGED")
    return current


def atomic_write(path: Path, payload: bytes, verify=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if file_digest(temporary) != digest(payload):
            raise _failure("PUBLISH_TEMP_VERIFY_FAILED")
        if verify is not None:
            verify()
        os.replace(temporary, path)
        if os.name != "nt":
            try:
                descriptor = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            except OSError:
                # Some cloud filesystems support replacement but not directory fsync.
                pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def publish(path, payload, previous, target, *, shared=True, numbered=False):
    if digest(payload) != target:
        raise CollectorError(Code.STATE_CORRUPTED, "PUBLICATION_PAYLOAD_CHANGED")
    if preflight(path, previous, target, shared=shared, numbered=numbered) == target:
        return
    atomic_write(path, payload, lambda: preflight(path, previous, target, shared=shared, numbered=numbered))


def pending(conn, profile):
    return conn.execute(
        """SELECT * FROM publication WHERE profile = ? AND payload IS NOT NULL
        ORDER BY kind""", (profile,),
    ).fetchall()


def plan(conn, profile, targets, payloads):
    for kind, path in targets.items():
        row = conn.execute(
            "SELECT target_hash FROM publication WHERE profile = ? AND kind = ?", (profile, kind),
        ).fetchone()
        previous = row["target_hash"] if row else None
        preflight(path, previous, shared=kind != "snapshot")
        data = payloads[kind]
        conn.execute(
            """INSERT INTO publication(profile, kind, previous_hash, target_hash, payload)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(profile, kind) DO UPDATE SET previous_hash = excluded.previous_hash,
                target_hash = excluded.target_hash, payload = excluded.payload""",
            (profile, kind, previous, digest(data), data),
        )


def resume(conn, profile, targets):
    work = [item for item in pending(conn, profile) if item["kind"] != "draft"]
    if not work:
        return False
    kinds = {item["kind"] for item in work}
    if kinds not in ({"ledger_md", "ledger_xlsx"}, {"ledger_md", "ledger_xlsx", "snapshot"}) or not kinds <= targets.keys():
        raise CollectorError(Code.STATE_CORRUPTED, "PUBLICATION_PLAN_INCOMPLETE")
    for item in work:
        kind = item["kind"]
        preflight(targets[kind], item["previous_hash"], item["target_hash"], shared=kind != "snapshot")
    for item in work:
        kind = item["kind"]
        publish(targets[kind], item["payload"], item["previous_hash"], item["target_hash"],
                shared=kind != "snapshot")
    with conn:
        hashes = {item["kind"]: item["target_hash"] for item in work}
        conn.execute(
            "UPDATE publish_state SET ledger_md = ?, ledger_xlsx = ? WHERE profile = ?",
            (hashes["ledger_md"], hashes["ledger_xlsx"], profile),
        )
        conn.execute(
            """UPDATE publication SET payload = NULL, previous_hash = NULL
            WHERE profile = ? AND kind IN ('ledger_md', 'ledger_xlsx', 'snapshot')""",
            (profile,),
        )
        conn.execute(
            "UPDATE sync_runs SET state = 'published' WHERE profile = ? AND state = 'pending_publish'",
            (profile,),
        )
        conn.execute(
            "UPDATE dispatch_runs SET state = 'published' WHERE profile = ? AND state = 'pending_publish'",
            (profile,),
        )
    return True
