import base64
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unicodedata
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from xhs_collector.cli import main
from xhs_collector.core.quality_gate import parse_markdown_doc
from xhs_collector.platform.lock import hold_lock
from xhs_collector.store import db, ledger, publisher

from test_dispatch_service import SUMMARY, Extraction


REPO = Path(__file__).resolve().parents[1]
TOKEN = "fixture" + "7" * 16
VIDEO_ID = "fixture-video"
IMAGE_ID = "fixture-image"
STAMP = "2025-01-02T03:04:05+00:00"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7xkAAAAASUVORK5CYII="
)


class DeviceAProvider:
    client = object()
    origin = "https://example.invalid"

    def identify(self, timeout=None):
        return "fixture-account"

    def pages(self):
        yield {"has_more": False, "notes": [
            {"note_id": VIDEO_ID, "type": "video", "title": "合成视频",
             "user": {"nickname": "演示用户"}, "collected_at": STAMP, "xsec_token": TOKEN},
            {"note_id": IMAGE_ID, "type": "normal", "title": "合成图文",
             "user": {"nickname": "合成作者"}, "collected_at": STAMP, "xsec_token": TOKEN},
        ]}

    def summarize(self, raw_text):
        return SUMMARY


def snapshot(root):
    result = {}
    for path in root.rglob("*"):
        result[path.relative_to(root).as_posix()] = (
            None if path.is_dir() else (path.stat().st_mtime_ns, path.read_bytes())
        )
    return result


