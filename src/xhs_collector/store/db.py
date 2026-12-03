import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..contract import Code, CollectorError
from ..layout import relative_path

MIGRATIONS = (
    (
        """CREATE TABLE collect_state (
            profile TEXT NOT NULL, note_id TEXT NOT NULL,
            note_type TEXT NOT NULL CHECK(note_type IN ('video', 'image')),
            title TEXT NOT NULL, collected_at TEXT NOT NULL DEFAULT '',
            first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('active', 'missing_once', 'uncollected_or_invalid')),
            PRIMARY KEY(profile, note_id)
        ) WITHOUT ROWID""",
        """CREATE TABLE content_state (
            profile TEXT NOT NULL, note_id TEXT NOT NULL,
            raw_text_status TEXT NOT NULL DEFAULT 'pending', raw_source TEXT,
            summary_status TEXT NOT NULL DEFAULT 'pending', summary_source TEXT,
            summary_model TEXT, meta_status TEXT NOT NULL DEFAULT 'pending',
            content_hash TEXT, document_path TEXT,
            quality_status TEXT NOT NULL DEFAULT 'pending'
                CHECK(quality_status IN ('done', 'pending', 'needs_review', 'confirmed_unavailable')),
            PRIMARY KEY(profile, note_id),
            FOREIGN KEY(profile, note_id) REFERENCES collect_state(profile, note_id)
        ) WITHOUT ROWID""",
        """CREATE TABLE profile_auth (
            profile TEXT PRIMARY KEY, uid TEXT NOT NULL, verified_at TEXT NOT NULL
        ) WITHOUT ROWID""",
    ),
    (
        """CREATE TABLE publish_state (
            profile TEXT NOT NULL, note_id TEXT NOT NULL,
            draft_md TEXT, ledger_md TEXT, ledger_xlsx TEXT,
            PRIMARY KEY(profile, note_id),
            FOREIGN KEY(profile, note_id) REFERENCES collect_state(profile, note_id)
        ) WITHOUT ROWID""",
        """INSERT INTO publish_state(profile, note_id)
            SELECT profile, note_id FROM collect_state""",
        """CREATE TABLE publication (
            profile TEXT NOT NULL, kind TEXT NOT NULL, previous_hash TEXT,
            target_hash TEXT NOT NULL, payload BLOB,
            PRIMARY KEY(profile, kind)
        ) WITHOUT ROWID""",
        """CREATE TABLE sync_runs (
            profile TEXT NOT NULL, run_id TEXT NOT NULL, state TEXT NOT NULL,
            collected INTEGER NOT NULL, pages INTEGER NOT NULL, finished_at TEXT NOT NULL,
            PRIMARY KEY(profile, run_id)
        ) WITHOUT ROWID""",
        """CREATE TABLE output_binding (
            profile TEXT PRIMARY KEY, layout_hash TEXT NOT NULL
        ) WITHOUT ROWID""",
    ),
    (
        "ALTER TABLE collect_state ADD COLUMN author TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE collect_state ADD COLUMN xsec_token TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE collect_state ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0",
    ),
    (
        """CREATE TABLE daily_budget (
            profile TEXT NOT NULL, budget_date TEXT NOT NULL,
            used_calls INTEGER NOT NULL DEFAULT 0, reserved_calls INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL, PRIMARY KEY(profile, budget_date)
        ) WITHOUT ROWID""",
        """CREATE TABLE dispatch_state (
            profile TEXT NOT NULL, note_id TEXT NOT NULL,
            fail_count INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
            cooldown_until TEXT, updated_at TEXT NOT NULL, PRIMARY KEY(profile, note_id),
            FOREIGN KEY(profile, note_id) REFERENCES collect_state(profile, note_id)
        ) WITHOUT ROWID""",
        """CREATE TABLE channel_state (
            profile TEXT NOT NULL, channel TEXT NOT NULL, cooldown_until TEXT,
            consecutive_empty INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
            PRIMARY KEY(profile, channel)
        ) WITHOUT ROWID""",
        """CREATE TABLE dispatch_runs (
            profile TEXT NOT NULL, run_id TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL,
            processed INTEGER NOT NULL, succeeded INTEGER NOT NULL, failed INTEGER NOT NULL,
            calls_used INTEGER NOT NULL, finished_at TEXT NOT NULL, PRIMARY KEY(profile, run_id)
        ) WITHOUT ROWID""",
        """CREATE TABLE dispatch_breaker_fails (
            profile TEXT NOT NULL, channel TEXT NOT NULL, note_id TEXT NOT NULL,
            fail_count INTEGER, last_error TEXT, cooldown_until TEXT, updated_at TEXT,
            PRIMARY KEY(profile, channel, note_id),
            FOREIGN KEY(profile, note_id) REFERENCES collect_state(profile, note_id)
        ) WITHOUT ROWID""",
    ),
)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def database(path, *, readonly=False):
    if readonly and not path.is_file():
        if path.exists():
            raise CollectorError(Code.STATE_CORRUPTED, "STATE_PATH_NOT_FILE")
        yield None
        return
    try:
        if readonly:
            # A read-only SQLite handle can still create a shared-memory sidecar for WAL.
            with path.open("rb") as stream:
                stream.seek(18)
                journal_format = stream.read(2)
            if journal_format == b"\x02\x02":
                raise CollectorError(Code.STATE_CORRUPTED, "STATE_UNSUPPORTED_JOURNAL_MODE")
            conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise CollectorError(Code.STATE_CORRUPTED, "STATE_VERSION_UNSUPPORTED")
            if readonly:
                conn.execute("PRAGMA query_only = ON")
                if version == 0:
                    raise CollectorError(Code.STATE_CORRUPTED, "STATE_NOT_INITIALIZED")
            elif version < len(MIGRATIONS):
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    for number, migration in enumerate(MIGRATIONS[version:], version + 1):
                        for statement in migration:
                            conn.execute(statement)
                        conn.execute(f"PRAGMA user_version = {number}")
            yield conn
        finally:
            conn.close()
    except sqlite3.Error as error:
        kind = getattr(error, "sqlite_errorcode", 0) & 0xff
        detail = str(error).lower()
        if kind in (8, 10, 13, 14) or any(
            phrase in detail for phrase in ("readonly", "disk i/o", "disk is full", "unable to open")
        ):
            raise CollectorError(Code.PERSIST_FAILED, "STATE_WRITE_FAILED") from None
        if kind in (5, 6) or "database is locked" in detail:
            raise CollectorError(Code.LOCK_BUSY, "STATE_IN_USE") from None
        raise CollectorError(Code.STATE_CORRUPTED, "STATE_QUERY_FAILED") from None


