import errno
import http.client
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xhs_collector.contract import Code, CollectorError
from xhs_collector.platform import browser, cdp, cloud_fs, favorites, lock, paths, secrets


class PlatformTest(unittest.TestCase):
    def test_platform_paths_with_mock_os(self):
        home = Path("synthetic-home")
        self.assertEqual(paths.private_home({"LOCALAPPDATA": "local-appdata"}, "win32", home),
                         Path("local-appdata/xhs-collector"))
        self.assertEqual(paths.private_home({}, "win32", home),
                         home / "AppData/Local/xhs-collector")
        self.assertEqual(paths.private_home({}, "darwin", home),
                         home / "Library/Application Support/xhs-collector")
        for system in ("win32", "darwin"):
            self.assertEqual(paths.private_home({"XHS_HOME": "private"}, system, home), Path("private"))

    @patch.object(Path, "home", side_effect=RuntimeError("Could not determine home directory."))
    def test_private_home_uses_xhs_home_without_resolving_home(self, resolve_home):
        for platform in ("win32", "darwin"):
            with self.subTest(platform=platform):
                self.assertEqual(paths.private_home({"XHS_HOME": "private"}, platform), Path("private"))
        resolve_home.assert_not_called()

    @patch.object(Path, "home", side_effect=RuntimeError("Could not determine home directory."))
    def test_private_home_uses_local_appdata_without_resolving_home(self, resolve_home):
        self.assertEqual(paths.private_home({"LOCALAPPDATA": "local-appdata"}, "win32"),
                         Path("local-appdata/xhs-collector"))
        resolve_home.assert_not_called()

    def test_platform_browser_discovery(self):
        config = {"channel": "auto", "executable": None}
        home = Path("synthetic-home")
        program = Path("software/Microsoft/Edge/Application/msedge.exe")
        registry = Path("registry/chrome.exe")
        self.assertEqual(browser.detect_browser(
            config, platform="win32", env={"ProgramFiles": "software"}, home=home,
            registry=lambda name: (), usable=lambda file: file == program,
        ), program)
        self.assertEqual(browser.detect_browser(
            config, platform="win32", env={}, home=home,
            registry=lambda name: (registry,) if name == "chrome.exe" else (),
            usable=lambda file: file == registry,
        ), registry)
        bundle = home / "Applications/Chromium.app/Contents/MacOS/Chromium"
        self.assertEqual(browser.detect_browser(
            config, platform="darwin", env={}, home=home, usable=lambda file: file == bundle,
        ), bundle)

    @patch.object(Path, "home", side_effect=RuntimeError("Could not determine home directory."))
    def test_windows_browser_discovery_does_not_resolve_home(self, resolve_home):
        config = {"channel": "edge", "executable": None}
        program = Path("software/Microsoft/Edge/Application/msedge.exe")
        self.assertEqual(browser.detect_browser(
            config, platform="win32", env={"ProgramFiles": "software"},
            registry=lambda name: (), usable=lambda file: file == program,
        ), program)
        resolve_home.assert_not_called()

    @patch.object(Path, "home", side_effect=RuntimeError("Could not determine home directory."))
    def test_explicit_macos_browser_does_not_resolve_home(self, resolve_home):
        program = Path("browser-executable").resolve()
        config = {"channel": "auto", "executable": str(program)}
        self.assertEqual(browser.detect_browser(
            config, platform="darwin", env={}, usable=lambda file: file == program,
        ), program)
        resolve_home.assert_not_called()

    @patch.object(Path, "home", side_effect=RuntimeError("Could not determine home directory."))
    def test_macos_browser_checks_system_applications_when_home_is_unavailable(self, resolve_home):
        config = {"channel": "chrome", "executable": None}
        program = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        self.assertEqual(browser.detect_browser(
            config, platform="darwin", env={}, usable=lambda file: file == program,
        ), program)
        resolve_home.assert_called_once_with()

    def test_windows_and_macos_lock_driver_and_busy_branch(self):
        for platform, driver, acquire, release, busy in (
            ("win32", SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=Mock()), (1, 1), (2, 1),
             OSError(errno.EACCES, "busy")),
            ("darwin", SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=Mock()), (6,), (8,),
             BlockingIOError(errno.EAGAIN, "busy")),
        ):
            mock = driver.locking if platform == "win32" else driver.flock
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as directory:
                file = Path(directory) / "locks" / "demo.lock"
                with lock.hold_lock(file, platform, driver):
                    self.assertEqual(mock.call_args.args[1:], acquire)
                self.assertEqual(mock.call_args.args[1:], release)
                mock.side_effect = busy
                with self.assertRaises(CollectorError) as error, lock.hold_lock(file, platform, driver):
                    self.fail("busy lock should never enter")
                self.assertEqual(error.exception.code, Code.LOCK_BUSY)

    def test_native_os_lock_rejects_second_holder_for_same_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            profile_a = paths.PrivatePaths(base, "first")
            profile_b = paths.PrivatePaths(base, "second")
            with lock.profile_lock(profile_a):
                with self.assertRaises(CollectorError) as error, lock.profile_lock(profile_a):
                    self.fail("same profile must remain locked")
                self.assertEqual(error.exception.code, Code.LOCK_BUSY)
                with lock.profile_lock(profile_b):
                    pass

    def test_platform_placeholder_flags_and_missing_wrapper(self):
        file = Path("ledger.md")
        for platform, attributes in (
            ("win32", {"st_file_attributes": 0x1000}),
            ("darwin", {"st_flags": cloud_fs.MACOS_DATALESS}),
        ):
            self.assertTrue(cloud_fs.is_placeholder(file, platform, lambda path: SimpleNamespace(**attributes)))
            self.assertFalse(cloud_fs.is_placeholder(file, platform, lambda path: SimpleNamespace()))
        self.assertTrue(cloud_fs.is_placeholder(
            file, "darwin", Mock(side_effect=FileNotFoundError),
            lambda path: path.name == ".ledger.md.icloud",
        ))

    def test_credentials_platform_dispatch_and_redaction(self):
        with patch.object(secrets, "keychain_secret", return_value="synthetic-a") as mac, \
                patch.object(secrets, "windows_secret", return_value="synthetic-b") as win:
            self.assertEqual(secrets.get_secret("DEMO", "label", env={"DEMO": "env"}, platform="win32"),
                             "env")
            mac.assert_not_called()
            win.assert_not_called()
            self.assertEqual(secrets.get_secret("DEMO", "label", env={}, platform="darwin"), "synthetic-a")
            self.assertEqual(secrets.get_secret("DEMO", "label", env={}, platform="win32"), "synthetic-b")
        source = "profile-user /tmp/demo/file xsec_" + "token=q https://example.invalid/item?value=q"
        clean = secrets.redact(source, {"USER": "profile-user"})
        for private in ("profile-user", "/tmp/demo/file", "value=q", "token=q"):
            self.assertNotIn(private, clean)

    def test_cdp_loopback_and_reattach_with_mock_transport(self):
        def transport(messages):
            socket = Mock()
            socket.receive.side_effect = messages
            return socket

        broken = transport([ConnectionResetError()])
        working = transport([{"id": 2, "result": {"value": True}},
                             {"method": "Page.ready", "params": {}}])
        endpoint = {"id": "A1", "type": "page", "url": "about:blank",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9050/devtools/page/A1"}
        reply = Mock(status=200)
        reply.read.return_value = json.dumps([endpoint]).encode("utf-8")
        with patch.object(http.client, "HTTPConnection") as connect:
            connect.return_value.getresponse.return_value = reply
            client = cdp.CDPClient(9050, transport=Mock(side_effect=[broken, working]))
            self.assertEqual(client.command("Runtime.evaluate", retry=True), {"value": True})
            self.assertEqual(client.generation, 2)
            client.last_ping -= 11
            self.assertEqual(client.event(time.monotonic() + 1)["method"], "Page.ready")
            working.send.assert_any_call(9, b"keepalive")
            self.assertTrue(all(call.args[:2] == ("127.0.0.1", 9050) for call in connect.call_args_list))
            client.close()
            for url in ("ws://example.invalid:9050/devtools/page/A1",
                        "ws://127.0.0.1:9051/devtools/page/A1",
                        "ws://127.0.0.1:9050/devtools/browser/A1"):
                with self.assertRaises(cdp.CDPError):
                    cdp._loopback_url(url, 9050)

    def test_browser_adapter_uses_only_first_party_collection_metadata(self):
        uid = "1234567890abcdef12345678"
        account_url = "https://www.xiaohongshu.com/api/sns/web/v1/user/selfinfo"
        collection_url = "https://edith.xiaohongshu.com/api/sns/web/v2/note/collect/page"

        def response(request_id, url):
            return {"method": "Network.responseReceived", "params": {
                "requestId": request_id, "response": {"url": url, "status": 200},
            }}

        def finished(request_id):
            return {"method": "Network.loadingFinished", "params": {"requestId": request_id}}

        endpoint = collection_url.replace("edith.xiaohongshu.com", "example.invalid")
        remote = Mock()
        remote.event.side_effect = [response("foreign", endpoint), finished("foreign"),
                                    response("auth", account_url), finished("auth"),
                                    response("favorites", collection_url), finished("favorites")]
        bodies = {"auth": {"data": {"user_id": uid, "guest": False}},
                  "favorites": {"data": {"note_list": [{"id": "fixture-a", "ignored": "dummy"}],
                                         "has_more": False, "ignored": "dummy"}}}

        def command(method, params=None):
            if method == "Network.getResponseBody":
                return {"body": json.dumps(bodies[params["requestId"]])}
            if method == "Runtime.evaluate":
                return {"result": {"value": True}}
            return {}

        remote.command.side_effect = command
        adapter = favorites.BrowserFetcher(remote)
        self.assertEqual(adapter.identify(), uid)
        self.assertEqual(list(adapter.pages()), [{"note_list": [{"id": "fixture-a"}], "has_more": False}])
        reads = [call.args[1]["requestId"] for call in remote.command.call_args_list
                 if call.args[0] == "Network.getResponseBody"]
        self.assertEqual(reads, ["auth", "favorites"])

    def test_cdp_discards_response_metadata_outside_capture(self):
        event = {"method": "Network.responseReceived", "params": {
            "requestId": "one", "type": "Preflight", "response": {
                "url": "https://example.invalid/path?dummy=value#other", "status": 200,
                "mimeType": "text/plain", "headers": {"X-Example": "ignored"},
            },
        }}
        result = cdp._event_metadata(event)
        self.assertEqual(result["params"], {"requestId": "one", "type": "Preflight", "response": {
            "url": "https://example.invalid/path", "status": 200, "mimeType": "text/plain",
        }})
        self.assertIsNone(cdp._event_metadata({"method": "Network.requestWillBeSentExtraInfo"}))
