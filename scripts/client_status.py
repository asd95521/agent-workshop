"""Read-only checks for the two local plugins installed from a standard offline bundle."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from agent_workshop.core.config import tomllib  # noqa: E402
from scripts.build_client_bundle import ENTRYPOINT, MARKETPLACE, launcher  # noqa: E402
from scripts.release_audit import file_versions, project_version  # noqa: E402

PLUGIN = "agent-workshop"
MARKET = "agent-workshop-uv"
MANIFEST = {"codex": ".codex-plugin/plugin.json", "antigravity": "plugin.json"}
MCP = {"codex": ".mcp.json", "antigravity": "mcp_config.json"}
INVALID = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError)


def checked(path: Path, *, directory: bool = False) -> Path:
    """Only regular files and directories, including every ancestor."""
    if not path.is_absolute() or ".." in path.parts or path.drive.startswith("\\\\"):
        raise ValueError("expected local absolute path")
    for part in [*reversed(path.parents), path]:
        info = part.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("reparse point")
        if part != path or directory:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("unsafe directory")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsafe file")
    return path


def read(path: Path) -> bytes:
    return checked(path).read_bytes()


def tree(root: Path, *, source: bool = False) -> dict[str, bytes]:
    result = {}

    def visit(folder: Path) -> None:
        for file in checked(folder, directory=True).iterdir():
            if source and (file.name == "__pycache__" or file.suffix in (".pyc", ".pyo")):
                continue
            if stat.S_ISDIR(file.lstat().st_mode):
                visit(file)
            else:
                result[file.relative_to(root).as_posix()] = read(file)

    visit(root)
    return result


@dataclass
class Bundle:
    path: Path
    version: str
    plugins: dict[str, dict[str, bytes]]
    runtime: dict[str, bytes]
    tools: tuple[str, str]

    def matches_source(self, repo: Path) -> bool:
        package = tree(repo / "src/agent_workshop", source=True)
        runtime = {"agent_workshop/" + name: data for name, data in package.items()}
        runtime["__main__.py"] = ENTRYPOINT.encode()
        if self.version != project_version(repo) or self.runtime != runtime:
            return False
        skills = tree(repo / "skills", source=True)
        for client, manifest in MANIFEST.items():
            expected = {"skills/" + name: data for name, data in skills.items()}
            names = [manifest]
            if client == "antigravity":
                names.extend(["README.md", "rules/AGENTS.md"])
            for name in names:
                expected[name] = read(repo / "plugins" / client / name)
            actual = self.plugins[client].copy()
            actual.pop(MCP[client])
            if actual != expected:
                return False
        return True


def manifest_version(data: bytes) -> str:
    info = json.loads(data)
    version = info["version"]
    if info["name"] != PLUGIN or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("invalid plugin manifest")
    return version


def bundle_at(path: Path) -> Bundle:
    path = path.absolute()
    if json.loads(read(path / ".agents/plugins/marketplace.json")) != MARKETPLACE:
        raise ValueError("unexpected marketplace")
    plugins = {key: tree(path / "plugins" / key) for key in MANIFEST}
    runtime = tree(path / "runtime")
    version = manifest_version(plugins["codex"][MANIFEST["codex"]])
    if file_versions(path / "runtime/agent_workshop/__init__.py") != [("__version__", version)]:
        raise ValueError("runtime version mismatch")
    server = json.loads(plugins["codex"][MCP["codex"]])["mcpServers"][PLUGIN]
    tools = (server["command"], server["args"][8])
    if not all(isinstance(item, str) and item for item in tools):
        raise ValueError("invalid launcher")
    for key, files in plugins.items():
        if manifest_version(files[MANIFEST[key]]) != version:
            raise ValueError("client version mismatch")
        if json.loads(files[MCP[key]]) != launcher(path, *tools):
            raise ValueError("unexpected launcher")
    return Bundle(path, version, plugins, runtime, tools)


def locations(home: Path, bundle: Bundle) -> dict[str, Path]:
    return {
        "codex": home / ".codex/plugins/cache" / MARKET / PLUGIN / bundle.version,
        "antigravity": home / ".gemini/config/plugins" / PLUGIN,
    }


def registered(home: Path, client: str, bundle: Bundle) -> bool:
    if client == "codex":
        config = tomllib.loads(read(home / ".codex/config.toml").decode("utf-8-sig"))
        source = config["marketplaces"][MARKET]["source"].removeprefix("\\\\?\\")
        return (
            config["plugins"][f"{PLUGIN}@{MARKET}"]["enabled"] is True
            and PLUGIN not in config.get("mcp_servers", {})
            and Path(source) == bundle.path
        )
    root = home / ".gemini/config"
    config = json.loads(read(root / "config.json"))
    try:
        direct = json.loads(read(root / "mcp_config.json"))
    except FileNotFoundError:
        direct = {}
    return (
        config["plugins"][PLUGIN]["enabled"] is True
        and PLUGIN not in direct.get("mcpServers", {})
    )


def installation(home: Path, bundle: Bundle) -> dict:
    clients = {}
    for client, root in locations(home, bundle).items():
        status = {"version": None, "registered": False, "files_match": False}
        clients[client] = status
        try:
            status["registered"] = registered(home, client, bundle)
            status["version"] = manifest_version(read(root / MANIFEST[client]))
            status["files_match"] = all(
                read(root / name) == data for name, data in bundle.plugins[client].items()
            )
        except INVALID:
            pass  # Never include client config, arbitrary paths or parser errors in reports.
    return clients


def installed(clients: dict) -> bool:
    return all(row["registered"] and row["files_match"] for row in clients.values())


# Only report client identity and path equality. Never return process command lines.
PROBE = r"""
$ErrorActionPreference = 'Stop'
$rows = Get-CimInstance -ClassName Win32_Process -Filter "Name='python.exe' AND CommandLine LIKE '%runtime%mcp%serve%'"
foreach ($row in $rows) {
    if ($row.CommandLine -notmatch '-I\s+-B\s+-S\s+-X\s+utf8\s+"?([^"]+\\runtime)"?\s+mcp\s+serve\s*$') { continue }
    $runtime = $Matches[1]
    if ([IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($runtime)) -ne $env:AW_PARENT) { continue }
    $parent = $row.ParentProcessId
    foreach ($hop in 1..5) {
        if (!$parent) { break }
        $p = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$parent" -Property Name,ParentProcessId
        if (!$p) { break }
        if ($p.Name -in 'codex.exe','Antigravity.exe') {
            $app = $p.Name.Split('.')[0].ToLowerInvariant()
            if ($runtime -eq $env:AW_RUNTIME) { "$app current" } else { "$app other" }
            break
        }
        $parent = $p.ParentProcessId
    }
}
"""


def processes(bundle: Bundle) -> list[str] | None:
    if sys.platform != "win32":
        return None
    try:
        exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        probe = subprocess.run(
            [str(exe), "-NoProfile", "-NonInteractive", "-Command", PROBE],
            env={**os.environ, "AW_PARENT": str(bundle.path.parent),
                 "AW_RUNTIME": str(bundle.path / "runtime")},
            capture_output=True, check=True, timeout=25,
        )
        return probe.stdout.decode("ascii").splitlines()
    except (OSError, KeyError, UnicodeError, subprocess.SubprocessError):
        return None


def report(home: Path, bundle: Bundle, repo: Path, probe: bool = False) -> dict:
    clients = installation(home, bundle)
    matches = bundle.matches_source(repo)
    ok = matches and installed(clients)
    if probe:
        rows = processes(bundle)
        for client, item in clients.items():
            current = (rows or []).count(client + " current")
            other = (rows or []).count(client + " other")
            state = "other_bundle" if other else "current" if current else "unknown"
            item["processes"] = {"state": state, "current": current, "other": other}
            ok = ok and state == "current"
    return {"ok": ok, "bundle": bundle.version, "matches_source": matches, "clients": clients}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--processes", action="store_true", help="Inspect Windows client processes")
    args = parser.parse_args()
    try:
        result = report(Path.home(), bundle_at(args.bundle), ROOT, args.processes)
    except INVALID:
        result = {"ok": False, "error": "Check bundle layout, launcher, versions and local paths."}
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
