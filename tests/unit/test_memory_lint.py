"""Unit tests for layered memory lint reports."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_workshop.memory import MemoryError
from agent_workshop.memory.init_cmd import init_memory_store
from agent_workshop.memory.lint import lint_memory


class LintMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.workspace = Path(temp_dir.name).resolve()
        self.root = self.workspace / "memory"
        self._write("00-index.md", "# Memory Index\n")
        self._write("10-preferences.md", "# Preferences\n")
        self._write("20-projects.md", "# Projects Overview\n")

    def _write(self, relative_path: str, content: str) -> None:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_fresh_english_and_chinese_stores_pass_strict_lint(self) -> None:
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                root = self.workspace / lang
                init_memory_store(root=root, lang=lang)

                report = lint_memory(memory_root=root, strict=True)

                self.assertIs(report.clean, True, report.to_dict())
                self.assertEqual(report.memory_root, str(root))
                self.assertEqual(report.checked_files, 3)

    def test_rejects_missing_memory_root(self) -> None:
        with self.assertRaisesRegex(MemoryError, "Memory root directory does not exist"):
            lint_memory(memory_root=self.workspace / "missing")

    def test_reports_broken_markdown_and_wiki_links(self) -> None:
        self._write("00-index.md", "# Index\n\n[bad](missing.md)\n[[nonexistent-card]]\n")

        report = lint_memory(memory_root=self.root)

        self.assertFalse(report.clean)
        self.assertEqual(
            [(i.path, i.line, i.code, i.severity) for i in report.broken_links],
            [
                ("00-index.md", 3, "broken_link", "error"),
                ("00-index.md", 4, "broken_link", "error"),
            ],
        )
        self.assertIn("missing.md", report.broken_links[0].message)
        self.assertIn("nonexistent-card", report.broken_links[1].message)
        self.assertEqual(report.boundary_errors, ())

    def test_accepts_valid_links_and_ignores_links_in_code(self) -> None:
        self._write("10-preferences.md", "# Preferences\n\n## Section\n")
        self._write("50-projects/alpha-card.md", "# Alpha\n\n[Index](../00-index.md)\n")
        self._write(
            "00-index.md",
            "# Index\n\n"
            "[prefs](10-preferences.md#section) and [[alpha-card|Alpha]]\n"
            "[external](https://example.invalid)\n"
            "```markdown\n"
            "[ignored](fenced-missing.md) and [[ignored-fenced-card]]\n"
            "```\n"
            "`[ignored](inline-missing.md)` and `[[ignored-inline-card]]`\n",
        )

        report = lint_memory(memory_root=self.root)

        self.assertIs(report.clean, True, report.to_dict())
        self.assertEqual(report.checked_files, 4)

    def test_reports_boundary_escapes_and_absolute_paths(self) -> None:
        (self.workspace / "outside.md").write_text("# Outside\n", encoding="utf-8")
        self._write(
            "00-index.md",
            "# Index\n\n"
            "[escape](../outside.md)\n"
            "[absolute](/etc/passwd)\n"
            "[drive](Z:/outside.md)\n",
        )

        report = lint_memory(memory_root=self.root)

        self.assertFalse(report.clean)
        self.assertEqual(
            [(i.path, i.line, i.code) for i in report.boundary_errors],
            [
                ("00-index.md", 3, "link_escapes_memory_root"),
                ("00-index.md", 4, "link_escapes_memory_root"),
                ("00-index.md", 5, "link_escapes_memory_root"),
            ],
        )
        self.assertEqual(report.broken_links, ())

    def test_reports_index_and_card_line_limits(self) -> None:
        self._write("00-index.md", "# Index\nFirst\nSecond\n")
        self._write("50-projects/alpha-card.md", "# Alpha\nFirst\nSecond\n")

        at_limit = lint_memory(memory_root=self.root, max_index_lines=3, max_card_lines=3)
        report = lint_memory(memory_root=self.root, max_index_lines=2, max_card_lines=2)

        self.assertTrue(at_limit.clean, at_limit.to_dict())
        self.assertFalse(report.clean)
        self.assertCountEqual(
            [(i.path, i.code) for i in report.oversized_files],
            [
                ("00-index.md", "index_line_limit_exceeded"),
                ("50-projects/alpha-card.md", "card_line_limit_exceeded"),
            ],
        )

    def test_reports_file_byte_limit_for_multibyte_content(self) -> None:
        text = "摘要" * 16
        self._write("30-daily/sample.md", text)

        at_limit = lint_memory(memory_root=self.root, max_file_bytes=len(text.encode("utf-8")))
        report = lint_memory(memory_root=self.root, max_file_bytes=len(text))

        self.assertTrue(at_limit.clean, at_limit.to_dict())
        self.assertFalse(report.clean)
        self.assertEqual(
            [(i.path, i.code) for i in report.oversized_files],
            [("30-daily/sample.md", "max_file_bytes_exceeded")],
        )

    def test_reports_missing_required_files(self) -> None:
        root = self.workspace / "empty"
        root.mkdir()

        report = lint_memory(memory_root=root)

        self.assertFalse(report.clean)
        self.assertCountEqual(
            [(i.path, i.code) for i in report.schema_errors],
            [
                ("00-index.md", "missing_required_file"),
                ("10-preferences.md", "missing_required_file"),
                ("20-projects.md", "missing_required_file"),
            ],
        )

    def test_requires_h1_in_index_and_project_cards(self) -> None:
        self._write("00-index.md", "## Index\n")
        self._write("50-projects/alpha-card.md", "## Alpha\n")

        report = lint_memory(memory_root=self.root)

        self.assertFalse(report.clean)
        self.assertCountEqual(
            [(i.path, i.code) for i in report.schema_errors],
            [
                ("00-index.md", "missing_h1_heading"),
                ("50-projects/alpha-card.md", "missing_h1_heading"),
            ],
        )

    def test_requires_daily_directory_in_strict_mode(self) -> None:
        (self.root / "40-weekly").mkdir()
        (self.root / "50-projects").mkdir()

        relaxed = lint_memory(memory_root=self.root)
        report = lint_memory(memory_root=self.root, strict=True)

        self.assertTrue(relaxed.clean, relaxed.to_dict())
        self.assertFalse(report.clean)
        self.assertEqual(
            [(i.path, i.code) for i in report.schema_errors],
            [("30-daily", "missing_required_dir")],
        )


if __name__ == "__main__":
    unittest.main()