class P3ReusabilityTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = {key: val for key, val in os.environ.items() if not key.startswith("XHS_")}
        self.env.update(PYTHONPATH=str(REPO / "src"), XHS_TIMEZONE="UTC",
                        XHS_DISPATCH_INTERVAL_VIDEO_SEC="[0, 0]",
                        XHS_DISPATCH_INTERVAL_IMAGE_SEC="[0, 0]")

    def environment(self, home):
        return {**self.env, "XHS_HOME": str(home)}

    def payload(self, stdout, returncode, expected=0):
        payload = json.loads(stdout)
        self.assertIsInstance(payload, dict)
        self.assertEqual(len(stdout.splitlines()), 1)
        self.assertEqual(returncode, payload["exit_code"], payload)
        self.assertEqual(returncode, expected, payload)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(set(payload), {"schema_version", "run_id", "profile", "exit_code", "code",
                                        "stop_reason", "retry_at", "stages", "metrics"})
        self.assertNotIn(TOKEN, stdout)
        self.assertNotIn("xsec_token", stdout)
        self.assertNotIn(str(self.root), stdout)
        return payload

    def invoke(self, home, profile, output, *args, expected=0):
        process = subprocess.run(
            [sys.executable, "-m", "xhs_collector.cli", "--json", "--profile", profile,
             "--output-dir", str(output), *args],
            cwd=self.root, env=self.environment(home), capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(process.stderr, "")
        payload = self.payload(process.stdout, process.returncode, expected)
        self.assertEqual(payload["profile"], profile)
        return payload

    def produce_on_device_a(self, home, output):
        provider, extraction = DeviceAProvider(), Extraction()
        for args in (("init",), ("auth", "login"), ("run", "daily")):
            stdout = io.StringIO()
            with patch.dict(os.environ, self.environment(home), clear=True), contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(io.StringIO()):
                status = main(
                    ["--json", "--profile", "dev_a", "--output-dir", str(output), *args],
                    fetcher_factory=lambda *a, **k: contextlib.nullcontext(provider),
                    dian_factory=lambda *a: extraction, summary_provider=provider,
                )
            result = self.payload(stdout.getvalue(), status)
        self.assertEqual(result["metrics"]["dispatch"]["succeeded"], 2)
        self.assertEqual(extraction.calls, [VIDEO_ID, IMAGE_ID])
        assets = output / "assets"
        assets.mkdir()
        for note_id in (VIDEO_ID, IMAGE_ID):
            (assets / (note_id + ".png")).write_bytes(PNG)
        self.assertEqual(self.invoke(home, "dev_a", output, "repair", "--what", "meta", "--apply")[
            "metrics"]["updated"], 2)

    def test_new_device_rebuilds_state_without_broken_links_or_duplicate_drafts(self):
        home_a, home_b, output = (self.root / name for name in ("home_a", "home_b", "shared_out"))
        self.produce_on_device_a(home_a, output)
        prior_a, shared = snapshot(home_a), snapshot(output)
        expected_docs = {VIDEO_ID: ("video", "videos/【视频】合成视频.md", "合成视频", "演示用户", "diandian"),
                         IMAGE_ID: ("image", "images/【图文】合成图文.md", "合成图文", "合成作者", "fixture-model")}
        self.assertEqual({name for name, item in shared.items() if item is not None},
                         {"ledger.md", "ledger.xlsx", *(row[1] for row in expected_docs.values()),
                          f"assets/{VIDEO_ID}.png", f"assets/{IMAGE_ID}.png"})
        markdown = (output / "ledger.md").read_text("utf-8")
        self.assertIn("| 序号 | 标题 | 链接 | 作者 | 收藏时间 | 类型 | 文档路径 |", markdown)
        self.assertEqual(list(ledger.parse_markdown(markdown)), [VIDEO_ID, IMAGE_ID])
        with zipfile.ZipFile(output / "ledger.xlsx") as workbook:
            sheets = [workbook.read(name) for name in workbook.namelist()]
            table = ET.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
        fields = [[cell.text for cell in row.findall(".//{*}t")] for row in table.findall(".//{*}row")]
        self.assertEqual(tuple(fields[0]), ledger.HEADINGS)
        self.assertEqual([len(row) for row in fields], [7, 7, 7])
        self.assertEqual([row[-1] for row in fields[1:]], [row[1] for row in expected_docs.values()])
        for content in [item[1] for item in shared.values() if item is not None] + sheets:
            self.assertNotIn(TOKEN.encode(), content)
            self.assertNotIn(b"xsec_token", content)

        self.assertFalse(home_b.exists())
        self.invoke(home_b, "dev_b", output, "init")
        prior_b = snapshot(home_b)
        expected_root = str(output.resolve())
        if sys.platform in ("win32", "darwin"):
            expected_root = os.path.normcase(expected_root).casefold()
        if sys.platform == "darwin":
            expected_root = unicodedata.normalize("NFC", expected_root)
        for home, profile in ((home_a, "dev_a"), (home_b, "dev_b")):
            entry = json.loads((home / "owners" / f"{profile}.json").read_text("utf-8"))
            self.assertEqual(entry, {"profile": profile, "canonical_root": expected_root,
                                     "root_hash": hashlib.sha256(os.fsencode(expected_root)).hexdigest()})
        preview = self.invoke(home_b, "dev_b", output, "repair", "--what", "reconcile", "--dry-run")["metrics"]
        self.assertTrue(preview["dry_run"])
        self.assertEqual((preview["planned"], preview["broken_links"], preview["duplicate_drafts"],
                          preview["supplement_links"], preview["missing"]), (2, 0, 0, 0, 0))
        self.assertEqual(snapshot(home_b), prior_b)
        self.assertEqual(snapshot(output), shared)
        applied = self.invoke(home_b, "dev_b", output, "repair", "--what", "reconcile", "--apply")["metrics"]
        self.assertEqual((applied["updated"], applied["broken_links"], applied["duplicate_drafts"]), (2, 0, 0))
        report = self.invoke(home_b, "dev_b", output, "report")["metrics"]
        self.assertEqual(report["collection"], {"active": 2})
        self.assertEqual(report["quality"], {"done": 2})
        self.assertEqual(report["backlog"], {"video": 0, "image": 0})
        self.assertEqual((report["missing_document_links"], report["pending_publications"],
                          report["budget"]["used_calls"]), (0, 0, 0))
        dispatched = self.invoke(home_b, "dev_b", output, "dispatch")["metrics"]
        self.assertEqual((dispatched["processed"], dispatched["calls_used"]), (0, 0))
        self.assertEqual(snapshot(output), shared)
        self.assertEqual(snapshot(home_a), prior_a)

        with db.database(home_b / "profiles" / "dev_b" / "state.db", readonly=True) as conn:
            self.assertIsNone(db.account(conn, "dev_b"))
            records = db.notes(conn, "dev_b")
            self.assertEqual([row["note_id"] for row in records], [VIDEO_ID, IMAGE_ID])
            for note_id, (kind, path, title, author, model) in expected_docs.items():
                doc = output / path
                meta = parse_markdown_doc(doc.read_text("utf-8"))
                self.assertEqual(meta.fields["cover"], f"../assets/{note_id}.png")
                self.assertEqual((doc.parent / meta.fields["cover"]).resolve().read_bytes(), PNG)
                digest = publisher.file_digest(doc)
                row = db.content_record(conn, "dev_b", note_id)
                self.assertEqual((row["note_type"], row["title"], row["author"], row["collected_at"], row["xsec_token"]),
                                 (kind, title, author, STAMP, ""))
                self.assertEqual((row["document_path"], row["content_hash"], row["draft_md"], row["summary_model"]),
                                 (path, digest, digest, model))
                self.assertEqual([row[key] for key in ("raw_text_status", "summary_status", "meta_status", "quality_status")],
                                 ["done"] * 4)
            expected_hashes = (publisher.file_digest(output / "ledger.md"),
                               publisher.file_digest(output / "ledger.xlsx"))
            rows = conn.execute("SELECT ledger_md, ledger_xlsx FROM publish_state").fetchall()
            self.assertEqual([tuple(row) for row in rows], [expected_hashes, expected_hashes])

    def test_other_profile_cannot_touch_same_or_nested_output(self):
        home = self.root / "home"
        output = self.root / "workspace" / "shared_out"
        output.mkdir(parents=True)
        (output / "untouched.txt").write_text("fixture", "utf-8")
        self.invoke(home, "profile_a", output, "init")
        local, shared = snapshot(home), snapshot(output)
        for args in (("doctor",), ("repair", "--what", "reconcile", "--dry-run")):
            with self.subTest(args=args):
                result = self.invoke(home, "profile_b", output, *args, expected=50)
                self.assertEqual(result["stop_reason"], "OUTPUT_DIR_OWNED_BY_OTHER_PROFILE")
                if args == ("doctor",):
                    self.assertIs(result["metrics"]["local"]["output_owner_conflict"], True)
                self.assertEqual(snapshot(home), local)
        commands = (("init",), ("sync",), ("dispatch",), ("run", "daily"),
                    ("repair", "--what", "reconcile", "--apply"))
        for root in (output, output / "child", output.parent):
            for args in commands:
                with self.subTest(root=root.name, args=args):
                    result = self.invoke(home, "profile_b", root, *args, expected=50)
                    self.assertEqual((result["code"], result["stop_reason"]),
                                     ("CONFIG_INVALID", "OUTPUT_DIR_OWNED_BY_OTHER_PROFILE"))
                    self.assertEqual(snapshot(output), shared)
        self.assertFalse((home / "profiles" / "profile_b").exists())
        self.assertFalse((home / "owners" / "profile_b.json").exists())

    def test_two_profiles_keep_database_browser_and_daily_budget_isolated(self):
        home = self.root / "home"
        out_a, out_b = self.root / "out_a", self.root / "out_ab"
        for profile, output in (("profile_a", out_a), ("profile_b", out_b)):
            self.invoke(home, profile, output, "init")
        a = home / "profiles" / "profile_a"
        b = home / "profiles" / "profile_b"
        self.assertTrue((a / "browser").is_dir() and (b / "browser").is_dir())
        self.assertFalse((a / "browser").samefile(b / "browser"))
        self.assertFalse((a / "state.db").samefile(b / "state.db"))
        (a / "browser" / "fixture").write_text("browser-a", "utf-8")
        with db.database(a / "state.db") as conn:
            db.bind_account(conn, "profile_a", "fixture-a")
            day = db.budget_date("UTC")
            self.assertTrue(db.reserve_call(conn, "profile_a", day, 36))
            db.commit_call(conn, "profile_a", day)
        self.assertFalse((b / "browser" / "fixture").exists())
        with db.database(b / "state.db", readonly=True) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM profile_auth").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM daily_budget").fetchone()[0], 0)
        report_a = self.invoke(home, "profile_a", out_a, "report")["metrics"]
        report_b = self.invoke(home, "profile_b", out_b, "report")["metrics"]
        self.assertEqual((report_a["budget"]["used_calls"], report_b["budget"]["used_calls"]), (1, 0))

    def test_output_path_case_follows_platform_rules(self):
        home = self.root / "home"
        output = self.root / "Shared"
        self.invoke(home, "profile_a", output, "init")
        folded = sys.platform in ("win32", "darwin")
        diagnosis = self.invoke(home, "profile_b", self.root / "shared" / "nested", "doctor",
                                expected=50 if folded else 0)
        self.assertIs(diagnosis["metrics"]["local"]["output_owner_conflict"], folded)

    def test_macos_unicode_alias_is_the_same_output(self):
        home = self.root / "home"
        output = self.root / "caf\u00e9"
        alias = self.root / "cafe\u0301"
        output.mkdir()
        self.invoke(home, "profile_a", output, "init")
        folded = sys.platform == "darwin"
        result = self.invoke(home, "profile_b", alias, "doctor", expected=50 if folded else 0)
        self.assertIs(result["metrics"]["local"]["output_owner_conflict"], folded)

    def test_symlink_alias_resolves_to_the_registered_output(self):
        home, output, alias = (self.root / name for name in ("home", "output", "alias"))
        output.mkdir()
        try:
            alias.symlink_to(output, target_is_directory=True)
        except (NotImplementedError, OSError) as error:
            self.skipTest(f"directory symlinks unavailable: {error}")
        self.invoke(home, "profile_a", output, "init")
        result = self.invoke(home, "profile_b", alias, "repair", "--dry-run", expected=50)
        self.assertEqual(result["stop_reason"], "OUTPUT_DIR_OWNED_BY_OTHER_PROFILE")

    def test_second_host_commands_emit_one_json_object(self):
        home = self.root / "fresh_home"
        output = self.root / "output"
        doctor = self.invoke(home, "second_host", output, "doctor")
        self.assertIs(doctor["metrics"]["local"]["output_owner_conflict"], False)
        self.assertFalse(home.exists())
        for args in (("init",), ("repair", "--dry-run"), ("report",), ("dispatch",)):
            with self.subTest(args=args):
                self.assertEqual(self.invoke(home, "second_host", output, *args)["code"], "OK")

    def test_owners_lock_is_used_and_readonly_checks_do_not_create_it(self):
        home = self.root / "home"
        output = self.root / "output"
        self.invoke(home, "profile_a", output, "repair", "--dry-run")
        self.assertFalse(home.exists())
        with hold_lock(home / "locks" / "owners.lock"):
            for args in (("init",), ("repair", "--dry-run"), ("doctor",)):
                with self.subTest(args=args):
                    self.invoke(home, "profile_a", output, *args, expected=12)
        self.assertFalse((home / "owners").exists())
        self.invoke(home, "profile_a", output, "dispatch")
        before = snapshot(home / "owners")
        self.invoke(home, "profile_a", output, "init")
        self.assertEqual(snapshot(home / "owners"), before)

    def test_rejected_output_change_keeps_existing_publication_ownership(self):
        home = self.root / "home"
        original, alternate = self.root / "original", self.root / "alternate"
        self.produce_on_device_a(home, original)
        before = snapshot(home / "owners")
        changed = self.invoke(home, "dev_a", alternate, "dispatch", expected=50)
        self.assertEqual(changed["stop_reason"], "OUTPUT_LAYOUT_CHANGED")
        self.assertEqual(snapshot(home / "owners"), before)
        blocked = self.invoke(home, "profile_b", original, "init", expected=50)
        self.assertEqual(blocked["stop_reason"], "OUTPUT_DIR_OWNED_BY_OTHER_PROFILE")

        # P2 kept the publication binding in SQLite, with no ownership registry.
        (home / "owners" / "dev_a.json").unlink()
        (home / "owners").rmdir()
        (home / "locks" / "owners.lock").unlink()
        changed = self.invoke(home, "dev_a", alternate, "init", expected=50)
        self.assertEqual(changed["stop_reason"], "OUTPUT_LAYOUT_CHANGED")
        self.assertFalse((home / "owners").exists())
        self.invoke(home, "dev_a", original, "init")
        self.assertEqual(snapshot(home / "owners")["dev_a.json"][1], before["dev_a.json"][1])
