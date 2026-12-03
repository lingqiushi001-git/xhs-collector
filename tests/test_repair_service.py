import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from xhs_collector.cli import main
from xhs_collector.config import load_config
from xhs_collector.core.quality_gate import note_url, parse_markdown_doc, render_markdown_doc
from xhs_collector.store import db, ledger

from test_dispatch_service import SUMMARY
from test_parser_regression import IMAGE, VIDEO


class RepairTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "output"
        self.private = self.root / "private"
        self.env = {"XHS_HOME": str(self.private), "XHS_OUTPUT_DIR": str(self.output)}
        self.config = load_config(Namespace(), self.env)
        self.browser = Mock(side_effect=AssertionError("repair must run offline"))
        self.summary = Mock()
        self.summary.summarize.return_value = SUMMARY

    def create_draft(self, identity, kind, name, *, raw=None, summary="说明及核验要点", status="done"):
        video = kind == "video"
        path = self.output / ("videos" if video else "images") / name
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = {"note_id": identity, "kind": "视频" if video else "图文",
                  "title": name[:-3], "status": status}
        raw = (VIDEO if video else IMAGE) if raw is None else raw
        path.write_text(render_markdown_doc(fields, raw, summary), "utf-8")
        return path

    def invoke(self, *args):
        stdout = io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(stdout):
            status = main([*args, "--json"], fetcher_factory=self.browser, summary_provider=self.summary)
        result = json.loads(stdout.getvalue())
        self.assertEqual(status, result["exit_code"], result)
        return result

    def snapshot(self):
        return {path.relative_to(self.root): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.root.rglob("*") if path.is_file()}

    def test_default_preview_is_readonly_even_with_initialized_database(self):
        self.create_draft("fixture-note", "image", "old.md", summary="")
        self.invoke("init")
        baseline = self.snapshot()
        for kind in ("reconcile", "normalize", "summary", "transcript", "meta"):
            result = self.invoke("repair", "--what", kind)
            self.assertEqual(result["exit_code"], 0, result)
            self.assertTrue(result["metrics"]["dry_run"])
        self.assertEqual(self.snapshot(), baseline)
        self.browser.assert_not_called()
        self.summary.summarize.assert_not_called()

    def test_reconcile_recovers_real_seven_column_ledger_without_duplicate_drafts(self):
        token = "tok" + "3" * 12
        video = self.create_draft("fixture-v", "video", "现有视频.md")
        image = self.create_draft("fixture-i", "image", "现有图文.md")
        old_video = video.read_text("utf-8").replace(note_url("fixture-v"),
                                                   note_url("fixture-v") + "?xsec_token=" + token)
        video.write_text(old_video, "utf-8")
        rows = [
            ("1", "视频标题", "[链接](" + note_url("fixture-v") + "?xsec_token=" + token + ")",
             "演示者", "", "视频", "videos\\过期文件.md"),
            ("2", "图文标题", note_url("fixture-i"), "", "", "图文", ""),
            ("3", "缺失笔记", note_url("fixture-missing"), "", "", "视频", "videos/missing.md"),
        ]
        ledger_path = self.output / "ledger.md"
        ledger_path.write_bytes(ledger.render_markdown((ledger.HEADINGS, *rows)))
        (self.output / "ledger.xlsx").write_bytes(ledger.render_xlsx((ledger.HEADINGS, *rows)))
        before = self.snapshot()
        dry = self.invoke("repair", "--what", "reconcile")
        self.assertEqual(dry["exit_code"], 0, dry)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.private.exists())
        self.assertEqual((dry["metrics"]["ledger_total"], dry["metrics"]["disk_video"],
                          dry["metrics"]["disk_image"], dry["metrics"]["supplement_links"],
                          dry["metrics"]["broken_links"], dry["metrics"]["missing"]), (3, 1, 1, 2, 2, 1))

        result = self.invoke("repair", "--what", "reconcile", "--apply")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertNotIn(token, json.dumps(result))
        self.assertNotIn(token, ledger_path.read_text("utf-8"))
        self.assertNotIn(b"xsec_token", ledger_path.read_bytes())
        self.assertEqual(video.read_text("utf-8"), old_video)
        self.assertEqual(image.read_bytes(), before[image.relative_to(self.root)][0])
        with db.database(self.config.paths.db, readonly=True) as conn:
            notes = {row["note_id"]: row for row in db.notes(conn, "default")}
            self.assertEqual(notes["fixture-v"]["xsec_token"], token)
            self.assertEqual(notes["fixture-v"]["document_path"], "videos/现有视频.md")
            self.assertEqual(notes["fixture-i"]["document_path"], "images/现有图文.md")
            self.assertEqual(notes["fixture-v"]["quality_status"], "done")
            self.assertEqual(notes["fixture-missing"]["quality_status"], "pending")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM output_binding").fetchone()[0], 1)
            self.assertEqual(len(db.dispatch_candidates(conn, "default")), 1)
        self.assertEqual(len(list(self.output.glob("*/*.md"))), 2)

    def test_targeted_reconcile_leaves_other_rows_in_ledger(self):
        self.create_draft("fixture-a", "image", "a.md")
        self.create_draft("fixture-b", "image", "b.md")
        rows = [(str(index), "记录", note_url(identity), "", "", "图文", "")
                for index, identity in enumerate(("fixture-b", "fixture-a"), 1)]
        target = self.output / "ledger.md"
        target.write_bytes(ledger.render_markdown((ledger.HEADINGS, *rows)))
        result = self.invoke("repair", "--what", "reconcile", "--apply", "--note-id", "fixture-a")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["metrics"]["updated"], 1)
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual([row["note_id"] for row in db.notes(conn, "default")], ["fixture-a"])
        self.assertEqual(set(ledger.parse_markdown(target.read_text("utf-8"))), {"fixture-a", "fixture-b"})

    def test_normalize_rescues_emoji_and_downgrades_false_done(self):
        token = "tok" + "4" * 12
        old = self.create_draft("fixture-v", "video", "旧逐字稿.md", summary="")
        source = old.read_text("utf-8").replace(note_url("fixture-v"), note_url("fixture-v") + "?xsec_token=" + token)
        source = source.replace("## 视频逐字稿", "> ⚠️ 须修复\n\n## 视频逐字稿")
        source = source.replace("## 核心总结", "## 📝 **内容总结：**\n\n- 修复成功")
        source = source.replace(VIDEO, VIDEO + "\u200b\n复制")
        old.write_text(source, "utf-8")
        bad = self.create_draft("fixture-bad", "image", "坏稿.md", summary="待你补充要点")
        result = self.invoke("repair", "--what", "normalize", "--apply")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["metrics"]["updated"], 2)
        repaired = parse_markdown_doc(old.read_text("utf-8"))
        self.assertEqual(repaired.fields["status"], "done")
        self.assertEqual(repaired.raw_text, VIDEO)
        self.assertEqual(repaired.summary, "- 修复成功")
        self.assertFalse(repaired.has_legacy_token or repaired.has_button or repaired.has_banner or repaired.has_zero_width)
        self.assertEqual(parse_markdown_doc(bad.read_text("utf-8")).fields["status"], "needs_review")

    def test_summary_uses_only_local_raw_and_never_extracts(self):
        draft = self.create_draft("fixture-i", "image", "原文.md", summary="", status="pending")
        result = self.invoke("repair", "--what", "summary", "--apply", "--note-id", "fixture-i")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual((result["metrics"]["updated"], result["metrics"]["dd_calls"]), (1, 0))
        self.summary.summarize.assert_called_once_with(IMAGE)
        self.browser.assert_not_called()
        self.assertEqual(parse_markdown_doc(draft.read_text("utf-8")).fields["status"], "done")
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM daily_budget").fetchone()[0], 0)

    def test_meta_links_assets_relative_to_note(self):
        local = self.create_draft("fixture-v", "video", "本地封面.md")
        shared = self.create_draft("fixture-i", "image", "共享封面.md")
        original_body = local.read_text("utf-8").split("\n---\n", 1)[1]
        for root, name in ((local.parent, "fixture-v.webp"), (self.output, "fixture-i.PNG")):
            assets = root / "assets"
            assets.mkdir(parents=True)
            (assets / name).write_bytes(b"fixture-cover")
        dry = self.invoke("repair", "--what", "meta")
        self.assertEqual(dry["metrics"]["planned"], 2)
        result = self.invoke("repair", "--what", "meta", "--apply")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(parse_markdown_doc(local.read_text("utf-8")).fields["cover"], "assets/fixture-v.webp")
        self.assertEqual(parse_markdown_doc(shared.read_text("utf-8")).fields["cover"], "../assets/fixture-i.PNG")
        self.assertEqual(local.read_text("utf-8").split("\n---\n", 1)[1], original_body)
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual([row[0] for row in conn.execute("SELECT meta_status FROM content_state")],
                             ["done", "done"])

    def test_v3_migration_preserves_existing_state_and_dry_run_does_not_upgrade(self):
        path = self.config.paths.db
        path.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            for migration in db.MIGRATIONS[:3]:
                for statement in migration:
                    conn.execute(statement)
            conn.execute("PRAGMA user_version = 3")
            db.merge_notes(conn, "default", [{"note_id": "fixture-v", "note_type": "video",
                                              "title": "标题", "collected_at": ""}], "incremental", db.utc_now())
        before = path.read_bytes()
        self.assertEqual(self.invoke("report")["metrics"]["budget"], None)
        self.assertEqual(self.invoke("repair", "--what", "transcript")["metrics"]["planned"], 1)
        self.assertEqual(path.read_bytes(), before)
        with db.database(path) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(db.notes(conn, "default")[0]["title"], "标题")
            self.assertEqual(db.budget_status(conn, "default", "2026-01-02", 36)["remaining_calls"], 36)

    def test_reconcile_keeps_matched_canonical_ledgers_and_normalizes_emoji_only_when_requested(self):
        draft = self.create_draft("fixture-v", "video", "valid.md")
        draft.write_text(draft.read_text("utf-8").replace("## 核心总结", "## 📝 视频总结："), "utf-8")
        rows = (ledger.HEADINGS, ("1", "记录", note_url("fixture-v"), "", "", "视频", "videos/valid.md"))
        markdown = self.output / "ledger.md"
        workbook = self.output / "ledger.xlsx"
        markdown.write_bytes(ledger.render_markdown(rows, sync_time="2026-01-02 10:35:00") + b"\n")
        workbook.write_bytes(ledger.render_xlsx(rows))
        baseline = self.snapshot()
        result = self.invoke("repair", "--what", "reconcile", "--apply")
        self.assertEqual(result["exit_code"], 0, result)
        for path in (draft, markdown, workbook):
            self.assertEqual(self.snapshot()[path.relative_to(self.root)], baseline[path.relative_to(self.root)])
        dispatch = self.invoke("dispatch")
        self.assertEqual((dispatch["exit_code"], dispatch["metrics"]["processed"]), (0, 0))
        self.browser.assert_not_called()
        result = self.invoke("repair", "--what", "normalize", "--apply")
        self.assertEqual((result["exit_code"], result["metrics"]["updated"]), (0, 1))
        self.assertIn("## 核心总结", draft.read_text("utf-8"))
