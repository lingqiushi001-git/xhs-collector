import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xhs_collector import __version__
from xhs_collector.cli import main
from xhs_collector.store import db


class ModuleEntrypointTest(unittest.TestCase):
    def test_module_version_returns_single_line_json(self):
        process = subprocess.run(
            [sys.executable, "-m", "xhs_collector", "--json", "--version"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(len(process.stdout.splitlines()), 1)
        result = json.loads(process.stdout)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["metrics"]["version"], __version__)

    def test_module_help_returns_json_envelope(self):
        process = subprocess.run(
            [sys.executable, "-m", "xhs_collector", "--json", "--help"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertEqual(set(result), {"schema_version", "run_id", "profile", "exit_code", "code",
                                       "stop_reason", "retry_at", "stages", "metrics"})
        self.assertEqual((result["schema_version"], result["exit_code"], result["code"]), (1, 0, "OK"))
        self.assertEqual(result["stages"], {"sync": None, "dispatch": None})
        self.assertIn("report", result["metrics"]["help"])


class FixtureFetcher:
    def identify(self, timeout=None):
        return "fixture-owner"

    def pages(self):
        yield {"notes": [{"note_id": "fixture-video", "type": "video"}], "has_more": False}


@contextlib.contextmanager
def fixture_browser(*args, **kwargs):
    yield FixtureFetcher()


class CLITest(unittest.TestCase):
    doctor_local_keys = {
        "browser_available", "private_directory_reachable", "lock_driver", "lock_directory_reachable",
        "output_directory_exists", "output_directory_writable", "output_owner_conflict",
        "credential_variable_present",
    }

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.home = self.root / "private"
        self.output = self.root / "generated"
        env = patch.dict(os.environ, {"XHS_HOME": str(self.home)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, *args, fetcher_factory=fixture_browser):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = main(list(args), fetcher_factory=fetcher_factory)
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        result = json.loads(lines[0])
        self.assertEqual(result["exit_code"], status)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(set(result), {"schema_version", "run_id", "profile", "exit_code", "code",
                                       "stop_reason", "retry_at", "stages", "metrics"})
        self.assertEqual(set(result["stages"]), {"sync", "dispatch"})
        self.assertNotIn(str(self.root), lines[0])
        self.assertNotIn("fixture-owner", lines[0])
        return result, stderr.getvalue()

    def test_plain_text_version(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = main(["--version"])
        self.assertEqual(status, 0)
        self.assertEqual(stdout.getvalue(), f"xhs-collector {__version__}\n")

    def test_json_version(self):
        result, _ = self.invoke("--json", "--version")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["metrics"]["version"], __version__)

    def test_unconfigured_doctor_has_typed_result_and_is_read_only(self):
        result, _ = self.invoke("--json", "doctor")
        self.assertEqual((result["exit_code"], result["code"]), (50, "CONFIG_INVALID"))
        self.assertFalse(result["metrics"]["config"]["valid"])
        self.assertIsInstance(result["metrics"]["local"]["browser_available"], bool)
        self.assertIsInstance(result["metrics"]["local"]["output_directory_writable"], bool)
        self.assertEqual(set(result["metrics"]["capabilities"]), {"video_transcript", "image_extract", "summary"})
        llm = result["metrics"]["llm"]
        self.assertEqual(set(llm), {"base_url_configured", "model_configured"})
        for configured in llm.values():
            self.assertIsInstance(configured, bool)
        self.assertEqual(result["metrics"]["remote"], "unverified")
        self.assertFalse(self.home.exists())

    def test_doctor_reports_unavailable_private_directory(self):
        home = self.home.resolve()
        unavailable = {home, *home.parents}
        original_exists = Path.exists

        def exists(path):
            return path not in unavailable and original_exists(path)

        with patch.object(Path, "exists", exists):
            result, _ = self.invoke("--json", "doctor")
        self.assertEqual((result["exit_code"], result["code"], result["stop_reason"]),
                         (50, "CONFIG_INVALID", "PRIVATE_DIRECTORY_UNAVAILABLE"))
        config, local = result["metrics"]["config"], result["metrics"]["local"]
        self.assertEqual(set(config), {"valid", "file_present", "output_configured"})
        self.assertIs(config["valid"], False)
        self.assertIsInstance(local, dict)
        self.assertEqual(set(local), self.doctor_local_keys)
        self.assertIs(local["private_directory_reachable"], False)
        self.assertIs(local["lock_directory_reachable"], False)

    def test_doctor_reports_typed_metrics_when_config_validation_fails(self):
        result, _ = self.invoke("--json", "doctor", "--config", "missing.yaml")
        self.assertEqual((result["exit_code"], result["code"], result["stop_reason"]),
                         (50, "CONFIG_INVALID", "CONFIG_VALIDATION_FAILED"))
        config, local = result["metrics"]["config"], result["metrics"]["local"]
        self.assertEqual(set(config), {"valid", "file_present", "output_configured"})
        self.assertIs(config["valid"], False)
        self.assertIsInstance(local, dict)
        self.assertEqual(set(local), self.doctor_local_keys)
        self.assertIsNone(local["browser_available"])
        self.assertIsNone(local["credential_variable_present"])
        self.assertIs(local["output_directory_writable"], False)
        self.assertEqual(result["metrics"]["capabilities"], {
            "video_transcript": None, "image_extract": None, "summary": None,
        })
        self.assertEqual(result["metrics"]["llm"], {"base_url_configured": None, "model_configured": None})
        self.assertEqual(result["metrics"]["remote"], "unverified")

    def test_doctor_reports_effective_config_and_output_writability(self):
        self.output.mkdir()
        output = self.output.resolve()
        original_access = os.access
        base_url = "https://example.invalid/v1"
        model = "demo-model"

        def access(path, mode):
            if path == output:
                return False
            return original_access(path, mode)

        with patch.dict(os.environ, {
            "XHS_CAPABILITIES_SUMMARY": "disabled",
            "XHS_LLM_BASE_URL": base_url,
            "XHS_LLM_MODEL": model,
        }):
            args = ("--json", "doctor", "--output-dir", str(self.output))
            result, _ = self.invoke(*args)
            with patch("xhs_collector.cli.os.access", side_effect=access):
                unwritable_result, _ = self.invoke(*args)

        for response, writable in ((result, True), (unwritable_result, False)):
            with self.subTest(writable=writable):
                self.assertEqual(response["exit_code"], 0)
                metrics = response["metrics"]
                self.assertEqual(metrics["capabilities"]["summary"], "disabled")
                self.assertEqual(metrics["llm"], {"base_url_configured": True, "model_configured": True})
                serialized = json.dumps(response)
                self.assertNotIn(base_url, serialized)
                self.assertNotIn(model, serialized)
                self.assertIs(metrics["local"]["output_directory_exists"], True)
                self.assertIs(metrics["local"]["output_directory_writable"], writable)

    def test_p2_commands_validate_configuration(self):
        for args in (("dispatch", "--max-calls", "1"), ("run", "daily"),
                     ("repair", "--what", "reconcile")):
            result, _ = self.invoke(*args, "--json", "--config", "missing.yaml")
            self.assertEqual((result["exit_code"], result["code"]), (50, "CONFIG_INVALID"))
        self.assertFalse(self.home.exists())

    def test_dispatch_and_repair_can_run_offline_and_daily_reports_auth_block(self):
        common = ("--output-dir", str(self.output), "--json")
        result, _ = self.invoke("repair", "--what", "reconcile", *common,
                                fetcher_factory=lambda *args, **kwargs: self.fail("browser opened"))
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["metrics"]["dry_run"])
        self.assertFalse(self.home.exists())
        result, _ = self.invoke("dispatch", "--max-calls", "1", *common,
                                fetcher_factory=lambda *args, **kwargs: self.fail("browser opened"))
        self.assertEqual(result["stages"]["dispatch"], "OK")
        self.assertEqual(result["metrics"]["calls_used"], 0)
        result, _ = self.invoke("run", "daily", *common,
                                fetcher_factory=lambda *args, **kwargs: self.fail("browser opened"))
        self.assertEqual(result["exit_code"], 10)
        self.assertEqual(result["stages"], {"sync": "AUTH_REQUIRED", "dispatch": None})

    def test_p2_rejects_incompatible_options_and_nonpositive_limits(self):
        for args in (("dispatch", "--max-calls", "0"), ("run", "daily", "--max-notes", "-1"),
                     ("repair", "--apply", "--dry-run"), ("repair", "--note-id", "invalid/path")):
            with self.subTest(args=args):
                result, _ = self.invoke(*args, "--json")
                self.assertEqual(result["stop_reason"], "INVALID_ARGUMENTS")
        self.assertFalse(self.home.exists())

    def test_argument_error_and_help_are_json(self):
        result, _ = self.invoke("--json", "sync", "--mode", "unexpected")
        self.assertEqual(result["stop_reason"], "INVALID_ARGUMENTS")
        for args, usage, option in (
            (("--json", "--help"), "usage: xhs-collector [", "report"),
            (("--json", "doctor", "--help"), "usage: xhs-collector doctor", "--version"),
            (("auth", "status", "--json", "--help"), "usage: xhs-collector auth status", "--verify"),
            (("--config", "doctor", "--json", "--help"), "usage: xhs-collector [", "report"),
        ):
            with self.subTest(args=args):
                result, _ = self.invoke(*args)
                self.assertEqual(result["exit_code"], 0)
                help_text = result["metrics"]["help"]
                self.assertTrue(help_text.startswith(usage))
                self.assertIn(option, help_text)

    def test_invalid_json_option_value_returns_json_error(self):
        for args in (("--json=true", "doctor"), ("--json=true", "--help"), ("--version", "--json=true")):
            with self.subTest(args=args):
                result, _ = self.invoke(*args)
                self.assertEqual((result["exit_code"], result["code"], result["stop_reason"]),
                                 (50, "CONFIG_INVALID", "INVALID_ARGUMENTS"))

    def test_offline_status_requires_an_account(self):
        result, _ = self.invoke("auth", "status", "--json")
        self.assertEqual(result["exit_code"], 10)
        self.assertFalse(result["metrics"]["bound"])
        self.assertFalse(self.home.exists())

    def test_unexpected_backend_error_keeps_json_and_masks_details(self):
        detail = str(self.root / "private-error-data")
        with patch("xhs_collector.cli.detect_browser", side_effect=RuntimeError(detail)):
            result, stderr = self.invoke("--json", "doctor")
        self.assertEqual(result["exit_code"], 53)
        self.assertEqual(result["stop_reason"], "UNEXPECTED_OPERATION_FAILURE")
        self.assertNotIn(detail, stderr)
        self.assertEqual(stderr, "")

    def test_debug_traces_unexpected_errors_on_stderr_with_secrets_redacted(self):
        home = self.root / "private home fixture"
        credential = "fixture-secret-value"
        detail = f"{home} {credential}"
        private_env = {
            "XHS_HOME": str(home),
            "XHS_LLM_API_KEY_ENV": "FIXTURE_CREDENTIAL",
            "FIXTURE_CREDENTIAL": credential,
        }
        for debug_args, debug_env in ((("--debug",), {}), ((), {"XHS_DEBUG": "1"})):
            with self.subTest(args=debug_args, env=debug_env):
                with patch.dict(os.environ, {**private_env, **debug_env}):
                    with patch("xhs_collector.cli.detect_browser", side_effect=RuntimeError(detail)):
                        result, stderr = self.invoke("--json", "doctor", *debug_args)
                self.assertEqual((result["exit_code"], result["code"], result["stop_reason"]),
                                 (53, "PROVIDER_ERROR", "UNEXPECTED_OPERATION_FAILURE"))
                self.assertIn("Traceback", stderr)
                self.assertIn("RuntimeError", stderr)
                for sensitive in (str(self.root), str(home), home.name, credential):
                    self.assertNotIn(sensitive, stderr)

    def test_init_reports_output_usability(self):
        for options, configured in (((), False), (("--output-dir", str(self.output)), True)):
            with self.subTest(output_configured=configured):
                result, _ = self.invoke("--json", "init", *options)
                self.assertEqual(result["exit_code"], 0)
                self.assertIs(result["metrics"]["output_configured"], configured)
                self.assertIs(result["metrics"]["usable"], configured)

    def test_init_auth_sync_report_through_cli(self):
        common = ("--profile", "fixture", "--output-dir", str(self.output))
        result, _ = self.invoke("--json", *common, "init")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["profile"], "fixture")
        self.assertTrue(result["metrics"]["config_created"])
        self.assertFalse(self.output.exists())
        result, stderr = self.invoke(*common, "auth", "login", "--json")
        self.assertIn("扫码", stderr)
        self.assertTrue(result["metrics"]["bound"])
        result, _ = self.invoke("sync", *common, "--json")
        self.assertEqual((result["code"], result["stages"]["sync"]), ("OK", "OK"))
        run_id = result["run_id"]
        paths = (*self.home.rglob("*"), *self.output.rglob("*"))
        before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in paths if path.is_file()}
        result, _ = self.invoke("--json", *common, "report", "--run-id", run_id)
        self.assertEqual(result["metrics"]["collection"], {"active": 1})
        self.assertEqual(result["metrics"]["run"]["state"], "published")
        after = {path: (path.stat().st_mtime_ns, path.read_bytes())
                 for path in (*self.home.rglob("*"), *self.output.rglob("*")) if path.is_file()}
        self.assertEqual(before, after)

    def test_max_pages_limits_incremental_sync_and_publishes(self):
        def limited_pages():
            for note_id in ("fixture-page-a", "fixture-page-b"):
                yield {"notes": [{"note_id": note_id}], "has_more": True}
            self.fail("sync requested a page beyond its limit")

        fetcher = FixtureFetcher()
        fetcher.pages = limited_pages
        common = ("--output-dir", str(self.output), "--json")
        result, _ = self.invoke("auth", "login", *common)
        self.assertEqual(result["exit_code"], 0)
        result, _ = self.invoke("sync", "--max-pages", "2", *common,
                                fetcher_factory=lambda *args, **kwargs: contextlib.nullcontext(fetcher))
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual([result["metrics"][key] for key in ("pages", "captured", "capture_end")],
                         [2, 2, "early_stop_max_pages"])
        markdown = (self.output / "ledger.md").read_text("utf-8")
        self.assertLess(markdown.index("/fixture-page-a"), markdown.index("/fixture-page-b"))
        self.assertTrue((self.output / "ledger.xlsx").is_file())
        result, _ = self.invoke("report", "--run-id", result["run_id"], *common)
        self.assertEqual(result["metrics"]["run"]["state"], "published")
        self.assertEqual(result["metrics"]["collection"], {"active": 2})

    def test_max_pages_rejects_nonpositive_and_full_mode_before_side_effects(self):
        for options in (("--max-pages", "0"), ("--max-pages", "-1"),
                        ("--mode", "full", "--max-pages", "2")):
            with self.subTest(options=options):
                result, _ = self.invoke("sync", *options, "--json")
                self.assertEqual((result["exit_code"], result["stop_reason"]), (50, "INVALID_MAX_PAGES"))
        with patch.dict(os.environ, {"XHS_SYNC_DEFAULT_MODE": "full"}):
            result, _ = self.invoke("sync", "--max-pages", "2", "--json")
        self.assertEqual((result["exit_code"], result["stop_reason"]), (50, "INVALID_MAX_PAGES"))
        self.assertFalse(self.home.exists())

    def test_report_does_not_migrate_version_one_database(self):
        path = self.home / "profiles" / "default" / "state.db"
        path.parent.mkdir(parents=True)
        connection = sqlite3.connect(path)
        try:
            with connection:
                for statement in db.MIGRATIONS[0]:
                    connection.execute(statement)
                connection.execute("PRAGMA user_version = 1")
        finally:
            connection.close()
        before = path.read_bytes()
        result, _ = self.invoke("report", "--json")
        self.assertTrue(result["metrics"]["initialized"])
        self.assertEqual(path.read_bytes(), before)
        result, _ = self.invoke("init", "--json")
        self.assertEqual(result["exit_code"], 0)
        with db.database(path, readonly=True) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(db.MIGRATIONS))

    def test_version_two_migration_preserves_existing_rows(self):
        path = self.home / "profiles" / "default" / "state.db"
        path.parent.mkdir(parents=True)
        stamp = "2025-01-01T00:00:00+00:00"
        identity = "default", "fixture-legacy"
        values = (*identity, "video", "历史标题", stamp, stamp, stamp, "active")
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            for migration in db.MIGRATIONS[:2]:
                for statement in migration:
                    conn.execute(statement)
            conn.execute("INSERT INTO collect_state VALUES (?, ?, ?, ?, ?, ?, ?, ?)", values)
            conn.execute("INSERT INTO content_state(profile, note_id, document_path) VALUES (?, ?, ?)",
                         (*identity, "videos/legacy.md"))
            conn.execute("INSERT INTO publish_state(profile, note_id, ledger_md) VALUES (?, ?, ?)",
                         (*identity, "fixture-hash"))
            conn.execute("PRAGMA user_version = 2")
        before = path.read_bytes()
        result, _ = self.invoke("report", "--json")
        self.assertEqual(result["metrics"]["collection"], {"active": 1})
        self.assertEqual(path.read_bytes(), before)
        result, _ = self.invoke("init", "--json")
        self.assertEqual(result["exit_code"], 0)
        with db.database(path, readonly=True) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(tuple(conn.execute("SELECT * FROM collect_state").fetchone()), (*values, "", "", 0))
            self.assertEqual(db.notes(conn, "default")[0]["document_path"], "videos/legacy.md")
            self.assertEqual(conn.execute("SELECT ledger_md FROM publish_state").fetchone()[0], "fixture-hash")

    def test_report_refuses_wal_without_creating_sidecars(self):
        self.invoke("init", "--json")
        parent = self.home / "profiles" / "default"
        connection = sqlite3.connect(parent / "state.db")
        try:
            self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        finally:
            connection.close()
        before = sorted(path.name for path in parent.iterdir())
        result, _ = self.invoke("report", "--json")
        self.assertEqual(result["stop_reason"], "STATE_UNSUPPORTED_JOURNAL_MODE")
        self.assertEqual(sorted(path.name for path in parent.iterdir()), before)
