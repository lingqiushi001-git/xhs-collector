import json
import tempfile
import unittest
from argparse import Namespace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from xhs_collector.config import load_config
from xhs_collector.contract import Code, CollectorError
from xhs_collector.core.sync_service import SyncService
from xhs_collector.store import db


class FakeFetcher:
    def __init__(self, pages, uid="fixture-account-a"):
        self.items = pages
        self.uid = uid
        self.read = 0

    def identify(self):
        return self.uid

    def pages(self):
        for page in self.items:
            self.read += 1
            yield page


def page(*ids, more=False):
    return {
        "notes": [{"note_id": note_id, "type": "video"} for note_id in ids],
        "has_more": more,
    }


class SyncTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.output = root / "ledger"
        self.paths = {"XHS_HOME": str(root / "state"), "XHS_OUTPUT_DIR": str(self.output)}
        self.config = load_config(Namespace(), self.paths)
        with db.database(self.config.paths.db) as conn:
            db.bind_account(conn, "default", "fixture-account-a")

    def sync(self, fetcher, mode="incremental", run_id=None):
        config = load_config(Namespace(mode=mode), self.paths)
        with db.database(config.paths.db) as conn:
            metrics = {}
            SyncService(config, conn).sync(fetcher, run_id or uuid4().hex, metrics)
            return metrics

    def outputs(self):
        return [
            (self.output / "ledger.md").read_bytes(),
            (self.output / "ledger.xlsx").read_bytes(),
            (self.config.paths.snapshots / "latest.json").read_bytes(),
        ]

    def test_zero_partial_repeated_and_wrong_account_keep_previous_versions(self):
        ids = [f"fixture-{index:02}" for index in range(20)]
        self.sync(FakeFetcher([page(*ids)]))
        baseline = self.outputs()
        repeated = page(*ids[:19], more=True)
        scenarios = [
            (FakeFetcher([page()]), "EMPTY_WITH_HISTORY"),
            (FakeFetcher([page(*ids[:18])]), "BELOW_HISTORY_THRESHOLD"),
            (FakeFetcher([page(*ids[:19], more=True)]), "CAPTURE_NOT_COMPLETE"),
            (FakeFetcher([repeated, repeated]), "REPEATED_PAGE"),
            (FakeFetcher([page(*ids)], uid="fixture-account-b"), "ACCOUNT_MISMATCH"),
        ]
        for fetcher, reason in scenarios:
            run_id = uuid4().hex
            with self.subTest(reason=reason):
                with self.assertRaises(CollectorError) as error:
                    self.sync(fetcher, mode="full", run_id=run_id)
                self.assertEqual((error.exception.code, error.exception.reason),
                                 (Code.SAFETY_GUARD_TRIPPED, reason))
                candidate = self.config.paths.snapshots / f"candidate-{run_id}.json"
                self.assertEqual(json.loads(candidate.read_text("utf-8"))["outcome"], reason)
                self.assertEqual(self.outputs(), baseline)
        self.assertEqual(scenarios[-1][0].read, 0)
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual(sum(row["status"] == "active" for row in db.notes(conn, "default")), 20)

    def test_five_percent_missing_passes_and_preserves_old_row(self):
        ids = [f"fixture-{index:02}" for index in range(20)]
        self.sync(FakeFetcher([page(*ids)]))
        self.sync(FakeFetcher([page(*reversed(ids[1:]))]), mode="full")
        with db.database(self.config.paths.db, readonly=True) as conn:
            entries = db.notes(conn, "default")
            self.assertEqual([row["note_id"] for row in entries], ids[::-1])
            self.assertEqual([row["sort_order"] for row in entries[:-1]], list(range(19)))
            self.assertEqual(entries[-1]["status"], "missing_once")
            self.assertGreaterEqual(entries[-1]["sort_order"], 19)

    def test_field_variants_deduplicate_and_mark_three_distinct_known_pages(self):
        data = json.loads((Path(__file__).parent / "fixtures" / "favorites.json").read_text("utf-8"))
        metrics = self.sync(FakeFetcher(data.values()))
        self.assertEqual((metrics["captured"], metrics["new"], metrics["pages"]), (3, 3, 2))
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual([row["author"] for row in db.notes(conn, "default")],
                             ["示例作者", "图文作者", ""])
        fetcher = FakeFetcher([
            page("fixture-04", more=True),
            page("fixture-01", more=True),
            page("fixture-02", more=True),
            page("fixture-03", more=True),
            page("fixture-05"),
        ])
        metrics = self.sync(fetcher)
        self.assertEqual((fetcher.read, metrics["new"], metrics["capture_end"]),
                         (4, 1, "early_stop_known_pages"))
        self.assertIn("fixture-04", self.outputs()[0].decode())
        self.assertNotIn("fixture-05", self.outputs()[0].decode())

    def test_incremental_refresh_moves_captured_batch_ahead_in_page_order(self):
        self.sync(FakeFetcher([page("fixture-z", "fixture-a", "fixture-m")]))
        self.sync(FakeFetcher([page("fixture-m", "fixture-new", more=True), page("fixture-z")]))
        with db.database(self.config.paths.db, readonly=True) as conn:
            entries = db.notes(conn, "default")
        self.assertEqual([row["note_id"] for row in entries],
                         ["fixture-m", "fixture-new", "fixture-z", "fixture-a"])
        self.assertEqual([row["sort_order"] for row in entries], [-3, -2, -1, 1])
        self.assertIn("最新一条标识 = `fixture-m`", self.outputs()[0].decode())

    def test_author_and_private_token_are_sanitized_and_preserved_on_empty_update(self):
        token = "tok" + "1" * 12
        run_id = uuid4().hex
        self.paths["XHS_TIMEZONE"] = "America/New_York"
        first_page = {"has_more": False, "notes": [{
            "user": {"nickname": "外层作者"},
            "collected_at": "2025-02-01T11:22:33+08:00",
            "note_card": {"id": "fixture-authored", "type": "normal",
                          "user": {"nickname": "示\x00例作者"},
                          "xsec_token": token[:5] + "\r\n\x00" + token[5:]},
        }]}
        with patch("xhs_collector.store.db.utc_now", return_value="2025-02-02T12:34:56+00:00"):
            self.sync(FakeFetcher([first_page]), run_id=run_id)
        markdown, workbook, latest = self.outputs()
        candidate = self.config.paths.snapshots / f"candidate-{run_id}.json"
        self.assertTrue(markdown.decode().startswith(
            "# 小红书收藏记录\n\n> 累计收藏数：1\n"
            "> 上次同步定位：最新一条标识 = `fixture-authored`，"
            "收藏时间 = `2025-02-01T11:22:33+08:00`，同步时间 = `2025-02-02 07:34:56`\n\n"
        ))
        self.assertIn("/fixture-authored | 示例作者 |", markdown.decode())
        with ZipFile(BytesIO(workbook)) as archive:
            workbook_parts = [archive.read(name) for name in archive.namelist()]
            self.assertIn("示例作者".encode(), archive.read("xl/worksheets/sheet1.xml"))
        for payload in [markdown, workbook, latest, candidate.read_bytes(), *workbook_parts]:
            self.assertNotIn(token.encode(), payload)
            self.assertNotIn(b"xsec_token", payload)
        self.assertEqual(json.loads(latest)["notes"][0]["author"], "示例作者")

        def stored_fields():
            with db.database(self.config.paths.db, readonly=True) as conn:
                row = conn.execute("SELECT author, xsec_token FROM collect_state").fetchone()
                return tuple(row)

        self.assertEqual(stored_fields(), ("示例作者", token))
        self.sync(FakeFetcher([page("fixture-authored")]))
        self.assertEqual(stored_fields(), ("示例作者", token))
        new_tok = "tok" + "2" * 12
        self.sync(FakeFetcher([{"has_more": False, "notes": [{
            "id": "fixture-authored", "user": {"nickname": "更新作者" * 80}, "xsec_token": new_tok,
        }]}]))
        self.assertEqual(stored_fields(), (("更新作者" * 80)[:256], new_tok))

    def test_rejected_capture_omits_token_from_candidate_snapshot(self):
        token = "tok" + "5" * 12
        run_id = uuid4().hex
        repeated = {"has_more": True, "notes": [{"id": "fixture-repeated", "xsec_token": token}]}
        with self.assertRaises(CollectorError) as error:
            self.sync(FakeFetcher([repeated, repeated]), run_id=run_id)
        self.assertEqual(error.exception.reason, "REPEATED_PAGE")
        candidate = (self.config.paths.snapshots / f"candidate-{run_id}.json").read_text("utf-8")
        self.assertNotIn(token, candidate)
        self.assertNotIn("xsec_token", candidate)
        self.assertEqual(json.loads(candidate)["notes"][0]["note_id"], "fixture-repeated")
        self.assertFalse((self.config.paths.snapshots / "latest.json").exists())

    def test_manual_and_unmanaged_ledgers_are_preserved(self):
        self.output.mkdir()
        target = self.output / "ledger.md"
        target.write_bytes(b"preexisting")
        with self.assertRaises(CollectorError) as error:
            self.sync(FakeFetcher([page("fixture-01")]))
        self.assertEqual(error.exception.reason, "PUBLISH_TARGET_CHANGED")
        self.assertEqual(target.read_bytes(), b"preexisting")
        target.unlink()
        self.sync(FakeFetcher([page("fixture-01")]))
        target.write_bytes(b"edited")
        with self.assertRaises(CollectorError) as error:
            self.sync(FakeFetcher([page("fixture-02")]))
        self.assertEqual(error.exception.reason, "PUBLISH_TARGET_CHANGED")
        self.assertEqual(target.read_bytes(), b"edited")
        with db.database(self.config.paths.db, readonly=True) as conn:
            self.assertEqual([row["note_id"] for row in db.notes(conn, "default")], ["fixture-01"])

    def test_failed_second_file_can_resume_using_the_planned_hashes(self):
        self.sync(FakeFetcher([page("fixture-01")]))
        old_md, old_xlsx, old_snapshot = self.outputs()
        from xhs_collector.store.publisher import os as publisher_os
        original = publisher_os.replace

        def interrupt(source, target):
            if target.suffix == ".xlsx":
                raise OSError("simulated write interruption")
            return original(source, target)

        with patch("xhs_collector.store.publisher.os.replace", side_effect=interrupt):
            with self.assertRaises(OSError):
                self.sync(FakeFetcher([page("fixture-02")]))
        interim = self.outputs()
        self.assertNotEqual(interim[0], old_md)
        self.assertEqual(interim[1:], [old_xlsx, old_snapshot])
        with db.database(self.config.paths.db) as conn:
            service = SyncService(self.config, conn)
            self.assertTrue(service.resume())
            self.assertFalse(service.resume())
        self.assertEqual(self.outputs()[0], interim[0])
        self.assertNotEqual(self.outputs()[1], old_xlsx)
        self.assertNotEqual(self.outputs()[2], old_snapshot)

    def test_wrong_account_cannot_bind_existing_profile(self):
        with db.database(self.config.paths.db) as conn:
            with self.assertRaises(CollectorError):
                db.bind_account(conn, "default", "fixture-account-b")
            self.assertEqual(db.account(conn, "default")["uid"], "fixture-account-a")
