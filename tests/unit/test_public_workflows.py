"""Check the public entry points against the files users receive."""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

from agent_workshop import __version__
from agent_workshop.core.config import APP_DIR_NAME, PROJECT_CONFIG_FILENAME, tomllib
from agent_workshop.mcp_server.studio import ROLE_RESOURCE_PREFIX, STUDIO_APP_URI, TEAM_RESOURCE_PREFIX
from agent_workshop.roles.session import AUTO_ACTIVATION_ENABLED

ROOT = Path(__file__).resolve().parents[2]


def headings(path):
    """Anchor format for the simple ATX headings used by these guides."""
    result = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if match := re.fullmatch(r"#{1,6} (.+)", line):
            text = re.sub(r"[^\w -]", "", match.group(1).strip().lower())
            result.add(text.replace(" ", "-"))
    return result


class PublicWorkflowTests(unittest.TestCase):
    def test_relative_guide_links_and_anchors(self):
        pages = [*ROOT.glob("*.md")]
        for folder in ("docs", "examples", "plugins", "skills", ".github"):
            pages.extend((ROOT / folder).rglob("*.md"))
        for path in pages:
            text = path.read_text(encoding="utf-8")
            for target in re.findall(r"\]\(([^)\s]+)\)", text):
                with self.subTest(page=path.relative_to(ROOT), target=target):
                    link = urlsplit(target)
                    if link.scheme == "https":
                        continue
                    self.assertFalse(link.netloc or link.scheme or link.path.startswith("/"))
                    dest = (path.parent / unquote(link.path)).resolve() if link.path else path
                    self.assertTrue(dest.is_relative_to(ROOT))
                    self.assertTrue(dest.is_file(), dest)
                    # Also catch case mistakes on case-insensitive development machines.
                    current = ROOT
                    for part in dest.relative_to(ROOT).parts:
                        self.assertIn(part, {item.name for item in current.iterdir()})
                        current = current / part
                    if link.fragment:
                        self.assertIn(unquote(link.fragment), headings(dest))

    def test_bilingual_entry_points(self):
        for file, other in (("README.md", "README.zh-CN.md"), ("README.zh-CN.md", "README.md")):
            text = (ROOT / file).read_text(encoding="utf-8")
            for marker in ("Agent Workshop", other, "assets/screenshots/release-panel.png",
                           "examples/try_workshop.py",
                           "uv pip install .", "agent-workshop mcp serve", "SECURITY.md", "LICENSE"):
                with self.subTest(page=file, marker=marker):
                    self.assertIn(marker, text)
            self.assertNotRegex(text, r"(?:pip|tool) install agent-workshop\b")
            self.assertNotIn("assets/screenshots/routing-history.png", text)
        for guide in ("README.md", "zh-CN.md"):
            page = (ROOT / "docs/getting-started" / guide).read_text(encoding="utf-8")
            self.assertIn("assets/screenshots/routing-history.png", page)

    def test_package_cli_and_plugin_identifiers(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["name"], "agent-workshop")
        self.assertEqual(project["scripts"], {"agent-workshop": "agent_workshop.cli:main"})
        self.assertEqual(project["version"], __version__)
        self.assertIn("Private :: Do Not Upload", project["classifiers"])
        self.assertEqual(APP_DIR_NAME, project["name"])
        self.assertEqual(PROJECT_CONFIG_FILENAME, ".agent-workshop.toml")
        self.assertEqual(STUDIO_APP_URI, "ui://agent-workshop/studio.html")
        self.assertEqual(ROLE_RESOURCE_PREFIX, "agent-workshop://role/")
        self.assertEqual(TEAM_RESOURCE_PREFIX, "agent-workshop://team/")
        self.assertFalse(AUTO_ACTIVATION_ENABLED)
        for path in ("codex/.codex-plugin/plugin.json", "antigravity/plugin.json"):
            data = json.loads((ROOT / "plugins" / path).read_bytes())
            self.assertEqual(data["name"], "agent-workshop")
            self.assertEqual(data.get("interface", data)["displayName"], "Agent Workshop")
        studio = (ROOT / "src/agent_workshop/mcp_server/ui/studio.html").read_text(encoding="utf-8")
        mark = (ROOT / "assets/brand/mark.svg").read_text(encoding="utf-8").strip()
        self.assertIn(mark, studio)
        self.assertIn("Agent Workshop Studio", studio)

    def test_client_registration_and_project_credit(self):
        codex = json.loads((ROOT / "plugins/codex/.codex-plugin/plugin.json").read_bytes())
        author = codex["author"]["name"]
        self.assertEqual(author, "Agent Workshop contributors")
        self.assertEqual(codex["interface"]["developerName"], author)
        self.assertIn(author, (ROOT / "LICENSE").read_text(encoding="utf-8"))
        config = json.loads((ROOT / "plugins/antigravity/mcp_config.json").read_bytes())
        self.assertEqual(config["mcpServers"], {
            "agent-workshop": {"command": "agent-workshop", "args": ["mcp", "serve"]}
        })

    def test_walkthrough_from_another_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = {**os.environ, "AGENT_WORKSHOP_USER_AGENTS_DIR": str(root / "definitions"),
                   "AGENT_WORKSHOP_STATE_DIR": str(root / "state")}
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(ROOT / "examples/try_workshop.py")],
                cwd=root, env=env, text=True, encoding="utf-8", capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for marker in ("-> no recommendation", "-> release-editor", "-> release-panel",
                           "3 entries | Active roles: 0", "Undid L001 | Remaining lessons: 0"):
                self.assertIn(marker, result.stdout)
            self.assertEqual(list(root.iterdir()), [])
