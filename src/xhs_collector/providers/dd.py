"""Drive the authenticated first-party chat page using the existing browser session."""

import time
from urllib.parse import urlencode

from ..core.quality_gate import SITE, note_url, without_private_value
from ..platform.cdp import CDPError
from ..platform.favorites import _ORIGINS
from ..platform.secrets import redact
from .base import ExtractResult

_VISIBLE = """const visible = el => !!el && !!el.getClientRects().length &&
    getComputedStyle(el).visibility !== 'hidden' && !el.disabled;
  const input = [...document.querySelectorAll('textarea')].find(visible);
  const messages = [...document.querySelectorAll('.ai-message')].filter(visible);
  const users = [...document.querySelectorAll('.user-message, [data-role="user"]')].filter(visible);
  const button = [...(input?.closest('form') || input?.parentElement?.parentElement ||
    document).querySelectorAll('button,[role=button]')].filter(visible).find(el =>
    el.type === 'submit' || /发送|send/i.test([el.textContent, el.title,
      el.getAttribute('aria-label'), el.className].join(' ')));
"""
_STATUS = """const reply = messages[messages.length - 1];
  const node = reply?.closest('.finished,[data-status="finished"],[data-state="finished"]') ||
    reply?.querySelector('.finished,[data-status="finished"],[data-state="finished"]');
  const bubble = reply?.querySelector('.markdown-body, .message-content, [data-message-content]') || reply;
  const alert = [...document.querySelectorAll('[role=alert],.toast,.message-toast')].filter(visible)
    .map(el => el.innerText).join(' ');
  return { input: !!input, value: input?.value, replies: messages.length, users: users.length,
    finished: !!node, text: bubble?.innerText || '', limited: /操作频繁|请求频繁|次数已达上限|今日次数已用完|稍后再试/.test(alert) };"""
_RESET = """const reset = [...document.querySelectorAll('button,a,[role=button]')].filter(visible)
  .find(el => /^(?:新对话|开启新对话)$/.test((el.innerText || el.title ||
    el.getAttribute('aria-label') || '').trim()));
  if (!reset) return false;
  reset.click();
  return true;"""
_FOCUS = """if (!input) return false;
  input.focus();
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(input, '');
  return true;"""
_NOTIFY = """if (!input) return false;
  input.dispatchEvent(new Event('input', {bubbles:true}));
  input.dispatchEvent(new Event('change', {bubbles:true}));
  return !!input.value;"""
_CLICK = "if (!button) return false; button.click(); return true;"
_COORDINATES = """if (!button) return null;
  const box = button.getBoundingClientRect();
  return {x: box.x + box.width / 2, y: box.y + box.height / 2};"""


