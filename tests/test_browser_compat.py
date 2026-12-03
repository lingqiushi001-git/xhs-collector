import contextlib
import io
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from xhs_collector.contract import Code, CollectorError
from xhs_collector.platform import browser, cdp, favorites


class Clock:
    def __init__(self):
        self.now = 0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.sleeps.append(duration)
        self.now += duration

    def event(self, deadline):
        self.now = deadline
        return None


class CDPCompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.port = 9222
        self.clock = Clock()
        self.transport = Mock()
        self.client = cdp.CDPClient(self.port, timeout=0.4, transport=self.transport)
        clock = patch.object(cdp, "time", self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def target(self, page_id, url):
        return {"type": "page", "id": page_id, "url": url,
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/page/{page_id}"}

    def listings(self, *listings):
        connections = []
        for entries in listings:
            response = SimpleNamespace(status=200, read=Mock(return_value=json.dumps(entries)))
            connections.append(Mock(**{"getresponse.return_value": response}))
        server = patch.object(cdp.http.client, "HTTPConnection", side_effect=connections)
        server.start()
        self.addCleanup(server.stop)
        return connections

    def test_poll_until_first_page_target_can_be_used_as_fallback(self):
        first = self.target("First", "about:version")
        second = self.target("Second", "about:settings")
        service_worker = {"type": "service_worker"}
        connections = self.listings([], [service_worker], [service_worker, first, second])
        self.client.connect()
        self.assertEqual(self.clock.sleeps, [0.15, 0.15])
        self.assertEqual(self.client.page_id, "First")
        self.transport.assert_called_once_with(first["webSocketDebuggerUrl"], self.port, 0.4)
        for connection in connections:
            connection.request.assert_called_once_with("GET", "/json/list")
            connection.close.assert_called_once_with()

    def test_prefer_previous_page_then_blank(self):
        blank = self.target("Blank", "about:blank")
        previous = self.target("Previous", "about:version")
        first = self.target("First", "about:settings")
        self.listings([first, blank, previous], [first, blank])
        self.client.page_id = "Previous"
        self.client.connect()
        self.assertEqual(self.client.page_id, "Previous")
        self.client.connect()
        self.assertEqual(self.client.page_id, "Blank")

    def test_empty_listing_stops_at_deadline(self):
        self.listings([], [], [])
        with self.assertRaisesRegex(cdp.CDPError, "dedicated browser page unavailable"):
            self.client.connect()
        self.assertAlmostEqual(self.clock.now, self.client.timeout)
        self.transport.assert_not_called()


class BrowserFetcherCompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.client = Mock()
        self.client.event.side_effect = self.clock.event
        self.fetcher = favorites.BrowserFetcher(self.client)
        self.client.reset_mock()
        clock = patch.object(favorites, "time", self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def test_selfinfo_still_identifies_account_before_cookie_poll(self):
        uid = "A1" * 12
        request = "fixture-request"
        self.client.event.side_effect = [
            {"method": "Network.responseReceived", "params": {"requestId": request, "response": {
                "url": favorites._SITE + "/api/sns/web/v2/user/selfinfo", "status": 200,
            }}},
            {"method": "Network.loadingFinished", "params": {"requestId": request}},
        ]
        self.client.command.side_effect = [
            {}, {"body": json.dumps({"data": {"user_id": uid, "nickname": "fixture"}})},
            {"result": {"value": "https://example.invalid"}},
        ]
        self.assertEqual(self.fetcher.identify(), uid.lower())
        self.assertEqual(self.fetcher.origin, favorites._SITE)
        self.assertEqual(self.clock.sleeps, [0.8])
        self.assertEqual(self.client.command.call_args_list, [
            call("Page.navigate", {"url": favorites._SITE}),
            call("Network.getResponseBody", {"requestId": request}),
            call("Runtime.evaluate", {"expression": "location.origin", "returnByValue": True}),
        ])

    def test_cookie_then_dom_identify_after_scan_without_new_selfinfo(self):
        uid = "AB" * 12
        origin = "https://www.rednote.com"
        cookie = {"domain": ".rednote.com", "name": "web_session", "value": "session" * 2}
        self.client.command.side_effect = [
            {}, {"cookies": []}, {"cookies": [cookie]}, {"result": {"value": uid}},
            {"result": {"value": origin}},
        ]
        self.assertEqual(self.fetcher.identify(timeout=5), uid.lower())
        self.assertEqual(self.fetcher.uid, uid.lower())
        self.assertEqual(self.fetcher.origin, origin)
        self.assertEqual(self.clock.now, 3.0)
        self.assertEqual(self.client.command.call_args_list, [
            call("Page.navigate", {"url": favorites._SITE}), call("Network.getAllCookies"),
            call("Network.getAllCookies"),
            call("Runtime.evaluate", {"expression": favorites._DOM_UID, "returnByValue": True}),
            call("Runtime.evaluate", {"expression": "location.origin", "returnByValue": True}),
        ])

    def test_guest_with_session_cookie_still_requires_login(self):
        cookie = {"domain": ".rednote.com", "name": "web_session", "value": "session" * 2}
        self.client.command.side_effect = [{}, {"cookies": [cookie]}, {"result": {"value": None}}]
        with self.assertRaises(CollectorError) as error:
            self.fetcher.identify(timeout=2)
        self.assertEqual((error.exception.code, error.exception.reason), (Code.AUTH_REQUIRED, "LOGIN_REQUIRED"))
        self.assertIsNone(self.fetcher.uid)
        self.client.command.assert_called_with(
            "Runtime.evaluate", {"expression": favorites._DOM_UID, "returnByValue": True},
        )

    def test_account_response_requires_non_guest_evidence(self):
        uid = "AB" * 12
        for data, expected in (
            ({"guest": True, "nickname": "fixture"}, None),
            ({}, None),
            ({"guest": 0, "nickname": ""}, None),
            ({"guest": False}, uid.lower()),
            ({"nickname": "fixture"}, uid.lower()),
        ):
            with self.subTest(data=data):
                self.assertEqual(self.fetcher._uid({"user_id": uid, **data}), expected)

    def test_rednote_login_and_pagination_skip_unusable_responses(self):
        uid = "AB" * 12
        origin = "https://www.rednote.com"
        api = "https://webapi.rednote.com/api/sns/web/v2"
        account_url = api + "/user/me"
        collection_url = api + "/note/collect/page"

        def response_events(request, url, *, resource_type="Fetch", mime="application/json"):
            return [
                cdp._event_metadata({"method": "Network.responseReceived", "params": {
                    "requestId": request, "type": resource_type,
                    "response": {"url": url, "status": 200, "mimeType": mime},
                }}),
                {"method": "Network.loadingFinished", "params": {"requestId": request}},
            ]

        self.client.event.side_effect = [
            *response_events("preflight", account_url, resource_type="Preflight"),
            *response_events("html", account_url, mime="text/html"),
            *response_events("missing", account_url),
            *response_events("empty", account_url),
            *response_events("account", account_url, mime="Application/JSON"),
            *response_events("analytics", "https://t2.rnote.com/api/v2/collect"),
            *response_events("foreign", collection_url.replace("webapi.rednote.com", "t2.rnote.com")),
            *response_events("first", collection_url),
            *response_events("last", collection_url),
        ]
        first = {"notes": [{"id": "fixture-first"}], "has_more": True, "cursor": "fixture-next"}
        last = {"notes": [{"id": "fixture-last"}], "has_more": False}
        bodies = {"account": {"user_id": uid, "guest": False}, "first": first, "last": last}
        evaluations = {"location.origin": origin, favorites._OPEN_COLLECTION: True, favorites._SCROLL: None}

        def command(method, params=None):
            if method == "Network.getResponseBody":
                request = params["requestId"]
                if request == "missing":
                    raise cdp.CDPError("body unavailable")
                if request == "empty":
                    return {"body": ""}
                return {"body": json.dumps({"data": bodies[request]})}
            if method == "Runtime.evaluate":
                return {"result": {"value": evaluations[params["expression"]]}}
            self.assertEqual(method, "Page.navigate")
            return {}

        self.client.command.side_effect = command
        self.assertEqual(self.fetcher.identify(), uid.lower())
        self.assertEqual(self.fetcher.origin, origin)
        self.assertEqual(list(self.fetcher.pages()), [first, last])
        calls = self.client.command.call_args_list
        self.assertEqual([args[1]["url"] for args, _ in calls if args[0] == "Page.navigate"],
                         [favorites._SITE, f"{origin}/user/profile/{uid.lower()}"])
        self.assertEqual([args[1]["requestId"] for args, _ in calls if args[0] == "Network.getResponseBody"],
                         ["missing", "empty", "account", "first", "last"])
        self.client.command.assert_any_call(
            "Runtime.evaluate", {"expression": favorites._SCROLL, "returnByValue": True},
        )

    def test_login_fallback_ignores_short_or_unrelated_cookies_and_invalid_uid(self):
        cookies = [{"domain": ".xiaohongshu.com", "name": "web_session", "value": "short"},
                   {"domain": "example.invalid", "name": "web_session", "value": "session" * 2}]
        valid_cookie = {**cookies[0], "value": "session" * 2}
        self.client.command.side_effect = [{}, {"cookies": cookies}, {"cookies": [valid_cookie]},
                                           {"result": {"value": "invalid"}}]
        with self.assertRaises(CollectorError) as error:
            self.fetcher.identify(timeout=4)
        self.assertEqual((error.exception.code, error.exception.reason), (Code.AUTH_REQUIRED, "LOGIN_REQUIRED"))
        methods = [args[0] for args, _ in self.client.command.call_args_list]
        self.assertEqual(methods, ["Page.navigate", "Network.getAllCookies", "Network.getAllCookies",
                                   "Runtime.evaluate"])

    def test_metadata_keeps_author_and_token_from_both_levels(self):
        token = "tok" + "3" * 12
        card = {"id": "fixture-01", "user": {"nickname": "内层", "user_id": "fixture-owner"},
                "xsec_token": token}
        raw = {"user": {"nickname": "外层", "user_id": "fixture-owner"}, "xsec_token": token, "note_card": card}
        extracted = favorites._metadata(raw)
        for source, nickname in ((extracted, "外层"), (extracted["note_card"], "内层")):
            self.assertEqual(source["user"], {"nickname": nickname})
            self.assertEqual(source["xsec_token"], token)

    def test_browser_failure_only_logs_safe_diagnostic_to_stderr(self):
        token = "tok" + "4" * 12
        detail = "exception data " + token + "\nfixture-private-data"
        with patch.object(favorites, "launch_browser", return_value=contextlib.nullcontext(9222)), \
                patch.object(favorites, "CDPClient", side_effect=cdp.CDPError(detail)), \
                contextlib.redirect_stderr(io.StringIO()) as stderr, \
                contextlib.redirect_stdout(io.StringIO()) as stdout, self.assertRaises(CollectorError) as error:
            with favorites.browser_fetcher({}, Path("fixture-browser")):
                self.fail("expected browser startup to fail")
        self.assertEqual((error.exception.code, error.exception.reason), (Code.PROVIDER_ERROR, "CDP_COLLECTION_FAILED"))
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue().splitlines(), [
            "CDP_COLLECTION_FAILED (CDPError): browser session or response could not be processed",
        ])


class BrowserScriptTest(unittest.TestCase):
    def run_script(self, source):
        jsc = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
        engine = shutil.which("node") or (str(jsc) if jsc.is_file() else None)
        if not engine:
            self.skipTest("JavaScript runtime unavailable")
        result = subprocess.run([engine, "-e", source], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_open_collection_clicks_visible_reds_tab_with_count(self):
        self.run_script("""
          const location = {origin: 'https://www.rednote.com', pathname: '/user/profile/fixture'};
          let clicks = 0;
          const hidden = {textContent: '收藏', getClientRects: () => []};
          const visible = {
            textContent: ' 收藏 1331 ', getClientRects: () => [1],
            closest: () => null, click: () => { clicks++; }
          };
          const document = {querySelectorAll: selector => selector.includes('.reds-tab-item')
            ? [hidden, visible] : []};
          const opened = """ + favorites._OPEN_COLLECTION + """;
          if (!opened || clicks !== 1) throw new Error('counted collection tab was not clicked');
        """)

    def test_dom_uid_checks_bounded_state_and_falls_back_to_storage(self):
        self.run_script("""
          const location = {origin: 'https://www.xiaohongshu.com'};
          const supplied = 'AB'.repeat(12);
          const stored = 'cd'.repeat(12);
          const window = {__INITIAL_STATE__: {user: {loggedIn: true, userInfo: {userId: supplied}}}};
          const localStorage = {getItem: key => key === 'userId' ? stored : null};
          const read = () => """ + favorites._DOM_UID + """;
          if (read() !== supplied) throw new Error('initial state UID was not found');
          let deep = {userId: supplied};
          for (let i = 0; i < 8; i++) deep = {next: deep};
          location.origin = 'https://www.rednote.com';
          window.__INITIAL_STATE__ = {other: {userId: supplied}, user: {loggedIn: true, deep}};
          if (read() !== stored) throw new Error('storage UID fallback did not run');
          location.origin = 'https://example.invalid';
          if (read() !== null) throw new Error('an unrelated origin was accepted');
        """)

    def test_dom_uid_never_reads_guest_uid_or_storage(self):
        self.run_script("""
          const location = {origin: 'https://www.rednote.com'};
          const window = {__INITIAL_STATE__: {user: {
            loggedIn: false,
            userInfo: {guest: false, get userId() { throw new Error('read a guest UID'); }}
          }}};
          const localStorage = {getItem: () => { throw new Error('read a guest storage UID'); }};
          const read = () => """ + favorites._DOM_UID + """;
          if (read() !== null) throw new Error('logged-out user was accepted');
          window.__INITIAL_STATE__.user.loggedIn = true;
          window.__INITIAL_STATE__.user.userInfo.guest = true;
          if (read() !== null) throw new Error('guest user was accepted');
        """)

    def test_scroll_uses_largest_scrollable_container_and_notifies_page(self):
        self.run_script("""
          const location = {origin: 'https://www.rednote.com', pathname: '/user/profile/fixture'};
          let pageScrolled = false;
          let bubbled = false;
          class Event { constructor(type, options) { this.type = type; this.bubbles = options.bubbles; } }
          const small = {scrollHeight: 1100, clientHeight: 1000, overflowY: 'auto'};
          const large = {scrollHeight: 1000, clientHeight: 100, overflowY: 'scroll',
            dispatchEvent: event => { bubbled = event.type === 'scroll' && event.bubbles; }};
          const hidden = {scrollHeight: 2000, clientHeight: 100, overflowY: 'hidden'};
          const document = {body: {scrollHeight: 4000}, querySelectorAll: () => [small, hidden, large]};
          const getComputedStyle = node => node;
          const window = {scrollTo: (x, y) => { pageScrolled = x === 0 && y === 4000; }};
        """ + favorites._SCROLL + """;
          if (small.scrollTop || hidden.scrollTop || large.scrollTop !== 1000 || !pageScrolled || !bubbled) {
            throw new Error('collection scrolling did not reach the expected targets');
          }
        """)


class BrowserShutdownTest(unittest.TestCase):
    def setUp(self):
        self.process = Mock(**{"poll.return_value": None})
        self.directory = Mock()
        marker = Mock(**{"read_text.return_value": "9222\n/devtools/browser/fixture\n"})
        self.directory.__truediv__ = Mock(return_value=marker)
        for context in (patch.object(browser, "detect_browser", return_value=Path("fixture-browser")),
                        patch.object(browser.subprocess, "Popen", return_value=self.process)):
            context.start()
            self.addCleanup(context.stop)

    def test_browser_exits_during_grace_period_without_signals(self):
        with browser.launch_browser({"headless": True}, self.directory) as port:
            self.assertEqual(port, 9222)
        self.process.wait.assert_called_once_with(timeout=3)
        self.process.terminate.assert_not_called()
        self.process.kill.assert_not_called()

    def test_browser_is_terminated_then_killed_if_waits_time_out(self):
        self.process.wait.side_effect = [subprocess.TimeoutExpired("fixture", timeout) for timeout in (3, 5)] + [0]
        with browser.launch_browser({"headless": True}, self.directory):
            pass
        self.assertEqual(self.process.method_calls, [
            call.poll(), call.poll(), call.wait(timeout=3), call.terminate(), call.wait(timeout=5),
            call.kill(), call.wait(),
        ])
