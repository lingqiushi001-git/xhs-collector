import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from xhs_collector.contract import CollectorError
from xhs_collector.store import ledger, publisher


class PublisherTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.target = self.root / "ledger.md"
        self.target.write_bytes(b"old")

    def test_replace_failure_leaves_old_file_and_removes_temp(self):
        def fail(source, target):
            self.assertEqual(source.parent, self.target.parent)
            self.assertEqual(source.suffix, ".tmp")
            self.assertEqual(source.read_bytes(), b"new")
            raise OSError("simulated")

        with patch("xhs_collector.store.publisher.os.replace", side_effect=fail):
            with self.assertRaises(OSError):
                publisher.atomic_write(self.target, b"new")
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_late_edit_is_preserved(self):
        original = publisher.file_digest

        def edit_later(path):
            if path.suffix == ".tmp":
                self.target.write_bytes(b"human edit")
            return original(path)

        with patch("xhs_collector.store.publisher.file_digest", side_effect=edit_later):
            with self.assertRaises(CollectorError) as error:
                publisher.publish(self.target, b"new", publisher.digest(b"old"), publisher.digest(b"new"))
        self.assertEqual(error.exception.reason, "PUBLISH_TARGET_CHANGED")
        self.assertEqual(self.target.read_bytes(), b"human edit")

    def test_conflict_copy_and_cloud_placeholders_block(self):
        conflict = self.root / "ledger (冲突副本).md"
        conflict.write_bytes(b"version")
        with self.assertRaises(CollectorError) as error:
            publisher.preflight(self.target, publisher.digest(b"old"))
        self.assertEqual(error.exception.reason, "PUBLISH_CONFLICT_COPY")
        conflict.unlink()
        with patch("xhs_collector.store.publisher.is_placeholder", side_effect=lambda path: path == self.target):
            with self.assertRaises(CollectorError) as error:
                publisher.preflight(self.target, publisher.digest(b"old"))
        self.assertEqual(error.exception.reason, "CLOUD_FILE_NOT_LOCAL")
        self.assertEqual(self.target.read_bytes(), b"old")

    def test_xlsx_and_markdown_keep_seven_columns_and_literal_cells(self):
        items = [{
            "note_id": "fixture-1", "note_type": "video",
            "title": "=AVERAGE(1,2)|示例", "author": "示例作者", "collected_at": "",
            "document_path": "video/season/demo.md",
        }]
        table = tuple(ledger.rows(items))
        self.assertEqual(tuple(map(len, table)), (7, 7))
        self.assertEqual(table[0], ("序号", "标题", "链接", "作者", "收藏时间", "类型", "文档路径"))
        markdown = ledger.render_markdown(table).decode()
        self.assertIn("| 序号 | 标题 | 链接 | 作者 | 收藏时间 | 类型 | 文档路径 |", markdown)
        self.assertIn("| --- | --- | --- | --- | --- | --- | --- |", markdown)
        self.assertIn("| 1 | =AVERAGE(1,2)&#124;示例 | https://www.xiaohongshu.com/explore/fixture-1"
                      " | 示例作者 |  | 视频 | video/season/demo.md |", markdown)
        with ZipFile(io.BytesIO(ledger.render_xlsx(table))) as archive:
            self.assertIsNone(archive.testzip())
            root = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        cells = root.findall(".//{*}c")
        self.assertEqual(len(cells), 14)
        self.assertEqual([cell.get("r") for cell in cells[-7:]], [f"{column}2" for column in "ABCDEFG"])
        self.assertIsNone(root.find(".//{*}f"))
        self.assertEqual([cell.find(".//{*}t").text for cell in cells[:7]], list(table[0]))
        self.assertEqual(cells[8].find(".//{*}t").text, "=AVERAGE(1,2)|示例")
        self.assertEqual(cells[10].find(".//{*}t").text, "示例作者")
        self.assertEqual(cells[13].find(".//{*}t").text, "video/season/demo.md")
        self.assertEqual(ledger.render_xlsx(table), ledger.render_xlsx(table))
