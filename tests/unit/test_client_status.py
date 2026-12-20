"""Local bundle checks with disposable profiles only."""

import argparse
import json
import shutil
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import client_status as status  # noqa: E402
from scripts.build_client_bundle import stage_bundle  # noqa: E402


def fixture(base):
    home, repo, path = base / "home", base / "source", base / "bundle A"
    for folder in (path, repo / "src/agent_workshop", repo / "skills/sample"):
        folder.mkdir(parents=True)
    (repo / "LICENSE").touch()
    (repo / "skills/sample/SKILL.md").write_bytes(b"sample")
    (repo / "pyproject.toml").write_bytes(b'[project]\nversion="1.0.4"\n')
    (repo / "src/agent_workshop/__init__.py").write_bytes(b'__version__ = "1.0.4"\n')
    for client, rel in status.MANIFEST.items():
        manifest = repo / "plugins" / client / rel
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(b'{"name":"agent-workshop","version":"1.0.4"}')
    anti = repo / "plugins/antigravity"
    (anti / "rules").mkdir()
    (anti / "rules/AGENTS.md").write_bytes(b"rules")
    (anti / "README.md").touch()
    args = argparse.Namespace(uv_bin="uv", python_bin=sys.executable, deps_from=None)
    stage_bundle(path, repo, path, args)
    bundle = status.bundle_at(path)
    for name, folder in status.locations(home, bundle).items():
        shutil.copytree(path / "plugins" / name, folder)
    (home / ".codex/config.toml").write_bytes((
        "unrelated = 'private-value'\r\n"
        "[plugins.'agent-workshop@agent-workshop-uv']\r\nenabled = true\r\n"
        f"[marketplaces.agent-workshop-uv]\r\nsource = '{path}'\r\n"
    ).encode())
    (home / ".gemini/config/config.json").write_bytes(
        b'{"plugins":{"agent-workshop":{"enabled":true}}}'
    )
    return home, repo, bundle


class ClientStatusTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home, self.repo, self.bundle = fixture(Path(temp.name).resolve())
        self.plugins = status.locations(self.home, self.bundle)

    def report(self, **kwargs):
        return status.report(self.home, self.bundle, self.repo, **kwargs)

    def test_read_only_and_extras(self):
        (self.plugins["antigravity"] / "skills/user.md").write_bytes(b"mine")
        before = status.tree(self.home)
        with patch.object(status, "processes", side_effect=AssertionError):
            result = self.report()
        self.assertTrue(result["ok"])
        self.assertEqual(before, status.tree(self.home))
        self.assertNotIn("private-value", json.dumps(result))

    def test_mixed_or_unknown_processes(self):
        for rows, state in [
            (None, "unknown"), (["antigravity current"], "unknown"),
            (["codex current", "codex other", "antigravity current"], "other_bundle"),
            (["codex current", "antigravity current"], "current"),
        ]:
            with self.subTest(rows=rows), patch.object(status, "processes", return_value=rows):
                result = self.report(probe=True)
                self.assertEqual(result["ok"], state == "current")
                self.assertEqual(result["clients"]["codex"]["processes"]["state"], state)

    def test_same_version_content_drift(self):
        (self.repo / "src/agent_workshop/extra.py").touch()
        self.assertFalse(self.report()["matches_source"])
        (self.plugins["codex"] / ".mcp.json").write_bytes(b"{}")
        self.assertFalse(self.report()["clients"]["codex"]["files_match"])

    def test_bad_profile_does_not_hide_other_client(self):
        (self.home / ".codex/config.toml").write_bytes(b"private-value")
        result = self.report()
        self.assertFalse(result["ok"])
        self.assertTrue(result["clients"]["antigravity"]["files_match"])
        self.assertNotIn("private-value", json.dumps(result))

    def test_duplicate_registration(self):
        (self.home / ".gemini/config/mcp_config.json").write_bytes(
            b'{"mcpServers":{"agent-workshop":{}}}'
        )
        self.assertFalse(self.report()["clients"]["antigravity"]["registered"])

    def test_unsafe_manifest_and_launcher(self):
        with self.assertRaises(ValueError):
            status.manifest_version(b'{"name":"agent-workshop","version":"../other"}')
        for name, rel in status.MCP.items():
            file = self.bundle.path / "plugins" / name / rel
            file.write_bytes(file.read_bytes().replace(b"--offline", b"--modified"))
        with self.assertRaises(ValueError):
            status.bundle_at(self.bundle.path)

    def test_linked_profile_rejected(self):
        manifest = self.plugins["antigravity"] / "plugin.json"
        (self.home / "linked").hardlink_to(manifest)
        self.assertFalse(self.report()["ok"])
