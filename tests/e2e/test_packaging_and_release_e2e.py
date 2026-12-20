"""Exercise the release gate and the installed distribution from outside the checkout."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from importlib.metadata import distributions
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_workshop import __version__
from agent_workshop.core.secret_guard import scan_path
from agent_workshop.mcp_server.studio import MCP_APP_MIME_TYPE, STUDIO_APP_URI

ROOT = Path(__file__).resolve().parents[2]
AUDIT = ROOT / "scripts" / "release_audit.py"
BUNDLE = ROOT / "scripts" / "build_client_bundle.py"
STUDIO_HTML = Path("agent_workshop/mcp_server/ui/studio.html")
STUDIO_NOTICES = Path("agent_workshop/mcp_server/THIRD_PARTY_NOTICES.txt")
CODEX = "plugins/codex/.codex-plugin/plugin.json"
ANTIGRAVITY = "plugins/antigravity/plugin.json"
VERSIONS = (
    "src/agent_workshop/__init__.py", "ui/studio/package.json", "ui/studio/package-lock.json",
    "ui/studio/src/main.js", CODEX, ANTIGRAVITY,
)
CHECKS = {
    "secret_guard", "git_history_sanitization", "tracked_hygiene", "package_data",
    "version_consistency",
}


class PackagingAndReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="agent-workshop-release-")
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}

    def run_command(self, *args, cwd=None, env=None, status=0, input_text=None, timeout=None):
        result = subprocess.run(
            args, cwd=cwd or self.temp, env=env or self.env, input=input_text, timeout=timeout,
            capture_output=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def make_package(self) -> Path:
        repo = self.temp / "repo"
        repo.mkdir()
        for name in ("pyproject.toml", *VERSIONS):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, repo / name)
        for section in ("memory", "roles"):
            directory = repo / "src" / "agent_workshop" / section / "templates" / "sample"
            directory.mkdir(parents=True)
            (directory / "example.md").touch()
        ui = repo / "src" / STUDIO_HTML
        ui.parent.mkdir(parents=True)
        ui.write_text(
            f'<script>new wd({{name:"Agent Workshop Studio",version:"{__version__}"}},{{}})</script>',
            encoding="utf-8",
        )
        return repo

    def version_check(self, repo: Path, status=0) -> dict:
        result = self.run_command(sys.executable, AUDIT, "--repo", repo, "--json", status=status)
        report = json.loads(result.stdout)
        self.assertEqual(report["clean"], status == 0)
        self.assertEqual(set(report["checks"]), CHECKS)
        return report["checks"]["version_consistency"]

    def test_version_consistency_checks_all_sources_and_each_lock_version(self) -> None:
        repo = self.make_package()
        html = (Path("src") / STUDIO_HTML).as_posix()
        check = self.version_check(repo)
        self.assertTrue(check["clean"])
        self.assertEqual(check["expected_version"], "1.0.5")
        self.assertCountEqual(check["checked_files"], [*VERSIONS, html])
        self.assertEqual(check["mismatches"], [])
        for name in (*VERSIONS, html):
            with self.subTest(path=name):
                path = repo / name
                original = path.read_text(encoding="utf-8")
                path.write_text(original.replace(__version__, "0.1.0", 1), encoding="utf-8")
                failed = self.version_check(repo, status=2)
                self.assertFalse(failed["clean"])
                issue, = failed["mismatches"]
                self.assertEqual(issue["path"], name)
                self.assertEqual(issue["actual"], "0.1.0")
                path.write_text(original, encoding="utf-8")

        lock = repo / "ui/studio/package-lock.json"
        data = json.loads(lock.read_bytes())
        del data["packages"][""]["version"]
        lock.write_text(json.dumps(data), encoding="utf-8")
        issue, = self.version_check(repo, status=2)["mismatches"]
        self.assertEqual(issue["field"], 'packages[""].version')
        self.assertIsNone(issue["actual"])

    def test_version_consistency_uses_project_version_and_rejects_invalid_sources(self) -> None:
        repo = self.make_package()
        project = repo / "pyproject.toml"
        text = project.read_text(encoding="utf-8")
        project.write_text(text.replace('version = "1.0.5"', 'version = "2.0.0"'), encoding="utf-8")
        check = self.version_check(repo, status=2)
        self.assertEqual(check["expected_version"], "2.0.0")
        self.assertEqual(len(check["mismatches"]), 8)

        project.write_text(text.replace('version = "1.0.5"', ''), encoding="utf-8")
        self.assertFalse(self.version_check(repo, status=2)["clean"])
        project.write_text(text, encoding="utf-8")
        (repo / CODEX).write_text("[]", encoding="utf-8")
        ui = repo / "src" / STUDIO_HTML
        ui.write_text("<title>Agent Workshop Studio</title>", encoding="utf-8")
        check = self.version_check(repo, status=2)
        self.assertCountEqual([m["path"] for m in check["mismatches"]],
                              [CODEX, (Path("src") / STUDIO_HTML).as_posix()])

    def test_version_consistency_checks_multiple_literals_and_redacts_findings(self) -> None:
        repo = self.make_package()
        secret = "ghp_" + "Ab12" * 6
        ui = repo / "src" / STUDIO_HTML
        with ui.open("a", encoding="utf-8") as stream:
            stream.write("<script>new App({name: 'Agent Workshop Studio', version: '"
                         + secret + "'})</script>")
        result = self.run_command(sys.executable, AUDIT, "--repo", repo, "--json", status=2)
        self.assertNotIn(secret, result.stdout + result.stderr)
        issue, = json.loads(result.stdout)["checks"]["version_consistency"]["mismatches"]
        self.assertEqual(issue["path"], ui.relative_to(repo).as_posix())
        self.assertEqual(issue["actual"], "[REDACTED:github_token]")

    def test_version_consistency_requires_missing_files_only_in_full_checkout(self) -> None:
        repo = self.make_package()
        (repo / CODEX).unlink()
        check = self.version_check(repo)
        self.assertTrue(check["clean"])
        self.assertNotIn(CODEX, check["checked_files"])
        (repo / "scripts").mkdir()
        shutil.copyfile(AUDIT, repo / "scripts/release_audit.py")
        issue, = self.version_check(repo, status=2)["mismatches"]
        self.assertEqual(issue["path"], CODEX)

    def test_build_client_bundle_and_start_isolated_mcp(self) -> None:
        output = self.temp / "client bundle"
        args = (sys.executable, BUNDLE, "--output", output, "--json")
        preview = json.loads(self.run_command(*args, "--dry-run").stdout)
        self.assertTrue(preview["clean"])
        self.assertTrue(preview["dry_run"])
        self.assertFalse(output.exists())
        result = json.loads(self.run_command(*args).stdout)
        self.assertEqual(result["version"], "1.0.5")
        self.assertFalse(result["dry_run"])
        self.assertEqual(Path(result["output"]), output)
        report = scan_path(output)
        self.assertTrue(report.clean, report.to_dict())
        marketplace = json.loads((output / ".agents/plugins/marketplace.json").read_bytes())
        self.assertEqual(marketplace["name"], "agent-workshop-uv")
        self.assertEqual(marketplace["plugins"][0]["source"]["path"], "./plugins/codex")
        for path in ("LICENSE", CODEX, ANTIGRAVITY, "plugins/antigravity/README.md",
                     "plugins/antigravity/rules/AGENTS.md"):
            self.assertEqual((output / path).read_bytes(), (ROOT / path).read_bytes())
        for manifest in (CODEX, ANTIGRAVITY):
            self.assertEqual(json.loads((output / manifest).read_bytes())["version"], "1.0.5")
        runtime = output / "runtime"
        self.assertEqual((runtime / STUDIO_NOTICES).read_bytes(),
                         (ROOT / "src" / STUDIO_NOTICES).read_bytes())
        self.assertEqual((runtime / STUDIO_HTML).read_bytes(),
                         (ROOT / "src" / STUDIO_HTML).read_bytes())
        launcher = [
            "run", "--quiet", "--no-config", "--offline", "--no-project", "--managed-python",
            "--no-python-downloads", "--python", sys.executable, "python",
            "-I", "-B", "-S", "-X", "utf8", str(runtime), "mcp", "serve",
        ]
        for config in ("plugins/codex/.mcp.json", "plugins/antigravity/mcp_config.json"):
            path = output / config
            server = json.loads(path.read_bytes())["mcpServers"]["agent-workshop"]
            self.assertEqual(server, {"command": "uv", "args": launcher})
            for source in (ROOT / "skills").rglob("*"):
                if source.is_file():
                    copy = path.parent / source.relative_to(ROOT)
                    self.assertEqual(copy.read_bytes(), source.read_bytes())
        # Python 3.10 requires a separate tomli runtime when site-packages is disabled.
        if sys.version_info >= (3, 11):
            message = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-03-26"}}
            mcp = self.run_command(
                sys.executable, *launcher[launcher.index("-I"):],
                input_text=json.dumps(message) + "\n", timeout=20,
            )
            self.assertEqual(json.loads(mcp.stdout)["result"]["serverInfo"]["version"], "1.0.5")

    def make_bundle_repo(self) -> Path:
        repo = self.make_package()
        for name in ("LICENSE", "plugins/antigravity/README.md",
                     "plugins/antigravity/rules/AGENTS.md"):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, repo / name)
        shutil.copytree(ROOT / "skills", repo / "skills")
        return repo

    def test_build_client_bundle_copies_offline_dependencies_without_stale_code(self) -> None:
        repo = self.make_bundle_repo()
        deps = self.temp / "dependencies"
        output = self.temp / "bundle"
        for name in ("mcp/__init__.py", "typing_extensions.py", "agent_workshop/__init__.py",
                     "__main__.py", "__pycache__/old.pyc", "mcp/old.pyo"):
            (deps / name).parent.mkdir(parents=True, exist_ok=True)
            (deps / name).write_text("# offline fixture\n", encoding="utf-8")
        (repo / "src/agent_workshop/cache.pyc").touch()
        self.run_command(sys.executable, BUNDLE, "--repo", repo, "--output", output,
                         "--deps-from", deps, "--uv-bin", "custom-uv", "--python-bin", "custom-py")
        runtime = output / "runtime"
        for name in ("mcp/__init__.py", "typing_extensions.py"):
            self.assertEqual((runtime / name).read_bytes(), (deps / name).read_bytes())
        self.assertEqual((runtime / "agent_workshop/__init__.py").read_bytes(),
                         (repo / "src/agent_workshop/__init__.py").read_bytes())
        self.assertIn("from agent_workshop.cli import main", (runtime / "__main__.py").read_text())
        for pattern in ("__pycache__", "*.pyc", "*.pyo"):
            self.assertEqual(list(runtime.rglob(pattern)), [])
        config = json.loads((output / "plugins/codex/.mcp.json").read_bytes())
        server = config["mcpServers"]["agent-workshop"]
        self.assertEqual(server["command"], "custom-uv")
        self.assertEqual(server["args"][server["args"].index("--python") + 1], "custom-py")

    def test_build_client_bundle_rejects_mismatch_and_secrets_before_output(self) -> None:
        repo = self.make_bundle_repo()
        output = self.temp / "bundle"
        args = (sys.executable, BUNDLE, "--repo", repo, "--output", output, "--json")
        secret = "ghp_" + "Ab12" * 6
        for name in (CODEX, ANTIGRAVITY):
            path = repo / name
            original = path.read_bytes()
            path.write_bytes(original.replace(b"1.0.5", b"0.1.0"))
            result = self.run_command(*args, status=2)
            self.assertIn("project.version", json.loads(result.stdout)["error"])
            self.assertFalse(output.exists())
            path.write_bytes(original)
        deps = self.temp / "deps"
        deps.mkdir()
        (deps / "example.py").write_text(secret, encoding="utf-8")
        for params in (("--uv-bin", secret), ("--deps-from", deps), ()):
            if not params:
                (repo / "skills/leak.md").write_text(secret, encoding="utf-8")
            result = self.run_command(*args, *params, status=2)
            self.assertNotIn(secret, result.stdout + result.stderr)
            self.assertIn("secret_guard", json.loads(result.stdout)["error"])
            self.assertFalse(output.exists())

    def test_build_client_bundle_never_writes_user_profiles_or_overwrites_files(self) -> None:
        home = self.temp / "home"
        env = {**self.env, "HOME": str(home), "USERPROFILE": str(home)}
        for name in (".codex", ".gemini"):
            output = home / name / "bundle"
            result = self.run_command(sys.executable, BUNDLE, "--output", output, "--json",
                                      env=env, status=2)
            self.assertIn("client configuration", json.loads(result.stdout)["error"])
            self.assertFalse(home.exists())
        output = self.temp / "existing"
        output.mkdir()
        (output / "LICENSE").write_bytes(b"keep")
        self.run_command(sys.executable, BUNDLE, "--output", output, status=2)
        self.assertEqual((output / "LICENSE").read_bytes(), b"keep")

    def test_release_audit_passes_on_current_repository(self) -> None:
        result = self.run_command(sys.executable, AUDIT, "--json", cwd=ROOT)
        data = json.loads(result.stdout)
        self.assertTrue(data["clean"])
        self.assertEqual(Path(data["repo"]), ROOT)
        self.assertEqual(set(data["checks"]), CHECKS)
        for name, check in data["checks"].items():
            self.assertTrue(check["clean"], name)

    def test_release_audit_rejects_unsanitized_email_and_secret(self) -> None:
        repo = self.make_package()
        secret = "ghp_" + ("A1b2" * 6)
        (repo / f"{secret}.txt").write_text(secret, encoding="utf-8")
        email = "fixture@review.example"
        env = {
            **self.env,
            "GIT_AUTHOR_NAME": "Fixture", "GIT_COMMITTER_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_EMAIL": email,
        }

        def git(*args):
            return self.run_command("git", *args, cwd=repo, env=env).stdout.strip()

        git("init", "-q", "-b", "main")
        git("add", ".")
        commit = git("commit-tree", git("write-tree"), "-m", "Release gate fixture")
        # Only a side branch references the commit. HEAD is still unborn.
        git("update-ref", "refs/heads/fixture-history", commit)
        result = self.run_command(sys.executable, AUDIT, "--repo", repo, "--json", status=2)
        output = result.stdout + result.stderr
        self.assertNotIn(secret, output)
        self.assertNotIn(email, output)
        data = json.loads(result.stdout)
        self.assertFalse(data["clean"])
        history = data["checks"]["git_history_sanitization"]
        self.assertFalse(history["clean"])
        self.assertEqual({f["role"] for f in history["findings"]}, {"author", "committer"})
        self.assertEqual({f["commit"] for f in history["findings"]}, {commit[:12]})
        guard = data["checks"]["secret_guard"]
        self.assertFalse(guard["clean"])
        self.assertEqual(guard["findings_count"], 1)
        self.assertEqual(guard["findings"][0]["rule"], "github_token")
        self.assertTrue(data["checks"]["package_data"]["clean"])
        self.assertTrue(data["checks"]["tracked_hygiene"]["clean"])
        allowed = self.run_command(
            sys.executable, AUDIT, "--repo", repo, "--json", "--allowed-email-domain",
            "first.example", "--allowed-email-domain", "review.example", status=2,
        )
        self.assertTrue(json.loads(allowed.stdout)["checks"]["git_history_sanitization"]["clean"])

    def test_gate_checks_untracked_caches_and_uncovered_templates_without_git(self) -> None:
        repo = self.make_package()
        (repo / ".serena").mkdir()
        path = Path("memory/templates/sample/extra.txt")
        (repo / "src" / "agent_workshop" / path).touch()
        result = self.run_command(sys.executable, AUDIT, "--repo", repo, "--json", status=2)
        checks = json.loads(result.stdout)["checks"]
        self.assertEqual(checks["git_history_sanitization"]["status"], "non_git")
        self.assertEqual(checks["tracked_hygiene"]["paths"], [".serena"])
        self.assertEqual(checks["package_data"]["unmatched"], [path.as_posix()])

    def test_gate_rejects_missing_or_empty_studio_ui_files(self) -> None:
        repo = self.make_package()
        studio = repo / "src" / STUDIO_HTML
        studio.unlink()
        for state in ("empty", "missing"):
            with self.subTest(ui_directory=state):
                if state == "missing":
                    studio.parent.rmdir()
                result = self.run_command(sys.executable, AUDIT, "--repo", repo, "--json", status=2)
                check = json.loads(result.stdout)["checks"]["package_data"]
                self.assertFalse(check["clean"])
                self.assertIn("mcp_server/ui", " ".join(check["errors"]))

    def test_gate_checks_deleted_index_entries_in_unborn_repository(self) -> None:
        repo = self.make_package()
        self.run_command("git", "init", "-q", cwd=repo)
        blocked = repo / "credentials.json"
        blocked.touch()
        self.run_command("git", "add", "-f", "--", blocked.name, cwd=repo)
        blocked.unlink()
        result = self.run_command(sys.executable, AUDIT, "--repo", repo, "--json", status=2)
        checks = json.loads(result.stdout)["checks"]
        self.assertEqual(checks["git_history_sanitization"]["status"], "no_commits")
        self.assertEqual(checks["tracked_hygiene"]["paths"], [blocked.name])
        self.assertTrue(checks["secret_guard"]["clean"])

    @unittest.skipUnless(
        find_spec("pip") is not None and find_spec("setuptools") is not None,
        "Offline packaging smoke test requires pip and setuptools.",
    )
    def test_clean_offline_install_and_cli_smoke(self) -> None:
        site = self.temp / "site"
        cwd = self.temp / "cwd"
        cwd.mkdir()
        # Keep setuptools' in-place build and egg-info output outside the source tree.
        config = self.temp / "build.cfg"
        config.write_text(
            f"[build]\nbuild_base = {self.temp / 'build'}\n[egg_info]\negg_base = {self.temp}\n",
            encoding="utf-8",
        )
        build_env = {
            **self.env, "PYTHONPATH": "", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "DIST_EXTRA_CONFIG": str(config),
        }
        self.run_command(
            sys.executable, "-m", "pip", "install", "--no-index", "--no-cache-dir",
            "--no-build-isolation", "--no-deps", "--target", site, ROOT, cwd=cwd, env=build_env,
        )
        package, = distributions(name="agent-workshop", path=[str(site)])
        self.assertEqual((site / STUDIO_NOTICES).read_bytes(),
                         (ROOT / "src" / STUDIO_NOTICES).read_bytes())
        scripts = package.entry_points.select(group="console_scripts", name="agent-workshop")
        self.assertEqual([s.value for s in scripts], ["agent_workshop.cli:main"])
        for section in ("memory", "roles"):
            source = ROOT / "src" / "agent_workshop" / section / "templates"
            for template in source.rglob("*"):
                if template.is_file():
                    installed = site / template.relative_to(ROOT / "src")
                    self.assertEqual(installed.read_bytes(), template.read_bytes(), str(installed))
        env = {**self.env, "PYTHONPATH": str(site)}
        origin = self.run_command(
            sys.executable, "-c", "import agent_workshop; print(agent_workshop.__file__)", cwd=cwd, env=env
        )
        imported = Path(origin.stdout.strip()).resolve()
        self.assertEqual(imported, site / "agent_workshop" / "__init__.py")
        self.check_installed_studio(site, cwd, env)

        def cli(*args):
            return self.run_command(sys.executable, "-m", "agent_workshop", *args, cwd=cwd, env=env).stdout

        version = cli("--version").strip()
        self.assertEqual(version, f"agent-workshop {package.version}")
        for command in ("mcp", "team"):
            self.assertIn(f"agent-workshop {command}", cli(command, "--help"))
        memory = self.temp / "memory"
        planned = json.loads(cli("memory", "init", "--root", memory, "--lang", "zh",
                                 "--dry-run", "--json"))
        self.assertEqual(planned["lang"], "zh")
        self.assertTrue(planned["dry_run"])
        self.assertIn(str(memory / "00-index.md"), planned["written_files"])
        self.assertFalse(memory.exists())
        project = self.temp / "project"
        project.mkdir()
        role = json.loads(cli("role", "create", "smoke-reviewer", "--project", project,
                              "--from-template", "code-reviewer", "--json"))
        self.assertEqual(role["name"], "smoke-reviewer")
        self.assertIn("# Code Reviewer", (Path(role["path"]) / "ROLE.md").read_text("utf-8"))
        team = json.loads(cli("team", "create", "smoke-panel", "--project", project,
                              "--from-template", "review-panel", "--json"))
        self.assertEqual(team["name"], "smoke-panel")
        self.assertEqual(team["members"], ["code-reviewer", "doc-auditor"])
        for launcher in (site / "bin" / "agent-workshop", site / "bin" / "agent-workshop.exe",
                         site / "Scripts" / "agent-workshop.exe"):
            if launcher.is_file():
                result = self.run_command(launcher, "--version", cwd=cwd, env=env)
                self.assertEqual(result.stdout.strip(), version)

    def check_installed_studio(self, site: Path, cwd: Path, env: dict[str, str]) -> None:
        html = (site / STUDIO_HTML).read_bytes()
        self.assertEqual(html, (ROOT / "src" / STUDIO_HTML).read_bytes())
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "resources/read",
             "params": {"uri": STUDIO_APP_URI}},
        ]
        # A developer's HTML override must not substitute for the installed resource.
        env = {k: v for k, v in env.items() if not k.startswith("AGENT_WORKSHOP_")}
        result = self.run_command(
            sys.executable, "-m", "agent_workshop", "mcp", "serve", cwd=cwd, env=env,
            input_text="".join(json.dumps(message) + "\n" for message in messages), timeout=20,
        )
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2])
        for reply in replies:
            self.assertEqual(reply["jsonrpc"], "2.0")
            self.assertNotIn("error", reply)
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-03-26")
        page, = replies[1]["result"]["contents"]
        self.assertEqual(page["uri"], STUDIO_APP_URI)
        self.assertEqual(page["mimeType"], MCP_APP_MIME_TYPE)
        self.assertEqual(page["text"], html.decode("utf-8"))
