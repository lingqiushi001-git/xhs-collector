import unittest

from xhs_collector.core import quality_gate as gate

VIDEO = "主讲人解释每个步骤的背景、基础材料和可复查的操作方法。" * 5
IMAGE = "图文正文记录材料、操作步骤、时间与结果，并注明可以复查的注意事项。"


class ParserRegressionTest(unittest.TestCase):
    def test_last_emoji_summary_heading_and_format_variants(self):
        for heading in ("📌 总结", "## 📝 **视频总结：**", "**📋 内容总结**:",
                        "## **💡 核心总结**", "✨ **总结**", "🎯总结：", "🔍 视频總結"):
            with self.subTest(heading=heading):
                source = f"{VIDEO}\n\n📌 内容总结\n转录里的章节标记\n\n{heading}\n- 确保按顺序完成。"
                result = gate.evaluate_video(source)
                self.assertEqual(result.status, "done")
                self.assertIn("转录里的章节标记", result.raw_text)
                self.assertEqual(result.summary, "- 确保按顺序完成。")
        inline = gate.evaluate_video(f"{VIDEO}\n## 🎯 核心总结：按顺序执行。\n- 复核结果")
        self.assertEqual(inline.summary, "按顺序执行。\n- 复核结果")

    def test_cleanup_removes_head_alerts_and_ui_without_damaging_body(self):
        source = (
            "> ⚠️ 旧告警一\n\u200b\n> ⚠️ 旧告警二\n\n## 原文内容\n\n"
            "根据你提供的笔记，以下是完整原文：\n"
            f"{IMAGE}\u200c\u200d\ufeff\n复制\n正文提到复制代码。\n复制代码\n"
            "> ⚠️ 正文中的安全提醒\n希望以上信息有帮助，如有需要请告诉我。"
        )
        result = gate.parse_markdown_doc(source)
        self.assertTrue(result.has_banner and result.has_zero_width and result.has_button)
        self.assertNotIn("旧告警", result.raw_text)
        self.assertNotIn("希望以上", result.raw_text)
        self.assertNotIn("根据你", result.raw_text)
        self.assertIn("正文提到复制代码。", result.raw_text)
        self.assertIn("正文中的安全提醒", result.raw_text)

    def test_placeholder_refusal_thought_and_short_text_never_pass(self):
        for phrase in ("问题分析中", "正在分析", "正在思考", "思考中", "分析中", "正在生成",
                       "加载中", "正在处理", "（暂无内容）", "(暂无内容)", "待你补充要点",
                       "待补充（点点未返回总结", "无法访问", "无法获取", "无法打开", "已失效",
                       "不存在", "打不开", "暂时无法", "访问失败", "无法读取视频", "看不到视频",
                       "<think>推理</think>", "Thinking Process: draft", "让我先分析一下"):
            with self.subTest(phrase=phrase):
                self.assertEqual(gate.evaluate_video(f"{phrase}\n{VIDEO}\n📌 总结\n要点").status,
                                 "needs_review")
                self.assertEqual(gate.evaluate_image(IMAGE, phrase).status, "needs_review")
        self.assertEqual(gate.evaluate_video(f"{VIDEO}\n📌 总结：").status, "pending")
        self.assertEqual(gate.evaluate_video(f"{VIDEO}\n📌 总结：\n📝 核心总结").status, "pending")
        self.assertEqual(gate.evaluate_image(IMAGE).status, "pending")
        self.assertEqual(gate.evaluate_image(IMAGE, "## 核心总结").status, "pending")
        self.assertEqual(gate.evaluate_image("短正文", "要点").status, "needs_review")
        self.assertEqual(gate.evaluate_image(IMAGE, "提炼步骤").status, "done")
        self.assertEqual(gate.evaluate_image("字" * 180 + "无法访问", "要点").status, "done")

    def test_frontmatter_has_exact_fields_canonical_url_and_false_done(self):
        token = "tok" + "1" * 12
        fields = {"note_id": "fixture-note", "kind": "视频", "status": "done",
                  "title": '实验: "安全"', "url": gate.note_url("fixture-note") + "?xsec_token=" + token}
        text = gate.render_markdown_doc(fields, VIDEO, "（暂无内容）")
        legacy = text.replace(gate.note_url("fixture-note"), fields["url"])
        old_doc = gate.parse_markdown_doc(legacy)
        parsed = gate.parse_markdown_doc(text)
        self.assertEqual(tuple(parsed.fields), gate.FIELDS)
        self.assertTrue(old_doc.has_legacy_token and old_doc.false_done)
        self.assertEqual(old_doc.quality.status, "needs_review")
        self.assertFalse(parsed.has_legacy_token)
        self.assertEqual(parsed.fields["url"], gate.note_url("fixture-note"))
        self.assertEqual(parsed.fields["title"], fields["title"])
        self.assertNotIn(token, text)

    def test_filename_is_portable_and_bounded(self):
        self.assertEqual(gate.safe_note_filename("CON.txt", "video"), "【视频】_CON.txt.md")
        self.assertEqual(gate.safe_note_filename(" A/B: C\tD?. ", "图文"), "【图文】A_B_ C_D_.md")
        self.assertLess(len(gate.safe_note_filename("标题" * 300, "video").encode()), 190)
