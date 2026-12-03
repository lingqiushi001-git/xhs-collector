"""Read the first-party responses produced by the dedicated browser's UI."""

import base64
import json
import re
import sys
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from ..contract import Code, CollectorError
from .browser import launch_browser
from .cdp import CDPClient, CDPError
from .secrets import redact

_SITE = "https://www.xiaohongshu.com"
_ORIGINS = {_SITE, "https://www.rednote.com"}
_HOSTS = {"www.xiaohongshu.com", "edith.xiaohongshu.com", "www.rednote.com",
          "webapi.rednote.com", "edith.rednote.com"}
_COOKIE_DOMAINS = {"xiaohongshu.com", "rednote.com"} | _HOSTS
_ACCOUNT_ENDPOINT = re.compile(r"/api/sns/web/v[12]/user/(?:selfinfo|me)")
_COLLECTION_ENDPOINT = re.compile(r"/api/sns/web/v[12]/note/collect/page")
_UID = re.compile(r"[a-f0-9]{24}", re.I)
_LOGIN_PROBE_INTERVAL = 1.5
_NOTE_FIELDS = ("note_id", "id", "title", "display_title", "type", "note_type",
                "collected_at", "collected_time", "xsec_token")
_ALLOWED_ORIGIN_JS = f"{json.dumps(sorted(_ORIGINS))}.includes(location.origin)"
_DOM_UID = """(() => {
  if (!""" + _ALLOWED_ORIGIN_JS + """) return null;
  const user = window.__INITIAL_STATE__ && window.__INITIAL_STATE__.user;
  if (!user || user.loggedIn !== true || (user.userInfo && user.userInfo.guest === true)) return null;
  const isUid = value => typeof value === 'string' && /^[a-f0-9]{24}$/i.test(value);
  const seen = new Set();
  function findUid(state, depth) {
    if (!state || typeof state !== 'object' || seen.has(state)) return null;
    seen.add(state);
    if (isUid(state.userId)) return state.userId;
    if (depth === 0) return null;
    for (const child of Object.values(state)) {
      const uid = findUid(child, depth - 1);
      if (uid) return uid;
    }
    return null;
  }
  const uid = findUid(user, 4);
  if (uid) return uid;
  const stored = localStorage.getItem('userId');
  return isUid(stored) ? stored : null;
})()"""
_OPEN_COLLECTION = """(() => {
  if (!""" + _ALLOWED_ORIGIN_JS + """ ||
      !location.pathname.startsWith('/user/profile/')) return false;
  const choices = [
    ...document.querySelectorAll('[role=tablist] [role=tab], .reds-tab-item'),
    ...document.querySelectorAll('.user-tabs *, .reds-tabs *, .user-page .tabs > *')
  ];
  for (const item of choices) {
    if (!item.getClientRects().length || !(item.textContent || '').trim().includes('收藏')) continue;
    (item.closest('[role=tab], button, .reds-tab-item') || item).click();
    return true;
  }
  return false;
})()"""
_SCROLL = """(() => {
  if (!""" + _ALLOWED_ORIGIN_JS + """ ||
      !location.pathname.startsWith('/user/profile/')) return;
  let container = null;
  let maxDistance = 0;
  for (const node of document.querySelectorAll('div,main,section,ul')) {
    const distance = node.scrollHeight - node.clientHeight;
    if (distance > maxDistance && /^(auto|scroll)$/.test(getComputedStyle(node).overflowY)) {
      container = node;
      maxDistance = distance;
    }
  }
  if (container) container.scrollTop = container.scrollHeight;
  window.scrollTo(0, document.body.scrollHeight);
  (container || document).dispatchEvent(new Event('scroll', {bubbles: true}));
})()"""


