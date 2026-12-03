from enum import IntEnum
from uuid import uuid4

SCHEMA_VERSION = 1


class Code(IntEnum):
    OK = 0
    AUTH_REQUIRED = 10
    BROWSER_UNAVAILABLE = 11
    LOCK_BUSY = 12
    QUOTA_OR_RATELIMIT = 20
    SAFETY_GUARD_TRIPPED = 30
    PARTIAL_SUCCESS = 40
    CONFIG_INVALID = 50
    STATE_CORRUPTED = 51
    PERSIST_FAILED = 52
    PROVIDER_ERROR = 53


class CollectorError(Exception):
    def __init__(self, code, reason, *, retry_at=None):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.retry_at = retry_at


def envelope(profile="default"):
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": uuid4().hex,
        "profile": profile,
        "exit_code": 0,
        "code": "OK",
        "stop_reason": None,
        "retry_at": None,
        "stages": {"sync": None, "dispatch": None},
        "metrics": {},
    }
