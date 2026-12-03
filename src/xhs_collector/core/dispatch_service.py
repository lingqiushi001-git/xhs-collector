import math
import random
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time as midnight_time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from ..contract import Code, CollectorError
from ..platform.secrets import redact
from ..providers.asr_local import LocalASRProvider
from ..providers.llm_openai import OpenAICompatibleProvider
from ..store import db, publisher
from .output_service import OutputService
from .quality_gate import (
    Document, KINDS, evaluate_image, evaluate_sections, evaluate_video, private_url_value, without_private_value,
)

_CHANNEL = "dd"
_EXTRACT_REASONS = {
    "no_welcome", "no_input", "submit_failed", "cdp_interrupted", "DD_EMPTY",
    "DD_RESPONSE_TIMEOUT", "DD_SEND_UNCERTAIN", "DD_RATE_LIMITED", "PROVIDER_NOT_ENABLED_P4",
}
_SUMMARY_REASONS = {
    "SUMMARY_DISABLED", "LLM_NOT_CONFIGURED", "LLM_AUTH_MISSING", "LLM_HTTP_ERROR",
    "LLM_TIMEOUT", "LLM_EMPTY_RESPONSE",
}


@dataclass
class Work:
    note: sqlite3.Row
    action: str
    path: str = ""
    document: Optional[Document] = None
    previous: Optional[str] = None

    @property
    def note_id(self):
        return self.note["note_id"]


def _image_quota(limit, default_batch, image_quota):
    return min(limit, math.ceil(limit * image_quota / default_batch))


def mixed_batch(items, limit, default_batch, image_quota, *, window=None):
    videos = [item for item in items if item.note["note_type"] == "video"]
    images = [item for item in items if item.note["note_type"] == "image"]

    def take(size):
        reserved = min(len(images), _image_quota(size, default_batch, image_quota))
        video_count = min(len(videos), size - reserved)
        image_count = min(len(images), size - video_count)
        group = videos[:video_count] + images[:image_count]
        del videos[:video_count]
        del images[:image_count]
        return group

    window = limit if window is None else min(limit, window)
    return take(window) + take(limit - window)


