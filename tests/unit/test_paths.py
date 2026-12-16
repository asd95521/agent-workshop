"""Unit tests for agent_workshop.core.paths."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_workshop.core import paths
from agent_workshop.core.paths import (
    PathSecurityError,
    ensure_within_root,
    find_scope_violations,
    is_path_allowed,
    match_allow_pattern,
    normalize_allow_pattern,
    normalize_rel_path,
)


class PathsTests(unittest.TestCase):
    def test_normalize_rel_path_posix_and_dots(self) -> None:
        self.assertEqual(normalize_rel_path(r".\src\agent_workshop\core\paths.py"), "src/agent_workshop/core/paths.py")
        self.assertEqual(normalize_rel_path("a//b/./c.txt"), "a/b/c.txt")
        self.assertEqual(normalize_rel_path(".", allow_root=True), ".")

    def test_normalize_rel_path_rejects_escapes_and_absolutes(self) -> None:
        bad_inputs = [
            "",
            "   ",
            ".",
            "./",
            "../secret.txt",
            "src/../../etc/passwd",
            "/etc/passwd",
            "//server/share/file.txt",
            "C:\\Users\\test\\file.txt",
            "D:/repo/file.py",
            "src/\x00bad.py",
        ]
        for raw in bad_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(PathSecurityError):
                    normalize_rel_path(raw)

    def test_exact_and_directory_prefix_matching(self) -> None:
        self.assertTrue(match_allow_pattern("src/core/a.py", "src/core"))
        self.assertTrue(match_allow_pattern("src/core/sub/b.py", "src/core/"))
        # Boundary safety: src/core must NOT match src/core_extra/a.py
        self.assertFalse(match_allow_pattern("src/core_extra/a.py", "src/core"))
        self.assertFalse(match_allow_pattern("src/core_extra/a.py", "src/core/"))
        # Trailing slash only matches inside directory
        self.assertFalse(match_allow_pattern("src/core", "src/core/"))
        self.assertTrue(match_allow_pattern("src/core", "src/core"))

    def test_glob_matching(self) -> None:
        self.assertTrue(match_allow_pattern("src/a.py", "src/*.py"))
        self.assertFalse(match_allow_pattern("src/sub/a.py", "src/*.py"))
        self.assertTrue(match_allow_pattern("src/a.py", "src/**/*.py"))
        self.assertTrue(match_allow_pattern("src/sub/deep/a.py", "src/**/*.py"))
        self.assertTrue(match_allow_pattern("src/sub/a.py", "src/**"))
        self.assertFalse(match_allow_pattern("src", "src/**"))
        self.assertTrue(match_allow_pattern("docs/v1.md", "docs/v?.md"))
        self.assertTrue(match_allow_pattern("docs/a.md", "docs/[ab].md"))
        self.assertFalse(match_allow_pattern("docs/c.md", "docs/[ab].md"))

    def test_root_pattern_and_fail_closed_empty_allowlist(self) -> None:
        self.assertEqual(normalize_allow_pattern("./"), ".")
        self.assertTrue(match_allow_pattern("any/file.py", "."))
        self.assertFalse(is_path_allowed("src/a.py", []))

    def test_find_scope_violations(self) -> None:
        changed = [
            "src\\core\\paths.py",
            "src/core_extra/hack.py",
            "tests/unit/test_paths.py",
            "README.md",
        ]
        violations = find_scope_violations(changed, ["src/core/", "tests/**/*.py"])
        self.assertEqual(violations, ["README.md", "src/core_extra/hack.py"])

    def test_ensure_within_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            inside = root / "sub" / "file.txt"
            inside.parent.mkdir()
            inside.write_text("ok", encoding="utf-8")
            outside = Path(tmp) / "outside.txt"
            outside.write_text("nope", encoding="utf-8")

            resolved = ensure_within_root(root, inside)
            self.assertEqual(resolved, inside.resolve())
            with self.assertRaises(PathSecurityError):
                ensure_within_root(root, outside)

    def test_extended_prefix_unchanged_on_posix(self) -> None:
        path = Path(r"\\?\C:\root\file")
        with patch.object(paths, "os", SimpleNamespace(name="posix")):
            self.assertIs(paths._normalize_windows_extended_prefix(path), path)


@patch.object(paths, "os", SimpleNamespace(name="nt"))
@patch.object(paths, "Path", PureWindowsPath)
class WindowsPathsTests(unittest.TestCase):
    @staticmethod
    def _check_resolved_paths(root: str, target: str) -> PureWindowsPath:
        # Model the two independent resolve() results without relying on thread timing.
        root_path = Mock(spec=Path)
        target_path = Mock(spec=Path)
        root_path.resolve.return_value = PureWindowsPath(root)
        target_path.resolve.return_value = PureWindowsPath(target)
        return ensure_within_root(root_path, target_path)

    def test_mixed_extended_prefixes_return_normalized_target(self) -> None:
        for plain, extended in [
            (r"C:\root", r"\\?\C:\root"),
            (r"\\server\share", r"\\?\UNC\server\share"),
            (r"\\server\share\root", r"\\?\unc\server\share\root"),
        ]:
            suffix = r"\jobs\key\cursor.json"
            for root, target in [(plain, extended + suffix), (extended, plain + suffix)]:
                with self.subTest(root=root, target=target):
                    self.assertEqual(
                        self._check_resolved_paths(root, target), PureWindowsPath(plain + suffix)
                    )

    def test_managed_lock_comparison_after_concurrent_directory_creation(self) -> None:
        from agent_workshop.roles import RolesError, resolve_managed_path

        root, target = Mock(spec=Path), Mock(spec=Path)
        root.resolve.side_effect = [PureWindowsPath(r"C:\state"), PureWindowsPath(r"\\?\C:\state")]
        target.resolve.return_value = PureWindowsPath(r"C:\state\routing.lock")
        target.relative_to.return_value = PureWindowsPath("routing.lock")
        target.is_symlink.return_value = False
        self.assertIs(resolve_managed_path(root, target), target)
        root.resolve.side_effect = None
        root.resolve.return_value = PureWindowsPath(r"\\?\C:\state")
        target.resolve.return_value = PureWindowsPath(r"C:\state\other.lock")
        with self.assertRaisesRegex(RolesError, "Linked managed path"):
            resolve_managed_path(root, target)

    def test_extended_prefixes_do_not_hide_escapes(self) -> None:
        for root, target in [
            (r"C:\root", r"\\?\C:\outside\file"),
            (r"\\?\C:\root", r"C:\root_extra\file"),
            (r"C:\root", r"\\?\D:\root\file"),
            (r"\\server\share", r"\\?\UNC\server\other\file"),
            (r"C:\root", r"\\?\Volume{1234}\foo"),
        ]:
            with self.subTest(root=root, target=target), self.assertRaises(PathSecurityError):
                self._check_resolved_paths(root, target)

    def test_only_drive_and_unc_share_prefixes_are_stripped(self) -> None:
        normalize = paths._normalize_windows_extended_prefix
        self.assertEqual(normalize(PureWindowsPath(r"\\?\C:")), PureWindowsPath("C:"))
        self.assertEqual(normalize(PureWindowsPath("\\\\?\\C:\\")), PureWindowsPath("C:\\"))
        for raw in [
            r"\\?\C:relative",
            r"\\?\1:\file",
            r"\\?\UNC\server",
            r"\\?\Volume{1234}\foo",
            r"\\?\GLOBALROOT\Device\HarddiskVolume1\foo",
            r"\\?\PhysicalDrive0",
        ]:
            with self.subTest(raw=raw):
                path = PureWindowsPath(raw)
                self.assertIs(normalize(path), path)


if __name__ == "__main__":
    unittest.main()
