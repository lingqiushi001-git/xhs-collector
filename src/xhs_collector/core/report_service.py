from collections import Counter
from datetime import datetime, timezone

from ..contract import Code, CollectorError
from ..store import db


def summarize(conn, profile, run_id=None, *, timezone_name="Asia/Shanghai", daily_cap=36):
    result = {
        "initialized": conn is not None, "collection": {}, "quality": {},
        "backlog": {"video": 0, "image": 0}, "oldest_pending_seconds": {"video": None, "image": None},
        "missing_document_links": 0, "pending_publications": 0, "budget": None, "run": None,
    }
    if conn is None:
        return result
    entries = db.notes(conn, profile)
    result["collection"] = dict(Counter(row["status"] for row in entries))
    result["quality"] = dict(Counter(row["quality_status"] for row in entries))
    now = datetime.now(timezone.utc)
    for row in entries:
        quality = row["quality_status"]
        if quality == "done" and not row["document_path"]:
            result["missing_document_links"] += 1
        if quality in ("pending", "needs_review") and row["status"] == "active":
            kind = row["note_type"]
            result["backlog"][kind] += 1
            try:
                age = max(0, int((now - datetime.fromisoformat(row["first_seen_at"])).total_seconds()))
            except (TypeError, ValueError):
                raise CollectorError(Code.STATE_CORRUPTED, "INVALID_STATE_TIMESTAMP") from None
            result["oldest_pending_seconds"][kind] = max(result["oldest_pending_seconds"][kind] or 0, age)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= 2:
        result["pending_publications"] = conn.execute(
            "SELECT COUNT(*) FROM publication WHERE profile = ? AND payload IS NOT NULL", (profile,),
        ).fetchone()[0]
        if run_id:
            row = conn.execute(
                """SELECT run_id, state, collected, pages, finished_at FROM sync_runs
                WHERE profile = ? AND run_id = ?""", (profile, run_id),
            ).fetchone()
            result["run"] = dict(row) if row else None
    if version >= 4:
        result["budget"] = db.budget_status(conn, profile, db.budget_date(timezone_name, now), daily_cap)
        result["pending_publications"] += conn.execute(
            """SELECT COUNT(*) FROM publish_state p JOIN content_state s USING (profile, note_id)
            WHERE p.profile = ? AND (p.ledger_md IS NULL OR p.ledger_xlsx IS NULL)
            AND (p.draft_md IS NOT NULL OR s.quality_status = 'confirmed_unavailable')
            AND NOT EXISTS (
                SELECT 1 FROM publication WHERE profile = ? AND kind = 'ledger_md' AND payload IS NOT NULL
            )""", (profile, profile),
        ).fetchone()[0]
        if run_id:
            row = conn.execute(
                """SELECT run_id, kind, state, processed, succeeded, failed, calls_used, finished_at
                FROM dispatch_runs WHERE profile = ? AND run_id = ?""", (profile, run_id),
            ).fetchone()
            dispatch = dict(row) if row else None
            result["runs"] = {"sync": result["run"], "dispatch": dispatch}
            result["run"] = result["run"] or dispatch
    return result
