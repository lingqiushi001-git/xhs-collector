import json
import os
from contextlib import contextmanager
from pathlib import Path

from ..contract import Code, CollectorError
from ..platform.lock import hold_lock
from ..platform.paths import canonical_path, valid_profile
from . import publisher


def conflict_error():
    return CollectorError(Code.CONFIG_INVALID, "OUTPUT_DIR_OWNED_BY_OTHER_PROFILE")


def _claims(directory):
    if directory.is_symlink():
        raise CollectorError(Code.STATE_CORRUPTED, "OUTPUT_OWNERS_DIRECTORY_INVALID")
    try:
        records = list(directory.iterdir())
    except FileNotFoundError:
        return
    for record in records:
        if record.suffix != ".json":
            continue
        try:
            if record.is_symlink() or not record.is_file():
                raise ValueError("invalid owner file")
            data = json.loads(record.read_text("utf-8"))
            profile = data["profile"]
            root = Path(data["canonical_root"])
            if not valid_profile(profile) or profile != record.stem or not root.is_absolute():
                raise ValueError("invalid owner record")
        except (KeyError, TypeError, ValueError):
            raise CollectorError(Code.STATE_CORRUPTED, "OUTPUT_OWNER_RECORD_INVALID") from None
        yield profile, root


def conflicts(paths, root):
    root = canonical_path(root)
    with hold_lock(paths.locks / "owners.lock", create=False):
        return any(other != paths.profile and (root.is_relative_to(claim) or claim.is_relative_to(root))
                   for other, claim in _claims(paths.owners))


@contextmanager
def register(paths, root):
    root = canonical_path(root)
    with hold_lock(paths.locks / "owners.lock"):
        current = None
        for other, claim in _claims(paths.owners):
            if other == paths.profile:
                current = claim
            elif root.is_relative_to(claim) or claim.is_relative_to(root):
                raise conflict_error()
        # Let the caller validate the existing publication binding before replacing a claim.
        changing = current != root
        yield changing
        if changing:
            record = {
                "profile": paths.profile,
                "canonical_root": str(root),
                "root_hash": publisher.digest(os.fsencode(root)),
            }
            payload = (json.dumps(record, indent=2) + "\n").encode("utf-8")
            publisher.atomic_write(paths.owners / f"{paths.profile}.json", payload)
