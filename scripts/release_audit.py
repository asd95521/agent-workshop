"""Audit the working tree, Git identities, and bundled templates before release."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))

from agent_workshop.core.config import tomllib  # noqa: E402
from agent_workshop.core.git_ops import run_git  # noqa: E402
from agent_workshop.core.secret_guard import (  # noqa: E402
    check_blocked_filename,
    redact_text,
    scan_path,
)

DEFAULT_DOMAINS = {"agent-workshop.local", "users.noreply.github.com"}
CACHE_DIRS = {"__pycache__", ".serena"}
VERSION_FILES = (
    "src/agent_workshop/__init__.py",
    "ui/studio/package.json",
    "ui/studio/package-lock.json",
    "ui/studio/src/main.js",
    "src/agent_workshop/mcp_server/ui/studio.html",
    "plugins/antigravity/plugin.json",
    "plugins/codex/.codex-plugin/plugin.json",
)
# esbuild renames App in the HTML, but preserves the name/version pair.
STUDIO_VERSION = (
    r"""["'`]Agent Workshop Studio["'`]\s*,\s*["']?version["']?\s*:\s*"""
    r"""(["'`])(?P<version>[^"'`\r\n]*)\1"""
)


def secret_guard(repo: Path) -> dict:
    report = scan_path(repo)
    return {
        "clean": report.clean,
        "scanned_files": report.scanned_files,
        "findings_count": len(report.findings),
        "findings": [
            {"path": redact_text(f.path), "line": f.line, "rule": f.rule, "message": f.message}
            for f in report.findings
        ],
        "errors": [redact_text(error) for error in report.errors],
    }


def is_git_repo(repo: Path) -> bool:
    probe = run_git(
        repo, ["rev-parse", "--git-dir"], env={**os.environ, "LC_ALL": "C"}, check=False
    )
    if probe.returncode == 0:
        return True
    if "not a git repository" in probe.stderr and not (repo / ".git").exists():
        return False
    raise ValueError(f"git rev-parse failed (exit {probe.returncode})")


def git_output(repo: Path, *args: str) -> bytes:
    result = run_git(repo, args, text=False, check=False)
    if result.returncode:
        # stderr can contain arbitrary repository-controlled text.
        raise ValueError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout


def git_history(repo: Path, allowed: set[str]) -> dict:
    log = git_output(
        repo, "log", "--all", "-z", "--no-notes", "--no-show-signature",
        "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%s",
    )
    records = log.rstrip(b"\0").split(b"\0") if log else []
    findings = []
    for record in records:
        fields = record.decode("utf-8", errors="replace").split("\x1f")
        if len(fields) != 6 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", fields[0]):
            raise ValueError("Malformed git log record")
        for role, email in (("author", fields[2]), ("committer", fields[4])):
            local, _, domain = email.partition("@")
            if not local or not re.fullmatch(r"[A-Za-z0-9.-]+", domain):
                reason = "malformed email"
            elif domain != domain.lower():
                reason = "domain is not lowercase"
            elif domain not in allowed:
                reason = "domain is not allowed"
            else:
                continue
            findings.append({"commit": fields[0][:12], "role": role, "reason": reason})
    return {
        "clean": not findings,
        "status": "checked" if records else "no_commits",
        "commits_checked": len(records),
        "findings": findings,
    }


def tracked_hygiene(repo: Path, in_git: bool) -> dict:
    violations = set()

    def check_file(path: Path) -> None:
        if (
            CACHE_DIRS.intersection(path.parts)
            or path.name.lower().endswith((".pyc", ".pyo"))
            or check_blocked_filename(path)
        ):
            violations.add(path.as_posix())

    if in_git:
        for name in git_output(repo, "ls-files", "-z").split(b"\0"):
            if name:
                check_file(Path(os.fsdecode(name)))

    def walk_error(exc: OSError) -> None:
        raise exc

    # The index also covers deleted tracked files. Walk for ignored files and empty caches.
    for directory, dirs, files in os.walk(repo, onerror=walk_error):
        base = Path(directory).relative_to(repo)
        violations.update((base / d).as_posix() for d in CACHE_DIRS.intersection(dirs))
        dirs[:] = [d for d in dirs if d != ".git" and d not in CACHE_DIRS]
        for name in files:
            check_file(base / name)
    return {"clean": not violations, "paths": sorted(redact_text(p) for p in violations)}


def package_data(repo: Path) -> dict:
    with (repo / "pyproject.toml").open("rb") as stream:
        config = tomllib.load(stream)
    try:
        patterns = config["tool"]["setuptools"]["package-data"]["agent_workshop"]
    except (KeyError, TypeError):
        raise ValueError("Missing tool.setuptools.package-data.agent_workshop") from None
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        raise ValueError("Expected an array of package-data globs for agent_workshop")

    package = repo / "src" / "agent_workshop"
    templates = set()
    for section in ("memory", "roles"):
        directory = package / section / "templates"
        files = {p.relative_to(package) for p in directory.rglob("*") if p.is_file()}
        if not files:
            raise ValueError(f"No files under {section}/templates")
        templates.update(files)
    ui_files = {p.relative_to(package) for p in (package / "mcp_server/ui").rglob("*")
                if p.is_file()}
    if not ui_files:
        raise ValueError("No files under mcp_server/ui")
    matched = set()
    for pattern in patterns:
        if Path(pattern).anchor or ".." in Path(pattern).parts:
            raise ValueError("Expected a package-relative glob")
        matched.update(Path(p) for p in glob.iglob(pattern, root_dir=package, recursive=True))
    missing = sorted(redact_text(p.as_posix()) for p in (templates | ui_files) - matched)
    return {"clean": not missing, "templates_checked": len(templates),
            "ui_files_checked": len(ui_files), "unmatched": missing}