def account(conn, profile):
    if conn is None:
        return None
    return conn.execute(
        "SELECT uid, verified_at FROM profile_auth WHERE profile = ?", (profile,)
    ).fetchone()


def bind_account(conn, profile, uid):
    current = account(conn, profile)
    if current and current["uid"] != uid:
        raise CollectorError(Code.SAFETY_GUARD_TRIPPED, "ACCOUNT_MISMATCH")
    with conn:
        conn.execute(
            """INSERT INTO profile_auth(profile, uid, verified_at) VALUES (?, ?, ?)
            ON CONFLICT(profile) DO UPDATE SET verified_at = excluded.verified_at""",
            (profile, uid, utc_now()),
        )


def notes(conn, profile):
    # Read-only reports can still open databases that have not migrated.
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    order = "c.sort_order ASC, " if version >= 3 else ""
    return conn.execute(
        f"""SELECT c.*, s.document_path, s.quality_status
        FROM collect_state c JOIN content_state s USING (profile, note_id)
        WHERE c.profile = ? ORDER BY {order}c.first_seen_at DESC, c.note_id ASC""", (profile,)
    ).fetchall()


def merge_notes(conn, profile, items, mode, timestamp):
    items = tuple(items)
    min_order = conn.execute(
        "SELECT MIN(sort_order) FROM collect_state WHERE profile = ?", (profile,),
    ).fetchone()[0]
    if mode == "full":
        start_order = 0
        conn.execute(
            """UPDATE collect_state
            SET status = CASE WHEN status = 'active' THEN 'missing_once' ELSE status END,
                sort_order = sort_order + ?
            WHERE profile = ?""",
            (max(0, len(items) - (min_order or 0)), profile),
        )
    else:
        start_order = min_order - len(items) if min_order is not None else 0
    for sort_order, note in enumerate(items, start=start_order):
        conn.execute(
            """INSERT INTO collect_state
            (profile, note_id, note_type, title, collected_at, first_seen_at, last_seen_at,
             status, author, xsec_token, sort_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            ON CONFLICT(profile, note_id) DO UPDATE SET note_type = excluded.note_type,
                title = CASE WHEN excluded.title <> '' THEN excluded.title ELSE title END,
                collected_at = CASE WHEN excluded.collected_at <> '' THEN excluded.collected_at ELSE collected_at END,
                author = CASE WHEN excluded.author <> '' THEN excluded.author ELSE author END,
                xsec_token = CASE WHEN excluded.xsec_token <> '' THEN excluded.xsec_token ELSE xsec_token END,
                last_seen_at = excluded.last_seen_at, status = 'active', sort_order = excluded.sort_order""",
            (profile, note["note_id"], note["note_type"], note["title"], note["collected_at"],
             timestamp, timestamp, note.get("author", ""), note.get("xsec_token", ""), sort_order),
        )
        identity = profile, note["note_id"]
        conn.execute("INSERT OR IGNORE INTO content_state(profile, note_id) VALUES (?, ?)", identity)
        conn.execute("INSERT OR IGNORE INTO publish_state(profile, note_id) VALUES (?, ?)", identity)


