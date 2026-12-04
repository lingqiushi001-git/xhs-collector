import json
import math
import re
import unittest
from pathlib import Path, PureWindowsPath
from xml.etree import ElementTree as ET

import xhs_collector
from xhs_collector.contract import Code


ROOT = Path(__file__).resolve().parents[1]
ALLOWED_FIELDS = {"name", "displayName", "version", "description", "author", "logo",
                  "suggestedPrompts", "homepage", "repository", "disabled"}


class PluginManifestTest(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((ROOT / "plugin.json").read_text("utf-8"))

    def test_manifest_version_matches_project_version(self):
        project = (ROOT / "pyproject.toml").read_text("utf-8")
        try:
            import tomllib
        except ImportError:
            section = None
            version = None
            for line in project.splitlines():
                line = line.strip()
                if line.startswith("[") and line.endswith("]"):
                    section = line
                key, separator, value = line.partition("=")
                if section == "[project]" and separator and key.strip() == "version":
                    version = json.loads(value.strip())
                    break
            self.assertIsNotNone(version, "Expected a version in [project]")
        else:
            version = tomllib.loads(project)["project"]["version"]
        self.assertEqual(self.manifest["version"], version)
        self.assertEqual(xhs_collector.__version__, self.manifest["version"])

    def test_changelog_mentions_current_version(self):
        changelog = ROOT / "CHANGELOG.md"
        self.assertTrue(changelog.is_file())
        self.assertIn(f"## [{xhs_collector.__version__}]", changelog.read_text("utf-8"))

    def test_docs_cover_troubleshooting_and_version_options(self):
        for path in (ROOT / "README.md", ROOT / "skills" / "xhs-collector" / "SKILL.md"):
            document = path.read_text("utf-8-sig")
            for term in ("--version", "--debug", "XHS_DEBUG", "PRIVATE_DIRECTORY_UNAVAILABLE"):
                with self.subTest(path=path, term=term):
                    self.assertIn(term, document)

    def test_skill_exit_codes_match_contract(self):
        skill = (ROOT / "skills" / "xhs-collector" / "SKILL.md").read_text("utf-8-sig")
        exit_code_lines = [line for line in skill.splitlines() if line.startswith("退出码")]
        self.assertEqual(len(exit_code_lines), 1)
        self.assertEqual({int(value) for value in re.findall(r"`(\d+)`", exit_code_lines[0])},
                         {int(code) for code in Code})

    def test_manifest_has_only_p3_fields_and_display_metadata(self):
        self.assertIsInstance(self.manifest, dict)
        self.assertLessEqual(set(self.manifest), ALLOWED_FIELDS)
        self.assertEqual(self.manifest["name"], "xhs-collector")
        self.assertEqual(self.manifest["displayName"], "小红书收藏采集器")
        self.assertEqual(self.manifest["author"], {"name": "xhs-collector"})
        self.assertTrue(self.manifest["description"].strip())

    def test_manifest_points_to_a_bundled_square_svg(self):
        logo = self.manifest.get("logo")
        self.assertIsInstance(logo, str)
        relative = Path(logo)
        self.assertFalse(relative.is_absolute() or PureWindowsPath(logo).anchor)
        self.assertNotIn("..", relative.parts)
        self.assertNotIn("\\", logo)
        icon = (ROOT / relative).resolve()
        self.assertTrue(icon.is_relative_to(ROOT) and icon.is_file())
        self.assertEqual(icon.suffix, ".svg")
        svg = ET.parse(icon).getroot()
        self.assertEqual(svg.tag, "{http://www.w3.org/2000/svg}svg")
        _, _, width, height = map(float, svg.attrib["viewBox"].replace(",", " ").split())
        self.assertTrue(math.isfinite(width))
        self.assertGreaterEqual(width, 128)
        self.assertEqual(width, height)
        self.assertEqual(svg.get("width"), svg.get("height"))

    def test_suggested_prompts_are_one_to_three_nonempty_strings(self):
        prompts = self.manifest.get("suggestedPrompts")
        self.assertIsInstance(prompts, list)
        self.assertIn(len(prompts), range(1, 4))
        for prompt in prompts:
            self.assertIsInstance(prompt, str)
            self.assertTrue(prompt.strip())

    def test_rules_are_markdown_and_skill_has_frontmatter(self):
        rules = (ROOT / "rules" / "AGENTS.md").read_text("utf-8-sig")
        self.assertTrue(rules.strip())
        self.assertNotRegex(rules.lstrip(), r"^---[ \t]*\r?\n")
        opening, header, body = (ROOT / "skills" / "xhs-collector" / "SKILL.md").read_text(
            "utf-8-sig",
        ).split("---\n", 2)
        self.assertEqual(opening, "")
        self.assertTrue(body.strip())
        fields = {}
        for line in header.splitlines():
            key, separator, value = line.partition(": ")
            self.assertTrue(separator)
            self.assertNotIn(key, fields)
            fields[key] = value.strip().strip("\"'")
        self.assertEqual(fields.get("name"), "xhs-collector")
        self.assertTrue(fields.get("description"))