def project_version(repo: Path) -> str:
    with (repo / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream).get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError("Missing or invalid project.version in pyproject.toml")
    return version


def file_versions(path: Path) -> list[tuple[str, object]]:
    """Extract version literals without importing or executing code from --repo."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        versions = [("version", data.get("version"))]
        if path.name == "package-lock.json":
            packages = data.get("packages")
            root = packages.get("") if isinstance(packages, dict) else None
            root_version = root.get("version") if isinstance(root, dict) else None
            versions.append(('packages[""].version', root_version))
        return versions
    if path.name == "__init__.py":
        pattern = r"""(?m)^__version__\s*=\s*(["'])(?P<version>[^"'\r\n]*)\1\s*(?:#.*)?$"""
        field = "__version__"
    else:
        pattern = STUDIO_VERSION
        if path.suffix == ".js":
            pattern = r"""\bApp\s*\(\s*\{\s*["']?name["']?\s*:\s*""" + pattern
        field = "Agent Workshop Studio"
    matches = [(field, m["version"]) for m in re.finditer(pattern, text)]
    return matches or [(field, None)]


def version_consistency(repo: Path) -> dict:
    checked = []
    mismatches = []
    expected = None
    try:
        expected = project_version(repo)
    except (OSError, ValueError):
        mismatches.append({"path": "pyproject.toml", "field": "project.version",
                           "reason": "missing or invalid project version"})
    else:
        # Reduced packaging fixtures may omit clients. Require all files in a checkout.
        full_repo = repo.resolve() == ROOT or (repo / "scripts/release_audit.py").is_file()
        for name in VERSION_FILES:
            path = repo / name
            if not full_repo and not path.exists():
                continue
            checked.append(name)
            try:
                versions = file_versions(path)
            except (OSError, ValueError):
                mismatches.append({"path": name, "reason": "missing, unreadable or invalid file"})
                continue
            for field, actual in versions:
                if actual != expected:
                    mismatches.append({
                        "path": name, "field": field,
                        "actual": redact_text(actual) if isinstance(actual, str) else None,
                    })
    return {
        "clean": not mismatches,
        "expected_version": redact_text(expected) if expected is not None else None,
        "checked_files": checked,
        "mismatches": mismatches,
    }


def run_check(check, *args) -> dict:
    try:
        return check(*args)
    except (OSError, ValueError) as exc:
        return {"clean": False, "errors": [redact_text(str(exc))]}


def audit(repo: Path, allowed: set[str]) -> dict:
    checks = {"secret_guard": run_check(secret_guard, repo)}
    try:
        in_git = is_git_repo(repo)
    except (OSError, ValueError) as exc:
        for name in ("git_history_sanitization", "tracked_hygiene"):
            checks[name] = {"clean": False, "errors": [redact_text(str(exc))]}
    else:
        checks["git_history_sanitization"] = (
            run_check(git_history, repo, allowed) if in_git else {"clean": True, "status": "non_git"}
        )
        checks["tracked_hygiene"] = run_check(tracked_hygiene, repo, in_git)
    checks["package_data"] = run_check(package_data, repo)
    checks["version_consistency"] = run_check(version_consistency, repo)
    return {
        "clean": all(check["clean"] for check in checks.values()),
        "repo": redact_text(str(repo)),
        "checks": checks,
        "errors": [
            f"{name}: {error}" for name, check in checks.items() for error in check.get("errors", [])
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--allowed-email-domain", action="append", metavar="DOMAIN",
        help="Allowed Git email domain (repeat to replace the defaults)",
    )
    args = parser.parse_args()
    allowed = {d.lower() for d in args.allowed_email_domain or DEFAULT_DOMAINS}
    report = audit(args.repo.resolve(), allowed)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for name, check in report["checks"].items():
            status = "PASS" if check["clean"] else "FAIL"
            detail = check.get("status", "")
            print(f"{name}: {status} {detail}".rstrip())
            if name == "version_consistency":
                for issue in check.get("mismatches", []):
                    detail = issue.get("reason")
                    if not detail:
                        detail = (f"{issue['field']} expected {check['expected_version']}, "
                                  f"got {issue['actual']}")
                    print(f"  {issue['path']}: {detail}")
            if name == "git_history_sanitization":
                for issue in check.get("findings", []):
                    print(f"  {issue['commit']} {issue['role']}: {issue['reason']}")
        for error in report["errors"]:
            print(error)
    return 0 if report["clean"] else 2


if __name__ == "__main__":
    sys.exit(main())