def budget_date(timezone_name, now=None):
    return (datetime.now(timezone.utc) if now is None else now).astimezone(
        ZoneInfo(timezone_name),
    ).date().isoformat()


def _budget_counts(conn, profile, day):
    row = conn.execute(
        "SELECT used_calls, reserved_calls FROM daily_budget WHERE profile = ? AND budget_date = ?",
        (profile, day),
    ).fetchone()
    counts = tuple(row) if row else (0, 0)
    if any(type(count) is not int or count < 0 for count in counts):
        raise CollectorError(Code.STATE_CORRUPTED, "BUDGET_CORRUPTED")
    return counts


def budget_status(conn, profile, budget_date, daily_cap):
    used, reserved = _budget_counts(conn, profile, budget_date)
    return {
        "budget_date": budget_date, "daily_cap": daily_cap, "used_calls": used,
        "reserved_calls": reserved, "remaining_calls": max(0, daily_cap - used - reserved),
    }


def reserve_call(conn, profile, budget_date, daily_cap):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not budget_status(conn, profile, budget_date, daily_cap)["remaining_calls"]:
            return False
        conn.execute(
            """INSERT INTO daily_budget(profile, budget_date, reserved_calls, updated_at)
            VALUES (?, ?, 1, ?) ON CONFLICT(profile, budget_date) DO UPDATE SET
            reserved_calls = reserved_calls + 1, updated_at = excluded.updated_at""",
            (profile, budget_date, utc_now()),
        )
    return True


def _settle_call(conn, profile, day, used):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _, reserved = _budget_counts(conn, profile, day)
        if not reserved:
            raise CollectorError(Code.STATE_CORRUPTED, "BUDGET_CORRUPTED")
        conn.execute(
            """UPDATE daily_budget SET reserved_calls = reserved_calls - 1,
            used_calls = used_calls + ?, updated_at = ? WHERE profile = ? AND budget_date = ?""",
            (used, utc_now(), profile, day),
        )


def release_call(conn, profile, budget_date):
    _settle_call(conn, profile, budget_date, 0)


def commit_call(conn, profile, budget_date):
    _settle_call(conn, profile, budget_date, 1)


def channel_state(conn, profile, channel):
    return conn.execute(
        "SELECT * FROM channel_state WHERE profile = ? AND channel = ?", (profile, channel),
    ).fetchone()


def set_channel_state(conn, profile, channel, *, cooldown_until=None, consecutive_empty=0):
    conn.execute(
        """INSERT INTO channel_state VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(profile, channel) DO UPDATE SET cooldown_until = excluded.cooldown_until,
        consecutive_empty = excluded.consecutive_empty, updated_at = excluded.updated_at""",
        (profile, channel, cooldown_until, consecutive_empty, utc_now()),
    )


def clear_channel_state(conn, profile, channel):
    conn.execute("DELETE FROM channel_state WHERE profile = ? AND channel = ?", (profile, channel))
    conn.execute("DELETE FROM dispatch_breaker_fails WHERE profile = ? AND channel = ?", (profile, channel))


