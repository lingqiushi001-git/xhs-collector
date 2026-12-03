import contextlib
import io
import json
import os
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from xhs_collector.cli import main
from xhs_collector.config import load_config
from xhs_collector.contract import Code, CollectorError
from xhs_collector.core.dispatch_service import DispatchService
from xhs_collector.core.quality_gate import parse_markdown_doc, render_markdown_doc
from xhs_collector.core.sync_service import SyncService
from xhs_collector.providers.base import ExtractResult, SummaryResult
from xhs_collector.store import db, ledger, publisher

from test_parser_regression import IMAGE, VIDEO

NOW = datetime(2026, 1, 1, 17, 0, tzinfo=timezone.utc)
VIDEO_RESULT = ExtractResult("ok", VIDEO + "\n📌 视频总结\n- 操作说明与核验步骤")
IMAGE_RESULT = ExtractResult("ok", IMAGE)
SUMMARY = SummaryResult("ok", "概括操作步骤。\n- 依次完成并复查结果。", "fixture-model", sent=True)


class Extraction:
    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []

    def get(self, note, fallback):
        identity = note["note_id"]
        self.calls.append(identity)
        return self.results.get(identity, fallback)

    def extract_video(self, note):
        return self.get(note, VIDEO_RESULT)

    def extract_image(self, note):
        return self.get(note, IMAGE_RESULT)


class DispatchTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "output"
        self.env = {"XHS_HOME": str(self.root / "private"), "XHS_OUTPUT_DIR": str(self.output),
                    "XHS_DISPATCH_INTERVAL_VIDEO_SEC": "[0, 0]",
                    "XHS_DISPATCH_INTERVAL_IMAGE_SEC": "[0, 0]"}
        self.config = load_config(Namespace(), self.env)
        self.provider = Extraction()
        self.summary = Mock()
        self.summary.summarize.return_value = SUMMARY
        self.sleep = Mock()
        self.run_id = ""

    def seed(self, *entries, title="同一标题"):
        notes = [{"note_id": identity, "note_type": kind, "title": title, "collected_at": ""}
                 for identity, kind in entries]
        with db.database(self.config.paths.db) as conn, conn:
            db.merge_notes(conn, "default", notes, "incremental", NOW.isoformat())

    def service(self, conn, **options):
        return DispatchService(
            self.config, conn, extraction_factory=lambda: self.provider,
            summary_provider=self.summary, sleep_fn=self.sleep, now_fn=lambda: NOW, **options,
        )

    def dispatch(self, **options):
        self.run_id = uuid4().hex
        self.metrics = {}
        with db.database(self.config.paths.db) as conn:
            self.service(conn).run(self.run_id, self.metrics, **options)
        return self.metrics

    def state(self, identity):
        with db.database(self.config.paths.db, readonly=True) as conn:
            return dict(db.content_record(conn, "default", identity))

    def budget(self):
        with db.database(self.config.paths.db, readonly=True) as conn:
            return db.budget_status(conn, "default", db.budget_date("Asia/Shanghai", NOW), 36)

    def test_mixes_image_under_note_limit_and_rebuilds_xlsx_once(self):
        self.seed(*[(f"fixture-v{i}", "video") for i in range(6)],
                  *[(f"fixture-i{i}", "image") for i in range(3)])
        with patch.object(ledger, "render_xlsx", wraps=ledger.render_xlsx) as render:
            metrics = self.dispatch(max_notes=4)
        self.assertEqual(self.provider.calls, ["fixture-v0", "fixture-v1", "fixture-v2", "fixture-i0"])
        self.assertEqual((metrics["processed"], metrics["calls_used"], metrics["succeeded"]), (4, 5, 4))
        render.assert_called_once()
        docs = sorted((self.output / "videos").glob("*.md"))
        self.assertEqual({path.name for path in docs}, {"【视频】同一标题.md", "【视频】同一标题-2.md",
                                                      "【视频】同一标题-3.md"})
        self.assertTrue(all(self.state(identity)["quality_status"] == "done" for identity in self.provider.calls))

    def test_one_call_gives_image_a_slot_and_preserves_raw_for_later(self):
        self.seed(("fixture-v", "video"), ("fixture-i", "image"))
        with self.assertRaises(CollectorError) as caught:
            self.dispatch(max_notes=2, max_calls=1)
        self.assertEqual(caught.exception.code, Code.PARTIAL_SUCCESS)
        self.assertEqual(self.provider.calls, ["fixture-i"])
        self.summary.summarize.assert_not_called()
        self.assertEqual(self.metrics["calls_used"], 1)
        self.assertEqual(self.state("fixture-i")["raw_text_status"], "done")
        self.assertEqual(self.state("fixture-i")["quality_status"], "pending")

    def test_call_limit_skips_extract_but_still_adopts_trailing_draft(self):
        self.seed(("fixture-a", "video"), ("fixture-b", "video"), ("fixture-c", "video"))
        draft = self.output / "videos" / "existing.md"
        draft.parent.mkdir(parents=True)
        draft.write_text(render_markdown_doc(
            {"note_id": "fixture-c", "kind": "视频", "status": "done"}, VIDEO, SUMMARY.text,
        ), encoding="utf-8")

        metrics = self.dispatch(max_notes=3, max_calls=1)

        self.assertEqual(self.provider.calls, ["fixture-a"])
        self.summary.summarize.assert_not_called()
        self.assertEqual((metrics["calls_used"], metrics["processed"], metrics["succeeded"]), (1, 2, 2))
        self.assertEqual(self.state("fixture-b")["quality_status"], "pending")
        adopted = self.state("fixture-c")
        self.assertEqual((adopted["quality_status"], adopted["document_path"]),
                         ("done", "videos/existing.md"))

    def test_budget_reserve_release_commit_and_local_date(self):
        self.assertEqual(db.budget_date("Asia/Shanghai", NOW), "2026-01-02")
        first = db.budget_date("Asia/Shanghai", NOW)
        with db.database(self.config.paths.db) as conn, db.database(self.config.paths.db) as other:
            self.assertTrue(db.reserve_call(conn, "default", first, 1))
            self.assertFalse(db.reserve_call(other, "default", first, 1))
            db.release_call(conn, "default", first)
            self.assertTrue(db.reserve_call(other, "default", first, 1))
            db.commit_call(other, "default", first)
            self.assertFalse(db.reserve_call(conn, "default", first, 1))
            with self.assertRaises(CollectorError) as caught:
                db.release_call(conn, "default", first)
            self.assertEqual(caught.exception.reason, "BUDGET_CORRUPTED")
            with conn:
                conn.execute("UPDATE daily_budget SET used_calls = -1")
        with self.assertRaises(CollectorError) as caught:
            self.dispatch()
        self.assertEqual((caught.exception.code, caught.exception.reason),
                         (Code.STATE_CORRUPTED, "BUDGET_CORRUPTED"))
        self.assertEqual(self.provider.calls, [])

    def test_shared_cap_between_dispatch_and_transcript_returns_next_midnight(self):
        self.env["XHS_DISPATCH_DAILY_CALL_CAP"] = "1"
        self.config = load_config(Namespace(), self.env)
        self.seed(("fixture-a", "video"), ("fixture-b", "video"))
        self.dispatch(max_notes=1)
        with self.assertRaises(CollectorError) as caught:
            self.dispatch(kind="transcript", note_id="fixture-b")
        self.assertEqual((caught.exception.code, caught.exception.retry_at),
                         (Code.QUOTA_OR_RATELIMIT, "2026-01-02T16:00:00+00:00"))
        self.assertEqual(self.provider.calls, ["fixture-a"])

    def test_transients_release_and_keep_streak_without_fail_count(self):
        self.seed(("fixture-a", "video"), ("fixture-b", "video"), ("fixture-c", "video"))
        self.provider.results = {
            "fixture-a": ExtractResult("ok", "正在分析"),
            "fixture-b": ExtractResult("page_transient", reason="no_input"),
            "fixture-c": ExtractResult("needs_review", reason="DD_RESPONSE_TIMEOUT", empty_like=True),
        }
        with self.assertRaises(CollectorError) as caught:
            self.dispatch()
        self.assertEqual(caught.exception.code, Code.PARTIAL_SUCCESS)
        self.assertEqual(self.budget()["used_calls"], 2)
        self.assertEqual(self.budget()["reserved_calls"], 0)
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual(db.channel_state(conn, "default", "dd")["consecutive_empty"], 2)
            self.assertEqual([row[0] for row in conn.execute("SELECT note_id FROM dispatch_state")],
                             ["fixture-a", "fixture-c"])

    def test_breaker_restores_existing_failures_cross_batch_and_blocks_retry(self):
        self.seed(*[(f"fixture-{i}", "video") for i in range(4)])
        self.provider.results = {f"fixture-{i}": ExtractResult("ok", "正在思考") for i in range(4)}
        with db.database(self.config.paths.db) as conn, conn:
            db.bump_dispatch_fail(conn, "default", "fixture-0", "EARLIER_FAILURE")
        with self.assertRaises(CollectorError):
            self.dispatch(max_notes=1)
        with self.assertRaises(CollectorError) as caught:
            self.dispatch()
        self.assertEqual((caught.exception.code, caught.exception.reason, caught.exception.retry_at),
                         (Code.QUOTA_OR_RATELIMIT, "DD_EMPTY_BREAKER", "2026-01-01T18:00:00+00:00"))
        self.assertEqual(self.provider.calls, ["fixture-0", "fixture-0", "fixture-1"])
        self.assertEqual(self.budget()["used_calls"], 3)
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual([tuple(row) for row in conn.execute(
                "SELECT note_id, fail_count, last_error FROM dispatch_state")],
                [("fixture-0", 1, "EARLIER_FAILURE")])
            self.assertEqual(self.state("fixture-1")["quality_status"], "needs_review")
        self.sleep.reset_mock()
        with self.assertRaises(CollectorError) as cooled:
            self.dispatch()
        self.assertEqual(cooled.exception.reason, "CHANNEL_COOLDOWN")
        self.assertEqual(cooled.exception.retry_at, caught.exception.retry_at)
        self.sleep.assert_not_called()

    def test_explicit_rate_limit_rolls_back_streak_without_charging_unsent_request(self):
        self.seed(("fixture-a", "video"), ("fixture-b", "video"), ("fixture-c", "video"))
        self.provider.results = {
            "fixture-a": ExtractResult("ok", "加载中"),
            "fixture-b": ExtractResult("channel_rate_limited", sent=False),
        }
        with self.assertRaises(CollectorError) as error:
            self.dispatch()
        self.assertEqual(error.exception.reason, "DD_RATE_LIMITED")
        self.assertEqual(self.provider.calls, ["fixture-a", "fixture-b"])
        self.assertEqual(self.budget()["used_calls"], 1)
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dispatch_state").fetchone()[0], 0)

    def test_ambiguous_refusal_never_skips_and_trusted_evidence_needs_confirmation(self):
        self.seed(("fixture-a", "video"))
        self.provider.results["fixture-a"] = ExtractResult("ok", "无法读取视频")
        for _ in range(3):
            with self.assertRaises(CollectorError):
                self.dispatch()
        self.assertEqual(self.state("fixture-a")["quality_status"], "needs_review")
        self.provider.results["fixture-a"] = ExtractResult("confirmed_unavailable", evidence="not_found")
        for _ in range(2):
            with self.assertRaises(CollectorError):
                self.dispatch()
            self.assertEqual(self.state("fixture-a")["quality_status"], "needs_review")
        with self.assertRaises(CollectorError):
            self.dispatch()
        self.assertEqual(self.state("fixture-a")["quality_status"], "confirmed_unavailable")
        self.assertIn("SKIPPED", (self.output / "ledger.md").read_text("utf-8"))

    def test_raw_draft_is_published_before_summary_and_offline_dispatch_recovers(self):
        self.seed(("fixture-raw", "image"))

        def fail_after_raw(raw):
            note = self.state("fixture-raw")
            self.assertEqual((note["raw_text_status"], note["quality_status"]), ("done", "pending"))
            path = self.output / note["document_path"]
            self.assertEqual(parse_markdown_doc(path.read_text("utf-8")).raw_text, IMAGE)
            return SummaryResult("needs_review", reason="LLM_TIMEOUT", sent=True)

        self.summary.summarize.side_effect = fail_after_raw
        with self.assertRaises(CollectorError):
            self.dispatch()
        self.summary.summarize.side_effect = None
        self.assertEqual(self.dispatch()["succeeded"], 1)
        self.assertEqual(self.provider.calls, ["fixture-raw"])
        self.assertEqual(self.budget()["used_calls"], 1)

    def test_interrupted_ledger_write_resumes_without_second_extraction(self):
        self.seed(("fixture-video", "video"))
        original = publisher.os.replace

        def interrupt(source, target):
            if target.suffix == ".xlsx":
                raise OSError("fixture interruption")
            return original(source, target)

        with patch.object(publisher.os, "replace", side_effect=interrupt), self.assertRaises(OSError):
            self.dispatch()
        previous_run = self.run_id
        self.assertTrue((self.output / "ledger.md").exists())
        self.assertFalse((self.output / "ledger.xlsx").exists())
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual([row["kind"] for row in publisher.pending(conn, "default")], ["ledger_md", "ledger_xlsx"])
        result = self.dispatch()
        self.assertTrue(result["resumed_publication"])
        self.assertEqual(self.provider.calls, ["fixture-video"])
        self.assertTrue((self.output / "ledger.xlsx").exists())
        with db.database(self.config.paths.db, readonly=True) as conn:
            run = conn.execute("SELECT state FROM dispatch_runs WHERE run_id = ?", (previous_run,)).fetchone()
            self.assertEqual(run["state"], "published")

    def test_interrupted_draft_publication_resumes_through_sync(self):
        self.seed(("fixture-video", "video"))
        original = publisher.os.replace

        def interrupt(source, target):
            if target.parent.name == "videos":
                raise OSError("fixture interruption")
            return original(source, target)

        with patch.object(publisher.os, "replace", side_effect=interrupt), self.assertRaises(OSError):
            self.dispatch()
        with db.database(self.config.paths.db) as conn:
            self.assertTrue(SyncService(self.config, conn).resume())
            self.assertFalse(SyncService(self.config, conn).resume())
        self.assertEqual(self.state("fixture-video")["quality_status"], "done")
        self.assertEqual(self.provider.calls, ["fixture-video"])
        self.assertTrue((self.output / "ledger.xlsx").is_file())

    def test_cli_daily_reuses_one_session_and_report_returns_both_runs(self):
        owner = "fixture-owner"
        with db.database(self.config.paths.db) as conn:
            db.bind_account(conn, "default", owner)
        session = Mock()
        session.identify.return_value = owner
        session.origin = "https://www.rednote.com"
        session.pages.return_value = iter([{"notes": [{"id": "fixture-v", "type": "video"}], "has_more": False}])
        factory = Mock(side_effect=lambda *args: contextlib.nullcontext(session))
        dian_factory = Mock(return_value=self.provider)

        def invoke(*args):
            output = io.StringIO()
            with patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(output):
                status = main(["--json", *args], fetcher_factory=factory, dian_factory=dian_factory)
            return status, json.loads(output.getvalue())

        status, result = invoke("run", "daily", "--max-calls", "1")
        self.assertEqual((status, result["stages"]), (0, {"sync": "OK", "dispatch": "OK"}))
        factory.assert_called_once()
        session.identify.assert_called_once()
        self.assertEqual(dian_factory.call_args.args[1:], (session.client, session.origin))
        self.assertEqual(self.provider.calls, ["fixture-v"])
        status, report = invoke("report", "--run-id", result["run_id"])
        self.assertEqual(status, 0)
        self.assertEqual(report["metrics"]["runs"]["sync"]["state"], "published")
        self.assertEqual(report["metrics"]["runs"]["dispatch"]["calls_used"], 1)
        self.assertEqual(report["metrics"]["budget"]["used_calls"], 1)
        session.pages.return_value = iter([{"notes": [], "has_more": False}])
        status, blocked = invoke("run", "daily")
        self.assertEqual((status, blocked["stages"]), (30, {"sync": "SAFETY_GUARD_TRIPPED", "dispatch": None}))
        self.assertEqual(dian_factory.call_count, 1)

        retry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds")
        with db.database(self.config.paths.db) as conn, conn:
            db.set_channel_state(conn, "default", "dd", cooldown_until=retry)
        session.pages.return_value = iter([
            {"notes": [{"id": "fixture-2", "type": "video"}], "has_more": False},
        ])
        status, cooled = invoke("run", "daily")
        self.assertEqual((status, cooled["stages"], cooled["retry_at"]),
                         (20, {"sync": "OK", "dispatch": "QUOTA_OR_RATELIMIT"}, retry))
        factory.reset_mock()
        status, cooled = invoke("dispatch")
        self.assertEqual((status, cooled["retry_at"]), (20, retry))
        factory.assert_not_called()
