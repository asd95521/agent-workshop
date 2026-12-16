"""Unit tests for layered memory initialization and routing."""

from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from agent_workshop.memory import MemoryError
from agent_workshop.memory.init_cmd import init_memory_store, load_template
from agent_workshop.memory.router import route_memory


ENTRY_FILES = ("00-index.md", "10-preferences.md", "20-projects.md")
LAYER_DIRS = ("30-daily", "40-weekly", "50-projects")


@contextmanager
def _file_links(links: dict[Path, Path]):
    """Use real links when available. Windows may deny symlink creation without Developer Mode."""
    try:
        for link, target in links.items():
            link.symlink_to(os.path.relpath(target, link.parent))
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Keep the target bytes visible and simulate only the two symlink queries.
        for link, target in links.items():
            if not link.is_symlink():
                link.hardlink_to(target)
        is_symlink = Path.is_symlink
        resolve = Path.resolve

        def linked(path):
            return path in links or is_symlink(path)

        def resolved(path, strict=False):
            return resolve(links.get(path, path), strict=strict)

        with patch.object(Path, "is_symlink", linked), patch.object(Path, "resolve", resolved):
            yield
    else:
        yield


class InitMemoryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.workspace = Path(temp_dir.name).resolve()
        self.root = self.workspace / "memory"

    def test_initializes_english_and_chinese_templates(self) -> None:
        for lang, title in (
            ("en", "# Cross-Agent Layered Memory Index"),
            ("zh", "# 跨 Agent 分层记忆总入口"),
        ):
            with self.subTest(lang=lang):
                root = self.workspace / lang
                result = init_memory_store(root=root, lang=lang)

                self.assertEqual(result["memory_root"], str(root))
                self.assertEqual(result["lang"], lang)
                self.assertCountEqual(
                    result["created_dirs"], [str(root), *(str(root / name) for name in LAYER_DIRS)]
                )
                self.assertCountEqual(result["written_files"], [str(root / n) for n in ENTRY_FILES])
                for dirname in LAYER_DIRS:
                    self.assertTrue((root / dirname).is_dir(), dirname)
                for filename in ENTRY_FILES:
                    self.assertEqual(
                        (root / filename).read_text(encoding="utf-8"), load_template(lang, filename)
                    )
                index = (root / "00-index.md").read_text(encoding="utf-8")
                self.assertEqual(index.splitlines()[0], title)

    def test_dry_run_reports_plan_without_creating_files_or_directories(self) -> None:
        entry = self.workspace / "agent" / "entry.md"
        result = init_memory_store(root=self.root, dry_run=True, link_entry=entry)

        self.assertIs(result["dry_run"], True)
        self.assertCountEqual(
            result["created_dirs"],
            [str(self.root), *(str(self.root / name) for name in LAYER_DIRS)],
        )
        self.assertCountEqual(result["written_files"], [str(self.root / n) for n in ENTRY_FILES])
        self.assertEqual(
            result["link_entry"],
            {"path": str(entry), "mode": "dry_run", "target": str(self.root / "00-index.md")},
        )
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_force_dry_run_reports_backup_without_changing_existing_bytes(self) -> None:
        self.root.mkdir()
        index = self.root / "00-index.md"
        original = b"# Existing index\r\n"
        index.write_bytes(original)

        result = init_memory_store(root=self.root, dry_run=True, force=True)

        self.assertIn(str(index), result["written_files"])
        self.assertEqual(len(result["backed_up_files"]), 1)
        backup = Path(result["backed_up_files"][0])
        self.assertEqual(backup.parent, self.root)
        self.assertTrue(backup.name.startswith("00-index.md.bak."))
        self.assertEqual(list(self.root.iterdir()), [index])
        self.assertEqual(index.read_bytes(), original)

    def test_preserves_nonempty_files_without_force(self) -> None:
        self.root.mkdir()
        index = self.root / "00-index.md"
        original = b"# User index\r\n\r\nKeep these notes.\r\n"
        index.write_bytes(original)

        result = init_memory_store(root=self.root, force=False)

        self.assertEqual(result["skipped_files"], [str(index)])
        self.assertCountEqual(
            result["written_files"],
            [str(self.root / "10-preferences.md"), str(self.root / "20-projects.md")],
        )
        self.assertEqual(result["backed_up_files"], [])
        self.assertEqual(list(self.root.glob("*.bak.*")), [])
        self.assertEqual(index.read_bytes(), original)

    def test_force_backs_up_and_overwrites_nonempty_files(self) -> None:
        self.root.mkdir()
        for filename in ENTRY_FILES:
            (self.root / filename).write_text(f"# Custom {filename}\n", encoding="utf-8")

        result = init_memory_store(root=self.root, lang="zh", force=True)

        self.assertEqual(result["skipped_files"], [])
        self.assertCountEqual(result["written_files"], [str(self.root / n) for n in ENTRY_FILES])
        backups = []
        for filename in ENTRY_FILES:
            with self.subTest(filename=filename):
                (backup,) = self.root.glob(f"{filename}.bak.*")
                backups.append(str(backup))
                self.assertEqual(backup.read_text(encoding="utf-8"), f"# Custom {filename}\n")
                self.assertEqual(
                    (self.root / filename).read_text(encoding="utf-8"),
                    load_template("zh", filename),
                )
        self.assertCountEqual(result["backed_up_files"], backups)

    def test_creates_link_entry_with_available_filesystem_support(self) -> None:
        entry = self.workspace / "agent" / "entry.md"
        index = self.root / "00-index.md"

        result = init_memory_store(root=self.root, link_entry=entry)["link_entry"]

        self.assertEqual(result["path"], str(entry))
        self.assertEqual(result["target"], str(index))
        self.assertIn(result["mode"], ("symlink", "pointer_file"))
        if result["mode"] == "symlink":
            self.assertTrue(entry.is_symlink())
            self.assertEqual(entry.resolve(strict=True), index)
        else:
            self.assertFalse(entry.is_symlink())
            self.assertIn(index.as_posix(), entry.read_text(encoding="utf-8"))

    def test_repeated_force_preserves_existing_index_link_and_backup(self) -> None:
        init_memory_store(root=self.root)
        entry = self.workspace / "entry.md"
        index = self.root / "00-index.md"
        index.write_bytes(b"# Custom index\r\n")
        backup = self.root / "00-index.md.bak.fixed"
        backup.write_bytes(b"earlier backup")
        with _file_links({entry: index}), patch(
            "agent_workshop.memory.init_cmd._timestamp_tag", return_value="fixed",
        ), patch("agent_workshop.memory.init_cmd.os.symlink") as recreate:
            original = (index.stat().st_ino, index.stat().st_mtime_ns, entry.lstat().st_ino)
            for _ in range(2):
                result = init_memory_store(root=self.root, link_entry=entry, force=True)
                self.assertEqual(result["link_entry"], {
                    "path": str(entry), "mode": "symlink", "target": str(index),
                })
                self.assertNotIn(str(index), result["written_files"])
                self.assertEqual(list(self.root.glob("00-index.md.bak.*")), [backup])
                self.assertEqual(backup.read_bytes(), b"earlier backup")
                self.assertEqual(index.read_bytes(), b"# Custom index\r\n")
                self.assertEqual(entry.resolve(strict=True), index)
                self.assertEqual(
                    (index.stat().st_ino, index.stat().st_mtime_ns, entry.lstat().st_ino), original,
                )
            recreate.assert_not_called()

    def test_rejects_index_as_link_entry_before_any_writes(self) -> None:
        index = self.root / "00-index.md"
        for entry in (index, Path("."), Path(self.workspace.anchor)):
            with self.subTest(entry=entry), self.assertRaises(MemoryError):
                init_memory_store(root=self.root, link_entry=entry, force=True)
            self.assertFalse(self.root.exists())
        self.root.mkdir()
        index.write_bytes(b"custom")
        alias = self.workspace / "alias.md"
        alias.hardlink_to(index)
        with self.assertRaises(MemoryError):
            init_memory_store(root=self.root, link_entry=alias, force=True)
        self.assertEqual(list(self.root.iterdir()), [index])
        self.assertEqual(index.read_bytes(), b"custom")

    def test_force_preserves_existing_backups_and_replaces_regular_entry(self) -> None:
        self.root.mkdir()
        index = self.root / "00-index.md"
        entry = self.workspace / "entry.md"
        files = {index: b"index\r\n", entry: b"entry\r\n"}
        for path, content in files.items():
            path.write_bytes(content)
            path.with_name(path.name + ".bak.fixed").write_bytes(b"older")
        with patch("agent_workshop.memory.init_cmd._timestamp_tag", return_value="fixed"):
            plan = init_memory_store(root=self.root, link_entry=entry, force=True, dry_run=True)
            result = init_memory_store(root=self.root, link_entry=entry, force=True)
        self.assertEqual(plan["backed_up_files"], result["backed_up_files"])
        self.assertEqual(len(result["backed_up_files"]), 2)
        for path, content in files.items():
            old = path.with_name(path.name + ".bak.fixed")
            self.assertEqual(old.read_bytes(), b"older")
            (new,) = [p for p in path.parent.glob(path.name + ".bak.*") if p != old]
            self.assertIn(str(new), result["backed_up_files"])
            self.assertEqual(new.read_bytes(), content)
        self.assertIn(result["link_entry"]["mode"], ("symlink", "pointer_file"))

    def test_forced_replacement_never_rewrites_a_different_symlink_target(self) -> None:
        entry = self.workspace / "entry.md"
        external = self.workspace / "external.md"
        external.write_bytes(b"private notes")
        with _file_links({entry: external}):
            result = init_memory_store(root=self.root, link_entry=entry, force=True)
        self.assertEqual(result["link_entry"]["path"], str(entry))
        self.assertEqual(external.read_bytes(), b"private notes")
        self.assertEqual(result["backed_up_files"], [])

    def test_writes_pointer_file_when_symlink_is_denied(self) -> None:
        entry = self.workspace / "agent" / "entry.md"
        index = self.root / "00-index.md"
        with patch("agent_workshop.memory.init_cmd.os.symlink", side_effect=PermissionError) as link:
            result = init_memory_store(root=self.root, link_entry=entry)["link_entry"]

        link.assert_called_once_with(index, entry)
        self.assertEqual(
            result, {"path": str(entry), "mode": "pointer_file", "target": str(index)}
        )
        self.assertFalse(entry.is_symlink())
        pointer = entry.read_text(encoding="utf-8")
        for filename in ENTRY_FILES:
            self.assertIn(f"[{filename}]({(self.root / filename).as_posix()})", pointer)

    def test_preserves_existing_link_entry_without_force_and_warns(self) -> None:
        entry = self.workspace / "entry.md"
        original = b"# Existing agent instructions\r\n"
        entry.write_bytes(original)

        result = init_memory_store(root=self.root, force=False, link_entry=entry)

        self.assertEqual(
            result["link_entry"],
            {"path": str(entry), "mode": "skipped", "target": str(self.root / "00-index.md")},
        )
        self.assertIn(str(entry), result["skipped_files"])
        self.assertTrue(any(str(entry) in warning for warning in result["warnings"]))
        self.assertEqual(entry.read_bytes(), original)

    def test_rejects_unsupported_language_before_creating_store(self) -> None:
        with self.assertRaisesRegex(MemoryError, "Unsupported language"):
            init_memory_store(root=self.root, lang="unsupported")
        self.assertFalse(self.root.exists())

    def test_load_template_rejects_unsupported_language_and_missing_resource(self) -> None:
        with self.assertRaisesRegex(MemoryError, "Unsupported template language"):
            load_template("unsupported", "00-index.md")
        with self.assertRaisesRegex(MemoryError, "Failed to load template"):
            load_template("en", "missing.md")


class RouteMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name).resolve() / "memory"
        init_memory_store(root=self.root)

    def _write_card(self, name: str, content: str) -> None:
        (self.root / "50-projects" / f"{name}.md").write_text(content, encoding="utf-8")

    def test_rejects_missing_memory_root(self) -> None:
        with self.assertRaisesRegex(MemoryError, "Memory root directory does not exist"):
            route_memory(memory_root=self.root / "missing")

    def test_returns_entry_guidance_without_matching_cards_by_default(self) -> None:
        lines = ["# Memory Index", *(f"Entry {n}" for n in range(1, 30))]
        (self.root / "00-index.md").write_text("\n\n".join(lines) + "\n", encoding="utf-8")
        self._write_card("sample", "# Sample\n\nA project card.\n")

        result = route_memory(memory_root=self.root)

        self.assertEqual(result["memory_root"], str(self.root))
        self.assertEqual(result["index_path"], str(self.root / "00-index.md"))
        self.assertEqual(result["preferences_path"], str(self.root / "10-preferences.md"))
        self.assertEqual(result["projects_overview_path"], str(self.root / "20-projects.md"))
        self.assertEqual(result["index_excerpt"], "\n".join(lines[:25]))
        self.assertIn("Git status", result["ground_truth_reminder"])
        self.assertIn("real test outputs", result["ground_truth_reminder"])
        self.assertEqual(result["matched_cards"], [])

    def test_route_skips_linked_entry_files_and_cards_before_reading(self) -> None:
        outside = self.root.parent / "external.md"
        outside.write_text(
            "# Private\n| Sample | telemetry | [Sample](50-projects/sample.md) | Private |\n",
            encoding="utf-8",
        )
        links = {self.root / name: outside for name in ENTRY_FILES}
        for path in links:
            path.unlink()
        self._write_card("sample", "# Sample\n\nPublic telemetry.\n")
        cards = self.root / "50-projects"
        links[cards / "external.md"] = outside
        links[cards / "alias.md"] = cards / "sample.md"
        read_text = Path.read_text

        def checked_read(path, *args, **kwargs):
            self.assertNotIn(path, links)
            self.assertNotEqual(path, outside)
            return read_text(path, *args, **kwargs)

        with _file_links(links), patch.object(Path, "read_text", checked_read):
            result = route_memory(memory_root=self.root, query="telemetry")
        for field in ("index_path", "preferences_path", "projects_overview_path"):
            self.assertIsNone(result[field])
        self.assertEqual(result["index_excerpt"], "")
        (card,) = result["matched_cards"]
        self.assertEqual(card["rel_path"], "50-projects/sample.md")
        self.assertEqual(card["summary"], "Public telemetry.")

    def test_route_skips_redirected_cards_directory(self) -> None:
        cards = self.root / "50-projects"
        cards.rmdir()
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "external.md").write_text("# Private telemetry\n", encoding="utf-8")
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(outside), str(cards))
        else:
            cards.symlink_to(outside, target_is_directory=True)
        result = route_memory(memory_root=self.root, query="telemetry")
        self.assertEqual(result["matched_cards"], [])

    def test_project_path_ranks_exact_basename_before_partial_match(self) -> None:
        self._write_card("addon-sample", "# Sample Addon\n\nExtra features.\n")
        self._write_card("sample", "# Sample\n\nMain application.\n")
        self._write_card("unrelated", "# Inventory\n\nTracks stock.\n")

        result = route_memory(memory_root=self.root, project_path="workspaces\\sample\\")

        matches = result["matched_cards"]
        self.assertEqual(
            [card["rel_path"] for card in matches],
            ["50-projects/sample.md", "50-projects/addon-sample.md"],
        )
        self.assertGreater(matches[0]["score"], matches[1]["score"])

    def test_query_ranks_overview_keywords_and_card_text_then_caps_results(self) -> None:
        for name, summary in (
            ("alpha", "Displays telemetry by day."),
            ("bravo", "Summarizes telemetry."),
            ("charlie", "Reads telemetry."),
            ("zeta", "Maintains background jobs."),
            ("unrelated", "Tracks stock."),
        ):
            self._write_card(name, f"# {name.title()}\n\n{summary}\n")
        (self.root / "20-projects.md").write_text(
            "# Projects Overview\n\n"
            "| Project | Keywords | Card | Latest Status |\n"
            "| --- | --- | --- | --- |\n"
            "| Zeta | telemetry | [Zeta](50-projects/zeta.md) | Ready for review |\n",
            encoding="utf-8",
        )

        matches = route_memory(memory_root=self.root, query="telemetry", max_cards=5)[
            "matched_cards"
        ]
        self.assertEqual(
            [card["rel_path"] for card in matches],
            [
                "50-projects/zeta.md",
                "50-projects/alpha.md",
                "50-projects/bravo.md",
                "50-projects/charlie.md",
            ],
        )
        best = matches[0]
        self.assertGreater(best["score"], matches[1]["score"])
        self.assertEqual(best["path"], str(self.root / "50-projects" / "zeta.md"))
        self.assertEqual(best["title"], "Zeta")
        self.assertEqual(best["summary"], "Ready for review")

        capped = route_memory(memory_root=self.root, query="telemetry", max_cards=2)
        self.assertEqual(capped["matched_cards"], matches[:2])


if __name__ == "__main__":
    unittest.main()