class DispatchService:
    def __init__(self, config, conn, *, extraction_factory=None, summary_provider=None,
                 sleep_fn=time.sleep, rng=None, now_fn=None, manage_ledgers=True):
        self.config = config
        self.conn = conn
        self.profile = config.paths.profile
        self.output = OutputService(config, conn)
        self.extraction_factory = extraction_factory
        self.extractor = None
        self.summary = (OpenAICompatibleProvider(config.values)
                        if summary_provider is None else summary_provider)
        self.sleep = sleep_fn
        self.rng = random.Random() if rng is None else rng
        self.now = (lambda: datetime.now(timezone.utc)) if now_fn is None else now_fn
        self.limits = config.values["dispatch"]
        self.tz_name = config.values["runtime"]["timezone"]
        self.manage_ledgers = manage_ledgers

    def _budget(self):
        day = db.budget_date(self.tz_name, self.now())
        return db.budget_status(self.conn, self.profile, day, self.limits["daily_call_cap"])

    def _daily_limit(self):
        local_now = self.now().astimezone(ZoneInfo(self.tz_name))
        tomorrow = datetime.combine(local_now.date() + timedelta(days=1), midnight_time(),
                                    tzinfo=local_now.tzinfo)
        return CollectorError(Code.QUOTA_OR_RATELIMIT, "DAILY_CALL_CAP_REACHED",
                              retry_at=tomorrow.astimezone(timezone.utc).isoformat(timespec="seconds"))

    def _check_cooldown(self):
        channel = db.channel_state(self.conn, self.profile, _CHANNEL)
        if not channel or not channel["cooldown_until"]:
            return
        try:
            until = datetime.fromisoformat(channel["cooldown_until"])
            if until.tzinfo is None:
                raise ValueError
        except (TypeError, ValueError):
            raise CollectorError(Code.STATE_CORRUPTED, "CHANNEL_COOLDOWN_INVALID") from None
        if self.now() < until:
            raise CollectorError(Code.QUOTA_OR_RATELIMIT, "CHANNEL_COOLDOWN",
                                 retry_at=channel["cooldown_until"])
        with self.conn:
            db.clear_channel_state(self.conn, self.profile, _CHANNEL)

    def _work(self, note, kind, *, force=False):
        capabilities = self.config.values["capabilities"]
        path = note["document_path"] or self.output.find_draft(note)
        document, actual_hash = self.output.read_draft_with_digest(path) if path else (None, None)
        previous = note["draft_md"] if path == note["document_path"] else None
        if document:
            if document.fields["note_id"] != note["note_id"]:
                raise CollectorError(Code.PERSIST_FAILED, "DOCUMENT_NOTE_ID_MISMATCH")
            if previous is None or kind == "summary":
                previous = actual_hash
            if document.quality.status == "done" and kind == "dispatch":
                return Work(note, "adopt", path, document, previous)
            if document.quality.raw_ok and not force:
                if kind != "transcript" and capabilities["summary"] != "disabled":
                    return Work(note, "summary", path, document, previous)
                return None
        elif path and previous:
            # A known document disappeared. Keep its binding and require reconciliation.
            raise CollectorError(Code.PERSIST_FAILED, "DOCUMENT_PATH_MISSING")
        if kind == "summary":
            return None
        provider = capabilities["video_transcript" if note["note_type"] == "video" else "image_extract"]
        if provider == "disabled":
            return None
        action = "asr" if provider == "local_asr" else "extract"
        return Work(note, action, path or "", document, previous)

    def _fields(self, work):
        note = work.note
        fields = dict(work.document.fields) if work.document else {}
        for field in ("title", "author", "collected_at"):
            fields[field] = fields.get(field) or note[field]
        fields.setdefault("kind", KINDS[note["note_type"]])
        return fields

    def _save(self, work, fields, quality, **options):
        if not work.path:
            work.path = self.output.allocate_draft(work.note)
        self.output.save_draft(
            work.note, work.path, fields, quality, previous=work.previous,
            preamble=work.document.preamble if work.document else "", **options,
        )
        work.note = db.content_record(self.conn, self.profile, work.note_id)
        work.previous = work.note["draft_md"]
        work.document = self.output.read_draft(work.path)
        return work.note["quality_status"]

    def _summary(self, work, metrics, reasons):
        fields = self._fields(work)
        raw = work.document.raw_text
        for private in (work.note["xsec_token"], private_url_value(fields.get("url", ""))):
            raw = without_private_value(raw, private)
        result = self.summary.summarize(redact(raw))
        if result.sent or result.status == "ok":
            metrics["calls_used"] += 1
            metrics["summary_calls"] += 1
        quality = evaluate_sections(work.note["note_type"], work.document.raw_text, result.text)
        if result.status != "ok" or quality.status != "done":
            reasons[result.reason if result.reason in _SUMMARY_REASONS else "SUMMARY_QUALITY_FAILED"] += 1
            return False
        fields.update(ai_model=result.model, generated_at=db.utc_now())
        status = self._save(work, fields, quality, raw_source=work.note["raw_source"] or "local_md",
                            summary_source="openai_compat", reset_fail=True)
        return status == "done"

    def _update_failure(self, work, reason, *, evidence=False, permanent=False):
        count = db.bump_dispatch_fail(self.conn, self.profile, work.note_id,
                                      "NOTE_UNAVAILABLE" if evidence else reason)
        state = "confirmed_unavailable" if evidence and (permanent or count >= 3) else "needs_review"
        if not work.document or not work.document.quality.raw_ok or state == "confirmed_unavailable":
            self.conn.execute(
                "UPDATE content_state SET quality_status = ? WHERE profile = ? AND note_id = ?",
                (state, self.profile, work.note_id),
            )
        if state == "confirmed_unavailable":
            self.conn.execute(
                """UPDATE publish_state SET ledger_md = NULL, ledger_xlsx = NULL
                WHERE profile = ? AND note_id = ?""", (self.profile, work.note_id),
            )
            self.output.bind()

    def _classify(self, work, result, quality):
        rate_limited = result.status == "channel_rate_limited"
        empty = result.status in ("ok", "needs_review") and (
            result.empty_like or (quality.empty_like and (bool(result.text) or not result.reason))
        )
        channel = db.channel_state(self.conn, self.profile, _CHANNEL)
        streak = (channel["consecutive_empty"] if channel else 0) + 1 if empty else 0
        if type(streak) is not int or streak < 0:
            raise CollectorError(Code.STATE_CORRUPTED, "CHANNEL_COUNTER_INVALID")
        retry = None
        with self.conn:
            if empty:
                db.remember_dispatch_fail(self.conn, self.profile, _CHANNEL, work.note_id)
            if empty or result.status in ("needs_review", "confirmed_unavailable") or (
                    result.status == "ok" and not quality.raw_ok):
                self._update_failure(
                    work, result.reason if result.reason in _EXTRACT_REASONS else "DD_QUALITY_FAILED",
                    evidence=result.status == "confirmed_unavailable" and bool(result.evidence),
                    permanent=result.permanent,
                )
            if rate_limited or streak >= self.limits["breaker_consecutive_empty"]:
                note_ids = [row[0] for row in self.conn.execute(
                    """SELECT note_id FROM dispatch_breaker_fails WHERE profile = ? AND channel = ?""",
                    (self.profile, _CHANNEL),
                )]
                db.rollback_dispatch_fails(self.conn, self.profile, note_ids)
                db.clear_channel_state(self.conn, self.profile, _CHANNEL)
                retry = (self.now() + timedelta(minutes=self.limits["cooldown_minutes"])).isoformat(
                    timespec="seconds",
                )
                db.set_channel_state(self.conn, self.profile, _CHANNEL, cooldown_until=retry)
            elif empty:
                db.set_channel_state(self.conn, self.profile, _CHANNEL, consecutive_empty=streak)
            else:
                db.clear_channel_state(self.conn, self.profile, _CHANNEL)
        if retry:
            raise CollectorError(Code.QUOTA_OR_RATELIMIT,
                                 "DD_RATE_LIMITED" if rate_limited else "DD_EMPTY_BREAKER", retry_at=retry)

    def _extract(self, work, metrics, reasons):
        note = work.note
        if work.path:
            publisher.preflight(self.output.target(work.path), work.previous, numbered=True)
        else:
            # Validate the destination before consuming an extraction request.
            work.path = self.output.allocate_draft(note)
            publisher.preflight(self.output.target(work.path), None, numbered=True)
        if work.action == "asr":
            return LocalASRProvider().extract_video(note)
        budget = self._budget()
        if not budget["remaining_calls"]:
            raise self._daily_limit()
        if self.extractor is None:
            if self.extraction_factory is None:
                raise CollectorError(Code.BROWSER_UNAVAILABLE, "DD_SESSION_REQUIRED")
            self.extractor = self.extraction_factory()
        day = budget["budget_date"]
        if not db.reserve_call(self.conn, self.profile, day, self.limits["daily_call_cap"]):
            raise self._daily_limit()
        extract = self.extractor.extract_video if note["note_type"] == "video" else self.extractor.extract_image
        try:
            result = extract(note)
        except BaseException:
            # With no provider result, the request may have reached the channel.
            db.commit_call(self.conn, self.profile, day)
            metrics["calls_used"] += 1
            metrics["dd_calls"] += 1
            raise
        if result.status == "page_transient" or result.sent is False:
            db.release_call(self.conn, self.profile, day)
        else:
            db.commit_call(self.conn, self.profile, day)
            metrics["calls_used"] += 1
            metrics["dd_calls"] += 1
        if result.status == "page_transient":
            reasons[result.reason if result.reason in _EXTRACT_REASONS else "DD_PAGE_TRANSIENT"] += 1
        return result

    def _process_extract(self, work, metrics, reasons):
        result = self._extract(work, metrics, reasons)
        if result.status == "page_transient":
            if work.action == "asr":
                reasons["PROVIDER_NOT_ENABLED_P4"] += 1
            return False
        text = redact(without_private_value(result.text, work.note["xsec_token"]))
        quality = evaluate_video(text) if work.note["note_type"] == "video" else evaluate_image(text)
        self._classify(work, result, quality)
        if result.status != "ok" or not quality.raw_ok or quality.empty_like:
            reason = result.reason if result.reason in _EXTRACT_REASONS else "DD_QUALITY_FAILED"
            reasons[reason] += 1
            return False

        fields = self._fields(work)
        fields.update(ai_model="diandian" if quality.summary_ok else "", generated_at=db.utc_now())
        incomplete = quality.status != "done"
        status = self._save(
            work, fields, quality, raw_source=_CHANNEL,
            summary_source=_CHANNEL if quality.summary_ok else None,
            status="pending" if work.note["note_type"] == "image" else None,
            reset_fail=not incomplete,
        )
        if work.note["note_type"] == "image" and work.document.quality.raw_ok:
            return None
        if status != "done":
            if quality.status == "needs_review":
                with self.conn:
                    db.bump_dispatch_fail(self.conn, self.profile, work.note_id, "DD_QUALITY_FAILED")
            reasons["DD_QUALITY_FAILED"] += 1
        return status == "done"

    def _throttle(self, work):
        low, high = self.limits[f"interval_{work.note['note_type']}_sec"]
        self.sleep(self.rng.uniform(low, high))

    def run(self, run_id, metrics, *, max_notes=None, max_calls=None, kind="dispatch", note_id=None, only_ids=None):
        metrics.update(processed=0, succeeded=0, failed=0, calls_used=0, dd_calls=0, summary_calls=0)
        reasons = Counter()
        metrics["reasons"] = reasons
        state = "OK"
        try:
            if self.output.resume():
                metrics["resumed_publication"] = True
            self._run_batch(metrics, reasons, max_notes, max_calls, kind, note_id, only_ids)
            if metrics["failed"]:
                raise CollectorError(Code.PARTIAL_SUCCESS, "DISPATCH_INCOMPLETE")
        except CollectorError as error:
            state = error.code.name
            if error.code in (Code.PERSIST_FAILED, Code.STATE_CORRUPTED):
                raise
            self._finish(run_id, kind, state, metrics)
            raise
        except KeyboardInterrupt:
            self._finish(run_id, kind, "INTERRUPTED", metrics)
            raise
        self._finish(run_id, kind, state, metrics)

    def _finish(self, run_id, kind, state, metrics):
        metrics["budget"] = self._budget()
        dirty = self.manage_ledgers and self.output.ledger_dirty()
        with self.conn:
            if dirty:
                self.output.plan_ledgers()
            db.record_dispatch_run(
                self.conn, self.profile, run_id, kind,
                "pending_publish" if dirty and state == "OK" else state, metrics,
            )
        if dirty:
            publisher.resume(self.conn, self.profile, self.output.targets())

    def _run_batch(self, metrics, reasons, max_notes, max_calls, kind, note_id, only_ids):
        budget = self._budget()
        batch_max = self.limits["batch_max_notes"]
        if note_id:
            entries = [db.content_record(self.conn, self.profile, note_id)]
        elif only_ids is not None:
            entries = [db.content_record(self.conn, self.profile, identity) for identity in sorted(only_ids)]
        else:
            entries = db.dispatch_candidates(self.conn, self.profile)
        candidates = []
        for note in entries:
            if note is None:
                continue
            if kind == "summary" and note["quality_status"] not in ("pending", "needs_review"):
                continue
            work = self._work(note, kind, force=bool(note_id and kind == "transcript"))
            if work:
                candidates.append(work)
        limit = min(batch_max, max_notes if max_notes is not None else batch_max)
        call_limit = max_calls if max_calls is not None else 2 * limit
        if kind == "summary":
            limit = call_limit = len(candidates)
        extract_count = sum(work.action == "extract" for work in candidates)
        if extract_count:
            self._check_cooldown()
        window = min(call_limit, budget["remaining_calls"]) if extract_count == len(candidates) else call_limit
        queue = mixed_batch(candidates, limit, batch_max, self.limits["min_image_quota_per_batch"],
                            window=window or limit)
        deferred = []
        last_sent = None
        if queue and self.manage_ledgers:
            self.output.preflight_ledgers()
        for index, work in enumerate(queue):
            if work.action == "extract":
                if metrics["calls_used"] >= call_limit:
                    continue
                if not self._budget()["remaining_calls"]:
                    raise self._daily_limit()
                if last_sent:
                    self._throttle(last_sent)
            elif work.action == "summary" and metrics["calls_used"] >= call_limit:
                continue
            metrics["processed"] += 1
            if work.action == "adopt":
                status = self._save(work, self._fields(work), work.document.quality,
                                    raw_source=work.note["raw_source"] or "local_md",
                                    summary_source=work.note["summary_source"] or "local_md", reset_fail=True)
                successful = status == "done"
            elif work.action == "summary":
                successful = self._summary(work, metrics, reasons)
            else:
                used = metrics["dd_calls"]
                try:
                    successful = self._process_extract(work, metrics, reasons)
                except CollectorError:
                    metrics["failed"] += 1
                    raise
                if metrics["dd_calls"] > used:
                    last_sent = work
                if successful is None:
                    if kind == "transcript":
                        successful = True
                    elif self.config.values["capabilities"]["summary"] == "disabled":
                        reasons["SUMMARY_DISABLED"] += 1
                        successful = False
                    else:
                        remaining = min(self._budget()["remaining_calls"],
                                        sum(item.action == "extract" for item in queue[index + 1:]))
                        if metrics["calls_used"] + remaining < call_limit:
                            successful = self._summary(work, metrics, reasons)
                        else:
                            deferred.append(work)
                            successful = False
            metrics["succeeded" if successful else "failed"] += 1
        for work in deferred:
            if metrics["calls_used"] >= call_limit:
                reasons["MAX_CALLS_REACHED"] += 1
            elif self._summary(work, metrics, reasons):
                metrics["failed"] -= 1
                metrics["succeeded"] += 1
