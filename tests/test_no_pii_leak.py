import os
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IGNORED = {".git", ".git-local", ".venv", ".pytest_cache", "__pycache__", "build", "dist"}
PATTERNS = {
    "home path": re.compile(r"/" r"Users/|[A-Z]:[\\/]" r"Users[\\/]", re.I),
    "collection token": re.compile(r"""xsec_token["']?\s*[:=]\s*["']?[\w%+/-]{8,}""", re.I),
    "credential": re.compile(r"""sk-[\w-]{12,}|gh[pousr]_[\w]{15,}|AIza[\w-]{25,}|AKIA[A-Z0-9]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:api[_-]?key|access[_-]?token|password)["']?\s*[:=]\s*["'][\w-]{16,}""", re.I),
}


def _active_patterns():
    patterns = dict(PATTERNS)
    extra = [item.strip() for item in os.environ.get("XHS_PII_DENYLIST", "").split(",") if item.strip()]
    if extra:
        patterns["custom denylist"] = re.compile("|".join(re.escape(item) for item in extra), re.I)
    return patterns


class PrivacyTest(unittest.TestCase):
    def test_repository_has_no_private_identifiers_paths_or_credential_values(self):
        patterns = _active_patterns()
        hits = []
        for path in ROOT.rglob("*"):
            parts = path.relative_to(ROOT).parts
            if any(part in IGNORED or part.endswith(".egg-info") for part in parts) or not path.is_file():
                continue
            for number, line in enumerate(path.read_bytes().decode("utf-8", errors="replace").splitlines(), 1):
                if path == Path(__file__).resolve() and re.match(r'^    "[^"]+": re\.compile', line):
                    continue
                for category, pattern in patterns.items():
                    if pattern.search(line) or pattern.search(path.name):
                        hits.append((path.relative_to(ROOT).as_posix(), number, category))
        self.assertEqual(hits, [])
