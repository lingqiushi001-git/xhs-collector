import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable, Protocol
from zoneinfo import ZoneInfo

from ..config import validate_max_pages
from ..contract import Code, CollectorError
from ..platform.cdp import validate_uid
from ..platform.secrets import redact
from ..store import db, publisher
from .output_service import OutputService
from .quality_gate import without_private_value

_NOTE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_RUN_ID = re.compile(r"[a-f0-9]{32}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u200b\ud800-\udfff\ufffe\uffff]")


class Fetcher(Protocol):
    def identify(self) -> str:
        ...

    def pages(self) -> Iterable[Mapping]:
        ...


def _guard(reason):
    return CollectorError(Code.SAFETY_GUARD_TRIPPED, reason)


def _date(value):
    try:
        if type(value) in (int, float):
            seconds = value / 1000 if value > 100_000_000_000 else value
            return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")
        if isinstance(value, str) and value:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        pass
    return ""


def _author(card, raw):
    for source in (card, raw):
        user = source.get("user")
        nickname = user.get("nickname") if isinstance(user, Mapping) else None
        if isinstance(nickname, str):
            cleaned = _CONTROL.sub("", nickname).strip()
            if cleaned:
                return redact(cleaned)[:256]
    return ""


def _token(raw, card):
    for source in (raw, card):
        value = source.get("xsec_token")
        if isinstance(value, str):
            cleaned = "".join(_CONTROL.sub("", line) for line in value.splitlines()).strip()
            if cleaned:
                return cleaned
    return ""


def _normalized_notes(page):
    if not isinstance(page, Mapping):
        raise _guard("INVALID_PAGE")
    fields = [page[key] for key in ("notes", "note_list") if key in page]
    if not fields or any(not isinstance(field, list) for field in fields):
        raise _guard("INVALID_PAGE")
    for field in fields:
        for raw in field:
            if not isinstance(raw, Mapping):
                raise _guard("INVALID_NOTE")
            card = raw.get("note_card", raw)
            if not isinstance(card, Mapping):
                raise _guard("INVALID_NOTE")
            note_id = card.get("note_id") or raw.get("note_id") or card.get("id") or raw.get("id")
            if not isinstance(note_id, str) or not _NOTE_ID.fullmatch(note_id):
                raise _guard("INVALID_NOTE_ID")
            note_type = card.get("type") or raw.get("type") or card.get("note_type") or raw.get("note_type")
            if note_type not in ("video", "normal", "image", None):
                raise _guard("INVALID_NOTE_TYPE")
            title = card.get("display_title") or card.get("title") or ""
            if not isinstance(title, str):
                raise _guard("INVALID_NOTE_TITLE")
            token = _token(raw, card)
            yield {
                "note_id": note_id,
                "note_type": "image" if note_type == "normal" else note_type,
                "title": _CONTROL.sub(" ", redact(without_private_value(title, token))).strip()[:2048],
                "collected_at": _date(raw.get("collected_at") or raw.get("collected_time")),
                "author": without_private_value(_author(card, raw), token),
                "xsec_token": token,
            }


def _capture(fetcher, known, mode, notes, stats, max_pages=None):
    seen_pages = set()
    seen_cursors = set()
    known_streak = 0
    for page in fetcher.pages():
        stats["pages"] += 1
        incoming = list(_normalized_notes(page))
        ids = frozenset(note["note_id"] for note in incoming)
        has_more = page.get("has_more")
        if type(has_more) is not bool:
            raise _guard("MISSING_PAGINATION_STATUS")
        cursor = page.get("cursor")
        if cursor is not None and not isinstance(cursor, (str, int)):
            raise _guard("INVALID_PAGE_CURSOR")
        if (ids and ids in seen_pages) or (has_more and cursor and cursor in seen_cursors):
            raise _guard("REPEATED_PAGE")
        if has_more and not ids:
            raise _guard("EMPTY_INTERMEDIATE_PAGE")
        seen_pages.add(ids)
        if has_more and cursor:
            seen_cursors.add(cursor)
        for note in incoming:
            existing = notes.get(note["note_id"])
            if existing is None:
                notes[note["note_id"]] = note
            else:
                for field in ("title", "collected_at", "note_type", "author", "xsec_token"):
                    if not existing[field]:
                        existing[field] = note[field]
        if max_pages is not None and stats["pages"] >= max_pages:
            return "early_stop_max_pages"
        if not has_more:
            return "complete"
        known_streak = known_streak + 1 if ids and ids <= known else 0
        if mode == "incremental" and known_streak == 3:
            return "early_stop_known_pages"
    raise _guard("CAPTURE_NOT_COMPLETE")


