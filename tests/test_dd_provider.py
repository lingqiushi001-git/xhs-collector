import unittest
from copy import deepcopy

from xhs_collector.config import DEFAULTS
from xhs_collector.core.quality_gate import note_url
from xhs_collector.platform.cdp import CDPError
from xhs_collector.providers.dd import DianDianProvider


class Chat:
    def __init__(self, *, history=True, broken=False, coordinate=False, evidence="", reply="模拟响应"):
        self.history = history
        self.broken = broken
        self.coordinate = coordinate
        self.evidence = evidence
        self.reply = reply
        self.prompt = None
        self.sent = False
        self.commands = []

    def command(self, method, params):
        self.commands.append((method, params))
        if method == "Page.navigate":
            return {}
        if method == "Input.insertText":
            if self.broken:
                raise CDPError("simulated connection interruption")
            self.prompt = params["text"]
            return {}
        if method == "Input.dispatchMouseEvent":
            self.sent = params["type"] == "mouseReleased"
            return {}
        expression = params["expression"]
        if "return card?.dataset.noteStatus" in expression:
            value = self.evidence
        elif "const reply = messages" in expression:
            value = {"input": True, "users": int(self.sent or self.history), "replies": int(self.sent or self.history),
                     "value": "" if self.sent else self.prompt, "finished": self.sent,
                     "text": self.reply if self.sent else ""}
        elif "reset.click()" in expression:
            self.history = False
            value = True
        elif "button.click()" in expression:
            self.sent = not self.coordinate
            value = self.sent
        elif "getBoundingClientRect()" in expression:
            value = {"x": 20, "y": 30}
        else:
            value = True
        return {"result": {"value": value}}


class DianDianTest(unittest.TestCase):
    def setUp(self):
        self.config = deepcopy(DEFAULTS)
        self.token = "tok" + "6" * 12
        self.note = {"note_id": "fixture-v", "xsec_token": self.token}
        self.sleeps = []

    def provider(self, chat):
        return DianDianProvider(self.config, chat, "https://www.rednote.com",
                                sleep_fn=self.sleeps.append, max_poll=4)

    def test_video_resets_history_sends_private_link_and_masks_echo(self):
        chat = Chat(reply="原文 " + self.token)
        result = self.provider(chat).extract_video(self.note)
        self.assertEqual(result.status, "ok")
        self.assertFalse(chat.history)
        self.assertEqual(self.sleeps[:2], [1.2, 1.2])
        self.assertIn(note_url("fixture-v") + "?xsec_token=" + self.token, chat.prompt)
        self.assertNotIn(self.token, result.text)
        self.assertEqual([params["url"] for method, params in chat.commands if method == "Page.navigate"],
                         ["https://www.rednote.com/ai_chat"])

    def test_image_uses_canonical_link_and_coordinate_fallback(self):
        chat = Chat(history=False, coordinate=True)
        result = self.provider(chat).extract_image(self.note)
        self.assertEqual(result.status, "ok")
        self.assertTrue(chat.prompt.endswith(note_url("fixture-v")))
        self.assertNotIn(self.token, chat.prompt)
        self.assertEqual([params["type"] for method, params in chat.commands if method == "Input.dispatchMouseEvent"],
                         ["mousePressed", "mouseReleased"])

    def test_failure_before_send_and_disabled_capability_do_not_submit(self):
        chat = Chat(history=False, broken=True)
        result = self.provider(chat).extract_image(self.note)
        self.assertEqual((result.status, result.reason), ("page_transient", "cdp_interrupted"))
        self.assertFalse(chat.sent)
        self.config["capabilities"]["image_extract"] = "disabled"
        chat = Chat()
        result = self.provider(chat).extract_image(self.note)
        self.assertEqual(result.reason, "IMAGE_EXTRACT_DISABLED")
        self.assertEqual(chat.commands, [])

    def test_only_structured_evidence_can_confirm_removal(self):
        chat = Chat(history=False, reply="这篇笔记已失效")
        self.assertEqual(self.provider(chat).extract_video(self.note).status, "ok")
        chat = Chat(history=False, evidence="deleted")
        result = self.provider(chat).extract_video(self.note)
        self.assertEqual((result.status, result.evidence, result.permanent),
                         ("confirmed_unavailable", "deleted", True))
