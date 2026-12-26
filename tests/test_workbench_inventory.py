"""Keep local acceptance notes in step with executable checks and detect merge debris."""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "docs" / "工作台功能与回归验收.md"


class WorkbenchInventoryTests(unittest.TestCase):
    @unittest.skipUnless(INVENTORY.is_file(), "本地验收文档未随仓库发布")
    def test_acceptance_document_lists_current_checks(self):
        pattern = r"\b(?:test|verify|bench)_\w+\.(?:py|cjs)\b"
        listed = set(re.findall(pattern, INVENTORY.read_text(encoding="utf-8")))
        actual = {p.name for p in (ROOT / "tests").iterdir() if p.is_file() and re.fullmatch(pattern, p.name)}
        self.assertSetEqual(actual, listed)

    def test_no_unresolved_merge_markers_in_source_or_tests(self):
        marker = re.compile(rb"^(?:<{7}|>{7}|\|{7})(?: |$)|^={7}$")
        paths = list(ROOT.glob("*.md")) + [ROOT / "main.py", ROOT / ".gitignore"]
        for folder in ("backend", "native", "web", "tests", "docx"):
            paths.extend(p for p in (ROOT / folder).rglob("*")
                         if p.suffix in {".py", ".js", ".cjs", ".html", ".css", ".md", ".json"} and p.is_file())
        conflicts = [f"{p.relative_to(ROOT)}@{n}" for p in paths if p.is_file()
                     for n, line in enumerate(p.read_bytes().splitlines(), 1) if marker.match(line)]
        self.assertEqual([], conflicts)