class DianDianProvider:
    def __init__(self, config, client, origin=SITE, *, sleep_fn=time.sleep, max_poll=40):
        self.config = config
        self.client = client
        self.origin = origin if origin in _ORIGINS else SITE
        self.sleep = sleep_fn
        self.max_poll = max_poll

    def _evaluate(self, script):
        allowed = ",".join(f'"{origin}"' for origin in sorted(_ORIGINS))
        expression = (
            "(() => { if (![" + allowed + "].includes(location.origin) || "
            "!/^\\/ai_chat(?:\\/|$)/.test(location.pathname)) return null; "
            + _VISIBLE + script + " })()"
        )
        result = self.client.command("Runtime.evaluate", {
            "expression": expression, "returnByValue": True,
        })
        if result.get("exceptionDetails"):
            raise CDPError("chat evaluation failed")
        return result.get("result", {}).get("value")

    def _status(self):
        return self._evaluate(_STATUS) or {}

    def _welcome(self):
        result = self.client.command("Page.navigate", {"url": f"{self.origin}/ai_chat"})
        if result.get("errorText"):
            return "no_welcome"
        reset = False
        observed = False
        for _ in range(12):
            state = self._status()
            observed |= bool(state)
            if state.get("limited"):
                return "rate_limited"
            if state.get("users") or state.get("replies"):
                if not reset and self._evaluate(_RESET):
                    reset = True
                    self.sleep(1.2)
                    continue
            elif state.get("input"):
                self.sleep(1.2)
                ready = self._status()
                if ready.get("input") and not ready.get("users") and not ready.get("replies"):
                    return None
            self.sleep(0.3)
        return "no_input" if observed and not state.get("input") else "no_welcome"

    @staticmethod
    def _sent(state, baseline):
        return state.get("limited") or (
            state.get("users", 0) > baseline.get("users", 0)
            or state.get("replies", 0) > baseline.get("replies", 0)
            or (state.get("input") and state.get("value") == "")
        )

    def _wait_sent(self, baseline):
        for _ in range(6):
            state = self._status()
            if self._sent(state, baseline):
                return True
            self.sleep(0.25)
        return False

    def _click_coordinates(self):
        point = self._evaluate(_COORDINATES)
        if point is None:
            return False
        for kind in ("mousePressed", "mouseReleased"):
            self.client.command("Input.dispatchMouseEvent", {
                **point, "type": kind, "button": "left", "clickCount": 1,
            })
        return True

    def _enter(self):
        for kind in ("rawKeyDown", "keyUp"):
            self.client.command("Input.dispatchKeyEvent", {
                "type": kind, "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13,
            })
        return True

    def _extract(self, prompt, note_id, token=""):
        submitting = False
        try:
            reason = self._welcome()
            if reason == "rate_limited":
                return ExtractResult("channel_rate_limited", reason="DD_RATE_LIMITED", sent=False)
            if reason:
                return ExtractResult("page_transient", reason=reason)
            if not self._evaluate(_FOCUS):
                return ExtractResult("page_transient", reason="no_input")
            self.client.command("Input.insertText", {"text": prompt})
            if not self._evaluate(_NOTIFY):
                return ExtractResult("page_transient", reason="no_input")
            baseline = self._status()
            for submit in (lambda: self._evaluate(_CLICK), self._click_coordinates, self._enter):
                if self._sent(self._status(), baseline):
                    break
                submitting = True
                if submit() and self._wait_sent(baseline):
                    break
                submitting = False
            else:
                return ExtractResult("page_transient", reason="submit_failed")

            submitting = True
            previous = None
            for _ in range(self.max_poll):
                state = self._status()
                if state.get("limited"):
                    return ExtractResult("channel_rate_limited", reason="DD_RATE_LIMITED")
                unavailable = self._unavailable(note_id)
                if unavailable:
                    return ExtractResult("confirmed_unavailable", reason="NOTE_UNAVAILABLE",
                                         evidence=unavailable, permanent=unavailable == "deleted")
                current = state.get("text", "").strip()
                if state.get("finished") and current == previous:
                    if not current:
                        return ExtractResult("needs_review", reason="DD_EMPTY", empty_like=True)
                    return ExtractResult("ok", redact(without_private_value(current, token)))
                previous = current if state.get("finished") else None
                self.sleep(2)
            return ExtractResult("needs_review", reason="DD_RESPONSE_TIMEOUT", empty_like=True)
        except CDPError:
            if submitting:
                return ExtractResult("needs_review", reason="DD_SEND_UNCERTAIN", empty_like=True)
            return ExtractResult("page_transient", reason="cdp_interrupted")

    def _unavailable(self, note_id):
        # A structured card must explicitly identify this note. Model prose cannot confirm removal.
        state = self._evaluate(
            f"""const card = [...document.querySelectorAll('[data-note-status][data-note-id]')]
                .find(el => visible(el) && el.dataset.noteId === '{note_id}');
                return card?.dataset.noteStatus;"""
        )
        return state if state in ("deleted", "removed", "not_found") else None

    def extract_video(self, note):
        if self.config["capabilities"]["video_transcript"] != "dd":
            return ExtractResult("page_transient", reason="VIDEO_TRANSCRIPT_DISABLED")
        url = note_url(note["note_id"])
        token = note["xsec_token"] or ""
        if token:
            url += "?" + urlencode({"xsec_token": token})
        return self._extract(
            f"请完整输出这条小红书视频的逐字稿，不改写、不省略。"
            f"逐字稿后另起一行写「核心总结」并给出要点：{url}", note["note_id"], token,
        )

    def extract_image(self, note):
        if self.config["capabilities"]["image_extract"] != "dd":
            return ExtractResult("page_transient", reason="IMAGE_EXTRACT_DISABLED")
        return self._extract(
            "请把这条小红书笔记的正文原文完整提取出来，不要改写、不要总结，"
            f"原文有多少输出多少：{note_url(note['note_id'])}",
            note["note_id"],
        )