def bump_dispatch_fail(conn, profile, note_id, reason):
    conn.execute(
        """INSERT INTO dispatch_state(profile, note_id, fail_count, last_error, updated_at)
        VALUES (?, ?, 1, ?, ?) ON CONFLICT(profile, note_id) DO UPDATE SET
        fail_count = CASE
            WHEN (dispatch_state.last_error = 'NOTE_UNAVAILABLE') <>
                 (excluded.last_error = 'NOTE_UNAVAILABLE') THEN 1 ELSE fail_count + 1 END,
        last_error = excluded.last_error, updated_at = excluded.updated_at""",
        (profile, note_id, reason, utc_now()),
    )
    return conn.execute(
        "SELECT fail_count FROM dispatch_state WHERE profile = ? AND note_id = ?", (profile, note_id),
    ).fetchone()[0]


def remember_dispatch_fail(conn, profile, channel, note_id):
    conn.execute(
        """INSERT OR IGNORE INTO dispatch_breaker_fails
        SELECT ?, ?, ?, s.fail_count, s.last_error, s.cooldown_until, s.updated_at
        FROM (SELECT 1) LEFT JOIN dispatch_state s ON s.profile = ? AND s.note_id = ?""",
        (profile, channel, note_id, profile, note_id),
    )


def rollback_dispatch_fails(conn, profile, note_ids, *, channel="dd"):
    for note_id in dict.fromkeys(note_ids):
        previous = conn.execute(
            """SELECT fail_count, last_error, cooldown_until, updated_at FROM dispatch_breaker_fails
            WHERE profile = ? AND channel = ? AND note_id = ?""", (profile, channel, note_id),
        ).fetchone()
        if previous is not None:
            reset_dispatch_fail(conn, profile, note_id)
            if previous["fail_count"] is not None:
                conn.execute("INSERT INTO dispatch_state VALUES (?, ?, ?, ?, ?, ?)",
                             (profile, note_id, *previous))
        else:
            conn.execute(
                """UPDATE dispatch_state SET fail_count = fail_count - 1, updated_at = ?
                WHERE profile = ? AND note_id = ? AND fail_count > 0""", (utc_now(), profile, note_id),
            )


def reset_dispatch_fail(conn, profile, note_id):
    conn.execute("DELETE FROM dispatch_state WHERE profile = ? AND note_id = ?", (profile, note_id))


def content_record(conn, profile, note_id):
    return conn.execute(
        """SELECT c.*, s.raw_text_status, s.raw_source, s.summary_status, s.summary_source,
        s.summary_model, s.meta_status, s.content_hash, s.document_path, s.quality_status, p.draft_md
        FROM collect_state c JOIN content_state s USING (profile, note_id)
        JOIN publish_state p USING (profile, note_id)
        WHERE c.profile = ? AND c.note_id = ?""", (profile, note_id),
    ).fetchone()


def dispatch_candidates(conn, profile):
    return conn.execute(
        """SELECT c.*, s.raw_text_status, s.raw_source, s.summary_status, s.summary_source,
        s.summary_model, s.meta_status, s.content_hash, s.document_path, s.quality_status, p.draft_md
        FROM collect_state c JOIN content_state s USING (profile, note_id)
        JOIN publish_state p USING (profile, note_id)
        WHERE c.profile = ? AND c.status = 'active' AND s.quality_status IN ('pending', 'needs_review')
        ORDER BY c.sort_order ASC, c.first_seen_at DESC, c.note_id ASC""", (profile,),
    ).fetchall()


def update_content_state(conn, profile, note_id, *, quality_status, raw_text_status="pending",
                         raw_source=None, summary_status="pending", summary_source=None,
                         summary_model=None, meta_status="pending", content_hash=None, document_path=None):
    if document_path:
        document_path = relative_path(document_path).as_posix()
    conn.execute(
        """UPDATE content_state SET quality_status = ?, raw_text_status = ?, raw_source = ?,
        summary_status = ?, summary_source = ?, summary_model = ?, meta_status = ?,
        content_hash = ?, document_path = ? WHERE profile = ? AND note_id = ?""",
        (quality_status, raw_text_status, raw_source, summary_status, summary_source, summary_model,
         meta_status, content_hash, document_path, profile, note_id),
    )


def record_dispatch_run(conn, profile, run_id, kind, state, metrics):
    conn.execute(
        "INSERT INTO dispatch_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (profile, run_id, kind, state, metrics["processed"], metrics["succeeded"],
         metrics["failed"], metrics["calls_used"], utc_now()),
    )
