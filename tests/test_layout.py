import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from xhs_collector.config import SCHEMA, load_config, read_config
from xhs_collector.contract import CollectorError
from xhs_collector.layout import Layout, relative_path

REPO = Path(__file__).resolve().parents[1]


class LayoutTest(unittest.TestCase):
    def test_standard_and_custom(self):
        root = Path("output")
        self.assertEqual(Layout.from_config(root, {"preset": "standard"}).entries,
                         ("videos", "images", "ledger.md", "ledger.xlsx"))
        values = {"preset": "custom", "video_dir": "分区/视频", "image_dir": "分区/图文",
                  "ledger_md": "历史/总表.md", "ledger_xlsx": "历史/总表.xlsx"}
        self.assertEqual(Layout.from_config(root, values).target(values["ledger_md"]),
                         root / "历史" / "总表.md")
        with self.assertRaises(ValueError):
            Layout.from_config(root, {"preset": "standard", "video_dir": "elsewhere"})

    def test_escape_and_collisions_rejected_for_both_platforms(self):
        for raw in ("../outside.md", "/root/file", "D:\\outside", "D:/outside",
                    "a//b", "a/CON.md", "a/a. ", "a/./b"):
            with self.subTest(path=raw), self.assertRaises(ValueError):
                relative_path(raw)
        for args in ({"video_dir": "assetS/child"}, {"image_dir": "Videos/nested"},
                     {"ledger_md": "bad.xlsx"}, {"ledger_xlsx": "images/out.xlsx"}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                Layout(Path("output"), **args)

    def test_target_cannot_follow_parent_symlink_outside_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output"
            output.mkdir()
            try:
                (output / "nested").symlink_to(root, target_is_directory=True)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    self.skipTest("Windows symlink privilege is unavailable")
                raise
            layout = Layout(output, ledger_md="nested/ledger.md")
            with self.assertRaises(ValueError):
                layout.target(layout.ledger_md)

    def test_config_priority_and_examples(self):
        self.assertEqual(SCHEMA, json.loads((REPO / "config/config.schema.json").read_text("utf-8")))
        example = REPO / "config/example.config.yaml"
        self.assertEqual(read_config(example)["version"], 2)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "source.yaml"
            config.write_text(
                "version: 2\nruntime:\n  output_dir: file-output\n"
                "browser:\n  channel: edge\n  headless: true\n", encoding="utf-8",
            )
            env = {"XHS_HOME": str(root / "private"), "XHS_BROWSER_CHANNEL": "chrome",
                   "XHS_OUTPUT_DIR": str(root / "env-output")}
            args = Namespace(config=str(config), output_dir=str(root / "cli-output"), headless=False)
            value = load_config(args, env)
            self.assertEqual(value.layout.root, root.resolve() / "cli-output")
            self.assertEqual(value.values["browser"], {"channel": "chrome", "headless": False,
                                                       "executable": None})
            value = load_config(Namespace(config=str(example)), env)
            self.assertTrue(value.output_configured)

    def test_strict_config_does_not_accept_unsafe_ratio_or_secret_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "source.yaml"
            for contents in (
                "version: 2\nsync:\n  safety_min_ratio: 0.90\n",
                "version: 2\nllm:\n  api_key: placeholder\n",
                "version: 2\nruntime:\n  profile: aux\n",
                "version: 2\nversion: 2\n",
                "version: 2\nlayout:\n  preset: custom\n",
            ):
                with self.subTest(contents=contents):
                    config.write_text(contents, encoding="utf-8")
                    with self.assertRaises(CollectorError):
                        load_config(Namespace(config=str(config)), {"XHS_HOME": str(root / "private")})