def _snapshot(notes, run_id, mode, outcome, stats):
    public_notes = [{key: value for key, value in note.items() if key != "xsec_token"}
                    for note in notes.values()]
    return (json.dumps(
        {"schema_version": 1, "run_id": run_id, "mode": mode, "outcome": outcome,
         "pages": stats["pages"], "notes": public_notes},
        ensure_ascii=False, allow_nan=False, indent=2,
    ) + "\n").encode("utf-8")


class SyncService:
    def __init__(self, config, conn):
        self.config = config
        self.conn = conn
        self.profile = config.paths.profile
        self.layout = config.layout
        self.paths = config.paths

        self.output = OutputService(config, conn)

    def resume(self):
        resumed = self.output.resume()
        return self.output.flush() or resumed

    def _record(self, run_id, status, notes, stats):
        self.conn.execute(
            "INSERT INTO sync_runs VALUES (?, ?, ?, ?, ?, ?)",
            (self.profile, run_id, status, len(notes), stats["pages"], db.utc_now()),
        )

    def sync(self, fetcher: Fetcher, run_id, metrics, *, max_pages=None):
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError("invalid run identifier")
        mode = self.config.values["sync"]["default_mode"]
        validate_max_pages(max_pages, mode)
        self.output.binding()
        existing = {row["note_id"]: row for row in db.notes(self.conn, self.profile)}
        known = {key for key, row in existing.items() if row["status"] == "active"}
        historical = sum(row["status"] != "uncollected_or_invalid" for row in existing.values())
        captured = {}
        metrics.update(pages=0, captured=0, historical=historical, mode=mode)
        current = db.account(self.conn, self.profile)
        if current is None:
            raise CollectorError(Code.AUTH_REQUIRED, "PROFILE_NOT_BOUND")
        candidate = self.paths.snapshots / f"candidate-{run_id}.json"

        try:
            validate_uid(current["uid"], fetcher.identify())
            capture_end = _capture(fetcher, known, mode, captured, metrics, max_pages)
            for note in captured.values():
                old = existing.get(note["note_id"])
                if note["note_type"] is None:
                    note["note_type"] = old["note_type"] if old else "image"
                if old and old["xsec_token"]:
                    for field in ("title", "author"):
                        note[field] = without_private_value(note[field], old["xsec_token"])
            data = _snapshot(captured, run_id, mode, capture_end, metrics)
            publisher.atomic_write(candidate, data)
            if not captured and existing:
                raise _guard("EMPTY_WITH_HISTORY")
            ratio = Decimal(str(self.config.values["sync"]["safety_min_ratio"]))
            if mode == "full" and historical and len(captured) < historical * ratio:
                raise _guard("BELOW_HISTORY_THRESHOLD")
        except CollectorError as error:
            metrics["captured"] = len(captured)
            publisher.atomic_write(candidate, _snapshot(captured, run_id, mode, error.reason, metrics))
            with self.conn:
                self._record(run_id, error.code.name, captured, metrics)
            raise

        metrics.update(captured=len(captured), new=len(captured.keys() - existing.keys()),
                       capture_end=capture_end)
        timestamp = db.utc_now()
        sync_time = datetime.fromisoformat(timestamp).astimezone(
            ZoneInfo(self.config.values["runtime"]["timezone"]),
        ).strftime("%Y-%m-%d %H:%M:%S")
        with self.conn:
            self.output.preflight_ledgers()
            db.merge_notes(self.conn, self.profile, captured.values(), mode, timestamp)
            self.output.bind()
            self.conn.execute(
                "UPDATE profile_auth SET verified_at = ? WHERE profile = ?",
                (timestamp, self.profile),
            )
            publisher.plan(self.conn, self.profile, self.output.targets(snapshot=True), {
                **self.output.ledger_payloads(sync_time=sync_time), "snapshot": data,
            })
            self._record(run_id, "pending_publish", captured, metrics)
        self.resume()