def _response_type(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in _HOSTS:
        return None
    if _ACCOUNT_ENDPOINT.fullmatch(parts.path):
        return "account"
    if _COLLECTION_ENDPOINT.fullmatch(parts.path):
        return "favorites"
    return None


def _note_fields(source):
    if not isinstance(source, dict):
        return None
    fields = {key: source[key] for key in _NOTE_FIELDS if key in source}
    user = source.get("user")
    if isinstance(user, dict) and "nickname" in user:
        fields["user"] = {"nickname": user["nickname"]}
    return fields


def _metadata(item):
    note = _note_fields(item)
    if note is None:
        return None
    if "note_card" in item:
        note["note_card"] = _note_fields(item["note_card"])
    return note


def _collection(data):
    page = {key: data[key] for key in ("has_more", "cursor") if key in data}
    for key in ("notes", "note_list"):
        if key in data:
            page[key] = [_metadata(item) for item in data[key]] if isinstance(data[key], list) else None
    return page


class BrowserFetcher:
    def __init__(self, client):
        self.client = client
        self.origin = _SITE
        self.uid = None
        self.requests = {}
        self.client.command("Network.enable", {"maxTotalBufferSize": 8_388_608})
        self.client.command("Page.enable")
        self.client.command("Network.setCacheDisabled", {"cacheDisabled": True})

    def _navigate(self, url):
        result = self.client.command("Page.navigate", {"url": url})
        if "errorText" in result:
            raise CDPError("navigation failed")

    def _evaluate(self, expression):
        result = self.client.command("Runtime.evaluate", {
            "expression": expression, "returnByValue": True,
        })
        return result.get("result", {}).get("value")

    def _sync_origin(self):
        try:
            origin = self._evaluate("location.origin")
        except CDPError:
            return
        if isinstance(origin, str) and origin in _ORIGINS:
            self.origin = origin

    def _response(self, deadline):
        while time.monotonic() < deadline:
            event = self.client.event(deadline)
            if event is None:
                break
            method, params = event.get("method"), event.get("params", {})
            request_id = params.get("requestId")
            if method == "Network.responseReceived":
                response = params["response"]
                mime_type = response.get("mimeType", "")
                if params.get("type") == "Preflight" or (mime_type and "json" not in mime_type.lower()):
                    continue
                kind = _response_type(response["url"])
                if kind:
                    self.requests[request_id] = kind, response["status"]
            elif method == "Network.loadingFailed":
                self.requests.pop(request_id, None)
            elif method == "Network.loadingFinished" and request_id in self.requests:
                kind, status = self.requests.pop(request_id)
                if status == 429:
                    raise CollectorError(Code.QUOTA_OR_RATELIMIT, "SITE_RATE_LIMITED")
                if not 200 <= status < 300:
                    # A private account can become readable after the user signs in.
                    if kind == "account" and status in (401, 403):
                        continue
                    raise CollectorError(Code.PROVIDER_ERROR, "SITE_RESPONSE_FAILED")
                try:
                    payload = self.client.command("Network.getResponseBody", {"requestId": request_id})
                except CDPError:
                    continue
                body = payload["body"]
                if not body:
                    continue
                if payload.get("base64Encoded"):
                    body = base64.b64decode(body, validate=True)
                document = json.loads(body)
                if not isinstance(document, dict):
                    raise CDPError("unexpected response shape")
                data = document.get("data")
                if document.get("success") is False or document.get("code", 0) != 0:
                    if kind == "account":
                        continue
                    raise CollectorError(Code.PROVIDER_ERROR, "COLLECTION_RESPONSE_REJECTED")
                if isinstance(data, dict):
                    return kind, data
        return None

    @staticmethod
    def _uid(data):
        guest = data.get("guest")
        uid = data.get("user_id")
        if (guest is not True and (guest is False or bool(data.get("nickname")))
                and isinstance(uid, str) and _UID.fullmatch(uid)):
            return uid.lower()
        return None

    def _logged_in_uid(self):
        cookies = self.client.command("Network.getAllCookies").get("cookies", [])
        for cookie in cookies:
            domain = cookie.get("domain", "").lstrip(".")
            value = cookie.get("value")
            if (cookie.get("name") == "web_session" and domain in _COOKIE_DOMAINS
                    and isinstance(value, str) and len(value.strip()) > 8):
                uid = self._evaluate(_DOM_UID)
                if isinstance(uid, str) and _UID.fullmatch(uid):
                    self._sync_origin()
                    return uid.lower()
                return None
        return None

    def identify(self, timeout=20):
        self._navigate(_SITE)
        deadline = time.monotonic() + timeout
        next_probe = time.monotonic() + _LOGIN_PROBE_INTERVAL
        while time.monotonic() < deadline:
            response = self._response(min(deadline, next_probe))
            uid = self._uid(response[1]) if response and response[0] == "account" else None
            if uid:
                time.sleep(0.8)
                self._sync_origin()
                self.uid = uid
                return uid
            if next_probe <= time.monotonic() < deadline:
                uid = self._logged_in_uid()
                if uid:
                    self.uid = uid
                    return uid
                next_probe = time.monotonic() + _LOGIN_PROBE_INTERVAL
        raise CollectorError(Code.AUTH_REQUIRED, "LOGIN_REQUIRED")

    def pages(self):
        if self.uid is None:
            raise CollectorError(Code.AUTH_REQUIRED, "LOGIN_REQUIRED")
        self._navigate(f"{self.origin}/user/profile/{self.uid}")
        clicked = False
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if not clicked:
                clicked = bool(self._evaluate(_OPEN_COLLECTION))
            response = self._response(min(deadline, time.monotonic() + 1))
            if response is None:
                # A loading indicator can settle after the first wheel action.
                if clicked:
                    self._evaluate(_SCROLL)
                continue
            kind, data = response
            if kind == "account":
                if self._uid(data) != self.uid:
                    raise CollectorError(Code.SAFETY_GUARD_TRIPPED, "ACCOUNT_MISMATCH")
                continue
            if not clicked:
                continue
            yield _collection(data)
            if data.get("has_more") is False:
                return
            self._evaluate(_SCROLL)
            deadline = time.monotonic() + 20
        raise CollectorError(Code.SAFETY_GUARD_TRIPPED, "CAPTURE_NOT_COMPLETE")


@contextmanager
def browser_session(config, directory, *, visible=False):
    try:
        with launch_browser(config, directory, visible=visible) as port, CDPClient(port) as client:
            try:
                yield BrowserFetcher(client)
            finally:
                try:
                    client.command("Browser.close")
                except CDPError:
                    pass
    except (CDPError, ValueError, KeyError, TypeError) as error:
        # Only emit fixed diagnostics. CDP replies and exception arguments can carry credentials.
        detail = str(error)
        if detail not in {
            "CDP page listing failed", "dedicated browser page unavailable", "CDP connection failed",
            "navigation failed", "CDP command failed", "CDP event stream interrupted",
        }:
            detail = "browser session or response could not be processed"
        print(redact(f"CDP_COLLECTION_FAILED ({type(error).__name__}): {detail}"), file=sys.stderr)
        raise CollectorError(Code.PROVIDER_ERROR, "CDP_COLLECTION_FAILED") from None


# The same session is also the collection fetcher.
browser_fetcher = browser_session
