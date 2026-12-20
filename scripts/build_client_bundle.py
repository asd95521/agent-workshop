"""Build an offline Codex and Antigravity bundle without installing either plugin."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from agent_workshop.core.secret_guard import redact_text, scan_path, scan_text  # noqa: E402
from scripts.release_audit import file_versions, project_version  # noqa: E402

MARKETPLACE = {
    "name": "agent-workshop-uv",
    "interface": {"displayName": "Agent Workshop (uv)"},
    "plugins": [{
        "name": "agent-workshop",
        "source": {"source": "local", "path": "./plugins/codex"},
        "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
        "category": "Productivity",
    }],
}
ENTRYPOINT = "from agent_workshop.cli import main\n\nraise SystemExit(main())\n"
IGNORE_CACHE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")


def write_config(path: Path, data: dict) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if not scan_text(text).clean:
        raise ValueError("secret_guard rejected generated configuration")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def copy_dependencies(source: Path, runtime: Path) -> None:
    # Accept a prepared runtime, never reuse its launcher or its copy of Agent Workshop.
    for entry in sorted(source.iterdir()):
        module = entry.name.split(".", 1)[0]
        if module.lower() in {"agent_workshop", "__main__", "__pycache__"}:
            continue
        if entry.is_dir() and entry.name.isidentifier():
            shutil.copytree(entry, runtime / entry.name, ignore=IGNORE_CACHE)
        elif entry.is_file() and module.isidentifier() and entry.suffix in {".py", ".pyd", ".so"}:
            shutil.copyfile(entry, runtime / entry.name)


def launcher(output: Path, uv_bin: str, python_bin: str) -> dict:
    server = {
        "command": uv_bin,
        "args": [
            "run", "--quiet", "--no-config", "--offline", "--no-project", "--managed-python",
            "--no-python-downloads", "--python", python_bin, "python", "-I", "-B",
            "-S", "-X", "utf8", str(output / "runtime"), "mcp", "serve",
        ],
    }
    return {"mcpServers": {"agent-workshop": server}}


def stage_bundle(stage: Path, repo: Path, output: Path, args: argparse.Namespace) -> str:
    version = project_version(repo)
    runtime = stage / "runtime"
    shutil.copyfile(repo / "LICENSE", stage / "LICENSE")
    shutil.copytree(repo / "src/agent_workshop", runtime / "agent_workshop", ignore=IGNORE_CACHE)
    (runtime / "__main__.py").write_text(ENTRYPOINT, encoding="utf-8", newline="\n")
    if file_versions(runtime / "agent_workshop/__init__.py") != [("__version__", version)]:
        raise ValueError("agent_workshop.__version__ differs from project.version")

    config = launcher(output, args.uv_bin, args.python_bin)
    write_config(stage / ".agents/plugins/marketplace.json", MARKETPLACE)
    for client, manifest, mcp in (
        ("codex", ".codex-plugin/plugin.json", ".mcp.json"),
        ("antigravity", "plugin.json", "mcp_config.json"),
    ):
        plugin = stage / "plugins" / client
        (plugin / manifest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / "plugins" / client / manifest, plugin / manifest)
        if file_versions(plugin / manifest) != [("version", version)]:
            raise ValueError(f"{client}/{manifest} differs from project.version")
        write_config(plugin / mcp, config)
        shutil.copytree(repo / "skills", plugin / "skills", ignore=IGNORE_CACHE)
    for name in ("README.md", "rules/AGENTS.md"):
        path = Path("plugins/antigravity") / name
        (stage / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / path, stage / path)

    if args.deps_from is not None:
        copy_dependencies(args.deps_from, runtime)
    # Scan exactly what will be published, including usually ignored directories in skills.
    report = scan_path(stage, skip_dirs=())
    if not report.clean:
        rule = report.findings[0].rule if report.findings else "scan error"
        raise ValueError(f"secret_guard rejected bundle contents ({rule})")
    return version


def build(args: argparse.Namespace) -> dict:
    output = args.output.expanduser().resolve()
    for name in (".codex", ".gemini"):
        if output.is_relative_to((Path.home() / name).resolve()):
            raise ValueError("Refusing to write into a client configuration directory")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("Output must be a new or empty directory")
    with TemporaryDirectory(prefix="agent-workshop-bundle-") as temp:
        stage = Path(temp)
        version = stage_bundle(stage, args.repo.resolve(), output, args)
        if not args.dry_run:
            shutil.copytree(stage, output, dirs_exist_ok=True)
    return {"clean": True, "version": version, "output": str(output), "dry_run": args.dry_run}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--uv-bin", default="uv")
    parser.add_argument("--python-bin", default=sys.executable)
    parser.add_argument("--deps-from", type=Path, help="Prepared offline dependency runtime")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        result = build(args)
    except (OSError, ValueError, shutil.Error) as exc:
        result = {"clean": False, "error": redact_text(str(exc))}
    if args.json:
        print(json.dumps(result, indent=2))
    elif result["clean"]:
        action = "Validated" if args.dry_run else "Built"
        print(f"{action} Agent Workshop {result['version']} at {result['output']}")
    else:
        print(result["error"], file=sys.stderr)
    return 0 if result["clean"] else 2


if __name__ == "__main__":
    sys.exit(main())
