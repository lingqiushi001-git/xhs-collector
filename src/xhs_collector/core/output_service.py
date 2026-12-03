import json
import re
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

from ..contract import Code, CollectorError
from ..layout import relative_path
from ..platform.cloud_fs import is_placeholder
from ..platform.secrets import redact
from ..store import db, ledger, publisher
from .quality_gate import KINDS, note_url, parse_markdown_doc, render_markdown_doc, safe_note_filename


def _fold(name):
    return unicodedata.normalize("NFC", name).casefold()


def content_fields(quality, fields, *, raw_source=None, summary_source=None, status=None):
    model = redact(fields.get("ai_model", "")) if quality.summary_ok else None
    return {
        "quality_status": status or quality.status,
        "raw_text_status": "done" if quality.raw_ok else "pending",
        "raw_source": raw_source if quality.raw_ok else None,
        "summary_status": "done" if quality.summary_ok else "pending",
        "summary_source": summary_source if quality.summary_ok else None,
        "summary_model": model or None,
        "meta_status": "done" if fields.get("cover") else "pending",
    }


class OutputService:
    def __init__(self, config, conn):
        self.config = config
        self.conn = conn
        self.profile = config.paths.profile
        self.layout = config.layout
        self._disk_drafts = {}

    def binding(self):
        identity = [str(self.layout.root.resolve()), *self.layout.entries]
        key = publisher.digest(json.dumps(identity, ensure_ascii=False).encode("utf-8"))
        row = self.conn.execute(
            "SELECT layout_hash FROM output_binding WHERE profile = ?", (self.profile,),
        ).fetchone()
        if row and row["layout_hash"] != key:
            raise CollectorError(Code.CONFIG_INVALID, "OUTPUT_LAYOUT_CHANGED")
        return key

    def bind(self):
        self.conn.execute("INSERT OR IGNORE INTO output_binding VALUES (?, ?)",
                          (self.profile, self.binding()))

    def target(self, path):
        try:
            return self.layout.target(path)
        except ValueError:
            raise CollectorError(Code.CONFIG_INVALID, "OUTPUT_LAYOUT_OUTSIDE_ROOT") from None

    def targets(self, *, snapshot=False):
        targets = {
            "ledger_md": self.target(self.layout.ledger_md),
            "ledger_xlsx": self.target(self.layout.ledger_xlsx),
        }
        if snapshot:
            targets["snapshot"] = self.config.paths.snapshots / "latest.json"
        return targets

    def preflight_ledgers(self):
        for kind, path in self.targets().items():
            row = self.conn.execute(
                "SELECT target_hash FROM publication WHERE profile = ? AND kind = ?", (self.profile, kind),
            ).fetchone()
            publisher.preflight(path, row["target_hash"] if row else None)

    def ledgers_managed_or_absent(self):
        return all(
            not path.exists() or self.conn.execute(
                "SELECT 1 FROM publication WHERE profile = ? AND kind = ?", (self.profile, kind),
            ).fetchone() is not None
            for kind, path in self.targets().items()
        )

    def ledger_entries(self):
        text = self.text_file(self.target(self.layout.ledger_md))
        try:
            return ledger.parse_markdown(text)
        except ValueError:
            raise CollectorError(Code.STATE_CORRUPTED, "LEDGER_MARKDOWN_INVALID") from None

    def ledger_dirty(self):
        return self.conn.execute(
            """SELECT 1 FROM publish_state p JOIN content_state s USING (profile, note_id)
            WHERE p.profile = ? AND (p.ledger_md IS NULL OR p.ledger_xlsx IS NULL)
            AND (p.draft_md IS NOT NULL OR s.quality_status = 'confirmed_unavailable') LIMIT 1""",
            (self.profile,),
        ).fetchone() is not None

    def ledger_payloads(self, *, sync_time=None):
        if sync_time is None:
            row = self.conn.execute(
                """SELECT finished_at FROM sync_runs WHERE profile = ? AND state = 'published'
                ORDER BY finished_at DESC LIMIT 1""", (self.profile,),
            ).fetchone()
            if row:
                sync_time = datetime.fromisoformat(row["finished_at"]).astimezone(
                    ZoneInfo(self.config.values["runtime"]["timezone"]),
                ).strftime("%Y-%m-%d %H:%M:%S")
            else:
                # Keep the accepted sync date on a new machine after reconciliation.
                path = self.target(self.layout.ledger_md)
                header = self.text_file(path)
                match = re.search(r"同步时间\s*=\s*`([0-9 :T+-]{1,40})`", header or "")
                sync_time = match[1] if match else ""
        entries = list(db.notes(self.conn, self.profile))
        existing_ids = {row["note_id"] for row in entries}
        for note_id, row in self.ledger_entries().items():
            if note_id not in existing_ids:
                entries.append({**row, "quality_status": "confirmed_unavailable" if row["legacy_skipped"] else "pending"})
        latest = entries[0] if entries else None
        table = tuple(ledger.rows(entries))
        return {
            "ledger_md": ledger.render_markdown(
                table, sync_time=sync_time, latest_id=latest["note_id"] if latest else "",
                latest_time=redact(latest["collected_at"]) if latest else "",
            ),
            "ledger_xlsx": ledger.render_xlsx(table),
        }

    def plan_ledgers(self):
        self.bind()
        self.preflight_ledgers()
        publisher.plan(self.conn, self.profile, self.targets(), self.ledger_payloads())

    def resume(self):
        self.binding()
        ledgers = publisher.resume(self.conn, self.profile, self.targets(snapshot=True))
        draft = self.resume_draft()
        return draft or ledgers

    def flush(self):
        if self.ledger_dirty():
            with self.conn:
                self.plan_ledgers()
            publisher.resume(self.conn, self.profile, self.targets())
            return True
        return False

    @staticmethod
    def read_text(path, *, strict=True):
        if path.is_symlink() or is_placeholder(path) or any(is_placeholder(parent) for parent in path.parents):
            if strict:
                raise CollectorError(Code.PERSIST_FAILED, "OUTPUT_FILE_NOT_LOCAL")
            return None, None
        if not path.is_file():
            return None, None
        try:
            payload = path.read_bytes()
            return payload.decode("utf-8-sig"), publisher.digest(payload)
        except UnicodeError:
            if strict:
                raise CollectorError(Code.STATE_CORRUPTED, "DOCUMENT_ENCODING_INVALID") from None
            return None, None

    @staticmethod
    def text_file(path, *, strict=True):
        return OutputService.read_text(path, strict=strict)[0]

    def read_draft(self, relative, *, strict=True):
        return self.read_draft_with_digest(relative, strict=strict)[0]

    def read_draft_with_digest(self, relative, *, strict=True):
        source, digest = self.read_text(self.target(relative), strict=strict)
        return (parse_markdown_doc(source), digest) if source is not None else (None, None)

    def directory(self, kind):
        return self.layout.video_dir if kind == "video" else self.layout.image_dir

    def paths_in(self, kind):
        directory = self.target(self.directory(kind))
        if directory.is_symlink() or any(is_placeholder(path) for path in (directory, *directory.parents)):
            raise CollectorError(Code.PERSIST_FAILED, "OUTPUT_DIRECTORY_NOT_LOCAL")
        return sorted((path for path in directory.rglob("*") if path.suffix.lower() == ".md"),
                      key=lambda path: (_fold(path.as_posix()), path.as_posix()))

    def relative(self, path):
        return relative_path(path.relative_to(self.layout.root).as_posix()).as_posix()

    def find_draft(self, note):
        kind = note["note_type"]
        if kind not in self._disk_drafts:
            known = {}
            for path in self.paths_in(kind):
                if path.is_symlink():
                    continue
                try:
                    relative = self.relative(path)
                except ValueError:
                    continue
                document = self.read_draft(relative, strict=False)
                if document is not None and document.fields["note_id"]:
                    known.setdefault(document.fields["note_id"], relative)
            self._disk_drafts[kind] = known
        return self._disk_drafts[kind].get(note["note_id"])

    def allocate_draft(self, note):
        directory = self.directory(note["note_type"])
        parent = self.target(directory)
        name = safe_note_filename(note["title"], note["note_type"])
        siblings = {_fold(path.name) for path in parent.iterdir()} if parent.is_dir() else set()
        candidate = name
        index = 2
        while _fold(candidate) in siblings:
            candidate = f"{name[:-3]}-{index}.md"
            index += 1
        return f"{directory}/{candidate}"

    def save_draft(self, note, path, fields, quality, *, previous, raw_source=None,
                   summary_source=None, status=None, preamble="", reset_fail=False,
                   preserve_body_from=None):
        values = content_fields(quality, fields, raw_source=raw_source, summary_source=summary_source, status=status)
        safe_fields = {**fields, "kind": KINDS[note["note_type"]], "status": values["quality_status"],
                       "note_id": note["note_id"]}
        private = (note["xsec_token"],)
        text = render_markdown_doc(safe_fields, quality.raw_text, quality.summary,
                                   preamble=preamble, private_values=private,
                                   preserve_body_from=preserve_body_from)
        rendered = parse_markdown_doc(text)
        # Recheck on the exact bytes being shared, after cleaning and redaction.
        if (values["quality_status"] == "done" and rendered.quality.status != "done"
                or quality.raw_ok != rendered.quality.raw_ok
                or quality.summary_ok != rendered.quality.summary_ok):
            adjusted_status = status if status == "pending" else rendered.quality.status
            values = content_fields(rendered.quality, rendered.fields, raw_source=raw_source,
                                    summary_source=summary_source, status=adjusted_status)
            safe_fields["status"] = values["quality_status"]
            text = render_markdown_doc(safe_fields, rendered.raw_text, rendered.summary,
                                       preamble=rendered.preamble, private_values=private)
        if values["summary_status"] == "done":
            values["summary_model"] = rendered.fields["ai_model"] or None
        target = publisher.digest(text.encode("utf-8"))
        publisher.preflight(self.target(path), previous, target, numbered=True)
        work = json.dumps({"note_id": note["note_id"], "path": path, "text": text,
                           "content": values, "reset_fail": reset_fail}, ensure_ascii=False).encode("utf-8")
        with self.conn:
            self.bind()
            self.conn.execute("INSERT INTO publication VALUES (?, 'draft', ?, ?, ?)",
                              (self.profile, previous, target, work))
        self.resume_draft()
        self._disk_drafts.get(note["note_type"], {})[note["note_id"]] = path

    def resume_draft(self):
        row = self.conn.execute(
            "SELECT * FROM publication WHERE profile = ? AND kind = 'draft'", (self.profile,),
        ).fetchone()
        if row is None:
            return False
        try:
            item = json.loads(row["payload"])
            note_id, path, text = item["note_id"], item["path"], item["text"]
            values, reset = item["content"], item["reset_fail"]
            document = parse_markdown_doc(text)
            note = db.content_record(self.conn, self.profile, note_id)
            directory = self.directory(note["note_type"]) if note else None
            if (not directory or not path.startswith(directory + "/") or not path.lower().endswith(".md")
                    or document.fields["note_id"] != note_id or document.has_legacy_token
                    or document.fields["url"] != note_url(note_id)
                    or document.fields["status"] != values["quality_status"]):
                raise ValueError("invalid draft journal")
        except (ValueError, TypeError, KeyError, AttributeError):
            raise CollectorError(Code.STATE_CORRUPTED, "DRAFT_PUBLICATION_INVALID") from None
        publisher.publish(self.target(path), text.encode("utf-8"), row["previous_hash"],
                          row["target_hash"], numbered=True)
        with self.conn:
            db.update_content_state(self.conn, self.profile, note_id, **values,
                                    document_path=path, content_hash=row["target_hash"])
            self.conn.execute(
                """UPDATE publish_state SET draft_md = ?, ledger_md = NULL, ledger_xlsx = NULL
                WHERE profile = ? AND note_id = ?""", (row["target_hash"], self.profile, note_id),
            )
            if reset and values["quality_status"] == "done":
                db.reset_dispatch_fail(self.conn, self.profile, note_id)
            self.conn.execute("DELETE FROM publication WHERE profile = ? AND kind = 'draft'", (self.profile,))
        return True
