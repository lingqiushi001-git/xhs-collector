import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

from ..contract import Code, CollectorError
from ..platform.cloud_fs import is_placeholder
from ..platform.secrets import redact
from ..store import db, publisher
from .dispatch_service import DispatchService
from .output_service import OutputService, content_fields
from .quality_gate import (
    Document, KINDS, NOTE_ID, note_url, parse_markdown_doc, private_url_value, without_private_value,
)

_COVER = re.compile(r"([A-Za-z0-9_-]+)\.(?:jpg|jpeg|png|webp)", re.I)
_QUALITY_RANK = {"done": 0, "pending": 1, "needs_review": 2}


def _fold(path):
    return unicodedata.normalize("NFC", path).casefold()


@dataclass(frozen=True)
class Draft:
    path: str
    kind: str
    document: Document
    digest: str

    @property
    def note_id(self):
        return self.document.fields["note_id"]


class RepairService:
    def __init__(self, config, conn, *, extraction_factory=None, summary_provider=None,
                 sleep_fn=None, rng=None, now_fn=None):
        self.config = config
        self.conn = conn
        self.profile = config.paths.profile
        self.output = OutputService(config, conn)
        self.dispatch_options = dict(extraction_factory=extraction_factory, summary_provider=summary_provider,
                                     rng=rng, now_fn=now_fn)
        if sleep_fn is not None:
            self.dispatch_options["sleep_fn"] = sleep_fn

    def _scan(self, note_id):
        drafts = {}
        counts = Counter()
        for kind in KINDS:
            for path in self.output.paths_in(kind):
                counts[kind] += 1
                try:
                    relative = self.output.relative(path)
                except ValueError:
                    counts["unportable"] += 1
                    continue
                if path.is_symlink() or is_placeholder(path) or not path.is_file():
                    counts["unreadable"] += 1
                    continue
                payload = path.read_bytes()
                try:
                    source = payload.decode("utf-8-sig")
                except UnicodeError:
                    counts["unreadable"] += 1
                    continue
                document = parse_markdown_doc(source)
                identity = document.fields["note_id"]
                if not NOTE_ID.fullmatch(identity):
                    counts["unidentified"] += 1
                    continue
                if redact(relative) != relative:
                    counts["unportable"] += 1
                    continue
                if not note_id or identity == note_id:
                    drafts.setdefault(identity, []).append(Draft(relative, kind, document, publisher.digest(payload)))
        return drafts, counts

    def _choose(self, drafts, entries):
        choices = {}
        for note_id, options in drafts.items():
            entry = entries.get(note_id)
            linked = entry["document_path"] if entry else None
            choices[note_id] = min(
                options, key=lambda draft: (
                    not linked or _fold(linked) != _fold(draft.path),
                    _QUALITY_RANK[draft.document.quality.status],
                    bool(entry and entry["note_type"] != draft.kind),
                    _fold(draft.path), draft.path,
                ),
            )
        return choices

    def _cover_index(self):
        result = {}
        for directory in (f"{self.config.layout.video_dir}/assets",
                          f"{self.config.layout.image_dir}/assets", "assets"):
            path = self.output.target(directory)
            if path.is_symlink() or is_placeholder(path) or not path.is_dir():
                continue
            covers = {}
            for item in sorted(path.iterdir(), key=lambda file: (_fold(file.name), file.name)):
                match = _COVER.fullmatch(item.name)
                if match and item.is_file() and not item.is_symlink() and not is_placeholder(item):
                    covers.setdefault(match[1], item)
            result[directory] = covers
        return result

    def _find_cover(self, draft, index):
        first = self.output.directory(draft.kind)
        second = self.output.directory("image" if draft.kind == "video" else "video")
        for directory in (f"{first}/assets", "assets", f"{second}/assets"):
            asset = index.get(directory, {}).get(draft.note_id)
            if asset:
                relative = os.path.relpath(asset, self.output.target(draft.path).parent).replace("\\", "/")
                return relative if redact(relative) == relative else None
        return None

    def _merge_entry(self, note_id, entry, draft, *, sort_order=None, preserve_collection=False):
        existing = db.content_record(self.conn, self.profile, note_id)
        fields = draft.document.fields if draft else {}
        private = (private_url_value((entry or {}).get("source_url", "")),
                   private_url_value(fields.get("url", "")), existing["xsec_token"] if existing else "")
        token = next((value for value in private if value), "")
        row = {
            "note_id": note_id, "note_type": draft.kind if draft else entry["note_type"],
        }
        for name in ("title", "author", "collected_at"):
            value = (entry or {}).get(name) or fields.get(name, "")
            for private_value in private:
                value = without_private_value(value, private_value)
            row[name] = redact(value)
        row["xsec_token"] = token

        if not existing or not preserve_collection:
            db.merge_notes(self.conn, self.profile, (row,), "incremental", db.utc_now())
        if sort_order is not None:
            self.conn.execute("UPDATE collect_state SET sort_order = ? WHERE profile = ? AND note_id = ?",
                              (sort_order, self.profile, note_id))
        if draft is not None:
            self._register_draft(draft, existing)
        elif not existing or existing["quality_status"] != "confirmed_unavailable":
            status = "needs_review" if entry["legacy_skipped"] else "pending"
            db.update_content_state(self.conn, self.profile, note_id, quality_status=status)
            self.conn.execute(
                "UPDATE publish_state SET draft_md = NULL WHERE profile = ? AND note_id = ?",
                (self.profile, note_id),
            )
        return db.content_record(self.conn, self.profile, note_id)

    def _register_draft(self, draft, existing):
        document = draft.document
        quality = document.quality
        # Historic flags alone do not establish that the platform removed a note.
        values = content_fields(
            quality, document.fields, raw_source=(existing["raw_source"] if existing else None) or "local_md",
            summary_source=(existing["summary_source"] if existing else None) or "local_md",
        )
        if values["summary_model"]:
            for token in (private_url_value(document.fields.get("url", "")),
                          existing["xsec_token"] if existing else ""):
                values["summary_model"] = without_private_value(values["summary_model"], token)
        db.update_content_state(self.conn, self.profile, draft.note_id, **values, document_path=draft.path,
                                content_hash=draft.digest)
        self.conn.execute(
            "UPDATE publish_state SET draft_md = ? WHERE profile = ? AND note_id = ?",
            (draft.digest, self.profile, draft.note_id),
        )

    def _reconcile(self, drafts, counts, entries, note_id, metrics, apply, expected_hashes):
        choices = self._choose(drafts, entries)
        selected = {key: row for key, row in entries.items() if not note_id or key == note_id}
        metrics.update(
            ledger_total=len(entries), matched_ledger=len(selected),
            disk_video=counts["video"], disk_image=counts["image"],
            supplement_links=0, broken_links=0, missing=0,
            disk_only=len(choices.keys() - selected.keys()),
            duplicate_drafts=sum(len(items) - 1 for items in drafts.values()),
            legacy_skipped=sum(row["legacy_skipped"] for row in selected.values()),
        )
        for identity, entry in selected.items():
            draft = choices.get(identity)
            linked = entry["document_path"]
            matches = bool(draft and linked and _fold(linked) == _fold(draft.path))
            metrics["broken_links"] += bool(entry["had_link"] and not matches)
            metrics["missing"] += draft is None
            metrics["supplement_links"] += bool(draft and not matches)
        plan = list(dict.fromkeys([*selected, *choices]))
        metrics["planned"] = len(plan)
        if not apply or not plan:
            return
        if counts["unreadable"] or counts["unportable"]:
            raise CollectorError(Code.PERSIST_FAILED, "RECONCILE_DRAFTS_NOT_LOCAL_OR_PORTABLE")
        rebuild = (
            any(value is None for value in expected_hashes.values())
            or any(metrics[key] for key in ("supplement_links", "broken_links", "disk_only"))
            or any(row["source_url"] != note_url(key) for key, row in entries.items())
        )
        with self.conn:
            self.output.bind()
            for kind, path in self.output.targets().items():
                expected = expected_hashes[kind]
                publisher.preflight(path, expected)
                if expected is not None:
                    self.conn.execute(
                        """INSERT INTO publication VALUES (?, ?, NULL, ?, NULL)
                        ON CONFLICT(profile, kind) DO UPDATE SET previous_hash = NULL,
                        target_hash = excluded.target_hash, payload = NULL""",
                        (self.profile, kind, expected),
                    )
                else:
                    self.conn.execute("DELETE FROM publication WHERE profile = ? AND kind = ?",
                                      (self.profile, kind))
            positions = {identity: index for index, identity in enumerate(entries)}
            for index, identity in enumerate(plan, len(entries)):
                draft = choices.get(identity)
                if draft and publisher.current_hash(self.output.target(draft.path), False) != draft.digest:
                    raise CollectorError(Code.PERSIST_FAILED, "PUBLISH_TARGET_CHANGED")
                self._merge_entry(identity, selected.get(identity), draft,
                                  sort_order=positions.get(identity, index))
            if rebuild:
                self.output.plan_ledgers()
            else:
                self.conn.execute(
                    "UPDATE publish_state SET ledger_md = ?, ledger_xlsx = ? WHERE profile = ?",
                    (expected_hashes["ledger_md"], expected_hashes["ledger_xlsx"], self.profile),
                )
        if rebuild:
            publisher.resume(self.conn, self.profile, self.output.targets())
        metrics["updated"] = len(plan)

    def _local_plan(self, kind, choices):
        index = self._cover_index() if kind == "meta" else {}
        for draft in choices.values():
            document = draft.document
            fields = document.fields
            if kind == "normalize":
                if (document.has_legacy_token or document.has_zero_width or document.has_button
                        or document.has_banner or document.has_legacy_summary or document.false_done
                        or fields["status"] != document.quality.status
                        or fields["url"] != note_url(draft.note_id)):
                    yield draft, None
            elif kind == "meta" and not fields["cover"]:
                cover = self._find_cover(draft, index)
                if cover:
                    yield draft, cover
            elif kind == "summary" and document.quality.raw_ok and document.quality.status != "done":
                yield draft, None

    def _transcripts(self, note_id, choices):
        if self.conn is None:
            return 0
        return sum(
            (row["note_id"] == note_id if note_id else
             row["status"] == "active" and row["quality_status"] in ("pending", "needs_review")
             and (row["note_id"] not in choices or not choices[row["note_id"]].document.quality.raw_ok))
            and self.config.values["capabilities"][
                "video_transcript" if row["note_type"] == "video" else "image_extract"
            ] != "disabled"
            for row in db.notes(self.conn, self.profile)
        )

    def run(self, kind, run_id, metrics, *, apply=False, note_id=None):
        metrics.update(what=kind, dry_run=not apply, planned=0, updated=0)
        if apply and self.output.resume():
            metrics["resumed_publication"] = True
        if kind == "transcript" and apply:
            service = DispatchService(self.config, self.conn, **self.dispatch_options)
            try:
                service.run(run_id, metrics, kind=kind, note_id=note_id)
            finally:
                metrics.update(planned=metrics["processed"], updated=metrics["succeeded"])
            return

        expected_hashes = None
        if apply and kind == "reconcile":
            expected_hashes = {key: publisher.current_hash(path, True)
                               for key, path in self.output.targets().items()}
        entries = self.output.ledger_entries() if kind == "reconcile" else {}
        drafts, counts = self._scan(note_id)
        if kind == "reconcile":
            metrics.update(unreadable_drafts=counts["unreadable"], unportable_drafts=counts["unportable"],
                           unidentified_drafts=counts["unidentified"])
            self._reconcile(drafts, counts, entries, note_id, metrics, apply, expected_hashes)
            return

        existing = {row["note_id"]: row for row in db.notes(self.conn, self.profile)} if self.conn is not None else {}
        choices = self._choose(drafts, existing)
        if kind == "transcript":
            metrics["planned"] = self._transcripts(note_id, choices)
            return
        plan = list(self._local_plan(kind, choices))
        metrics["planned"] = len(plan)
        if not apply:
            return

        managed = self.output.ledgers_managed_or_absent()
        if managed and plan:
            self.output.preflight_ledgers()
        if kind == "summary":
            if not plan or self.config.values["capabilities"]["summary"] == "disabled":
                return
            with self.conn:
                for draft, _ in plan:
                    self._merge_entry(draft.note_id, None, draft, preserve_collection=True)
            service = DispatchService(self.config, self.conn, manage_ledgers=managed, **self.dispatch_options)
            try:
                service.run(run_id, metrics, kind=kind, note_id=note_id,
                            only_ids={draft.note_id for draft, _ in plan})
            finally:
                metrics["updated"] = metrics["succeeded"]
            return

        for draft, cover in plan:
            with self.conn:
                note = self._merge_entry(draft.note_id, None, draft, preserve_collection=True)
            fields = dict(draft.document.fields)
            source = None
            if cover:
                fields["cover"] = cover
                source, current = self.output.read_text(self.output.target(draft.path))
                if current != draft.digest:
                    raise CollectorError(Code.PERSIST_FAILED, "PUBLISH_TARGET_CHANGED")
            self.output.save_draft(
                note, draft.path, fields, draft.document.quality, previous=draft.digest,
                raw_source=note["raw_source"], summary_source=note["summary_source"],
                preamble=draft.document.preamble, preserve_body_from=source,
            )
            metrics["updated"] += 1
        if managed:
            self.output.flush()
