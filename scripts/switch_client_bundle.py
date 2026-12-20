"""Preview, confirm or reverse a switch between two trusted local plugin bundles."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from agent_workshop.core.config import tomllib  # noqa: E402
from agent_workshop.core.locking import (  # noqa: E402
    FileLock, FileLockError, retry_windows_sharing_error,
)
from scripts import client_status as status  # noqa: E402


class Conflict(RuntimeError):
    """Only fixed, non-sensitive messages may be reported by the CLI."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(data: dict) -> str:
    return digest(json.dumps(data, sort_keys=True).encode())


def bundle_id(bundle: status.Bundle) -> str:
    return fingerprint({
        "path": str(bundle.path),
        "files": {
            group: {name: digest(data) for name, data in files.items()}
            for group, files in {"runtime": bundle.runtime, **bundle.plugins}.items()
        },
    })


def repoint(original: bytes, old: Path, new: Path) -> bytes:
    """Keep comments, BOM, unrelated configuration and Windows extended path prefixes."""
    config = tomllib.loads(original.decode("utf-8-sig"))
    market = config["marketplaces"][status.MARKET]
    if not market["source"].endswith(str(old)):
        raise Conflict("Unsupported marketplace path format.")
    market["source"] = market["source"][:-len(str(old))] + str(new)
    for before, after in [
        (str(old), str(new)),
        (json.dumps(str(old), ensure_ascii=False)[1:-1],
         json.dumps(str(new), ensure_ascii=False)[1:-1]),
    ]:
        if original.count(before.encode()) == 1:
            updated = original.replace(before.encode(), after.encode(), 1)
            if tomllib.loads(updated.decode("utf-8-sig")) == config:
                return updated
    raise Conflict("Cannot safely isolate the Codex marketplace path.")


@dataclass
class Plan:
    old: status.Bundle
    new: status.Bundle
    changes: dict[Path, tuple[bytes, bytes]]
    cache: Path
    create_cache: bool
    report: dict


def preview(home: Path, current: Path, target: Path, repo: Path, rollback: str | None) -> Plan:
    old, new = status.bundle_at(current), status.bundle_at(target)
    if old.tools != new.tools or old.version == new.version:
        raise Conflict("Use distinct versions and the same uv and Python launchers.")
    for bundle in (old, new):
        for profile in (home / ".codex", home / ".gemini"):
            if bundle.path.is_relative_to(profile) or profile.is_relative_to(bundle.path):
                raise Conflict("Bundle and client directories must be separate.")
        # Accept only the builder's exact serialization, including unique launcher keys.
        expected = status.launcher(bundle.path, *bundle.tools)
        encoded = (json.dumps(expected, indent=2, ensure_ascii=False) + "\n").encode()
        if any(bundle.plugins[k][name] != encoded for k, name in status.MCP.items()):
            raise Conflict("Unexpected launcher format.")
    if not status.installed(status.installation(home, old)):
        raise Conflict("Current registration or managed files changed. Preserve local edits.")
    if set(old.plugins["antigravity"]) != set(new.plugins["antigravity"]):
        raise Conflict("Antigravity file layout changed. Review migration manually.")
    old_id, new_id = bundle_id(old), bundle_id(new)
    if rollback is None:
        if not new.matches_source(repo):
            raise Conflict("Target differs from this checkout.")
    elif rollback != fingerprint({"from": new_id, "to": old_id, "home": str(home)}):
        raise Conflict("The saved rollback ID does not match this pair of bundles.")

    paths = status.locations(home, new)
    cache = paths["codex"]
    try:
        cache.lstat()
    except FileNotFoundError:
        create_cache = True
    else:
        create_cache = False
        if status.tree(cache) != new.plugins["codex"]:
            raise Conflict("Target Codex cache contains local changes.")
    changes = {}
    for name, before in old.plugins["antigravity"].items():
        after = new.plugins["antigravity"][name]
        if before != after:
            changes[paths["antigravity"] / name] = (before, after)
    config = home / ".codex/config.toml"
    original = status.read(config)
    changes[config] = (original, repoint(original, old.path, new.path))
    key = {"from": old_id, "to": new_id, "home": str(home)}
    report = {
        "from": old.version, "to": new.version,
        "codex_cache": "create" if create_cache else "reuse",
        "antigravity": sorted(
            file.relative_to(paths["antigravity"]).as_posix() for file in changes if file != config
        ),
        "plan_id": fingerprint({**key, "cache": create_cache, "config": digest(original),
                                "rollback": rollback}),
        "rollback_id": fingerprint(key),
    }
    return Plan(old, new, changes, cache, create_cache, report)


def replace(file: Path, before: bytes, after: bytes) -> None:
    status.checked(file)
    fd, name = tempfile.mkstemp(dir=file.parent, prefix=".workshop-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(after)
            handle.flush()
            os.fsync(handle.fileno())

        def swap():
            if status.read(file) != before:
                raise Conflict("A client file was edited during the switch.")
            os.replace(name, file)

        retry_windows_sharing_error(swap)
    finally:
        Path(name).unlink(missing_ok=True)


def prepare_cache(plan: Plan) -> None:
    cache = plan.cache
    if not plan.create_cache:
        return
    status.checked(cache.parent, directory=True)
    with tempfile.TemporaryDirectory(dir=cache.parent, prefix=".aw-") as directory:
        stage = Path(directory) / "plugin"
        for name, data in plan.new.plugins["codex"].items():
            file = stage / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        if status.tree(stage) != plan.new.plugins["codex"] or os.path.lexists(cache):
            raise Conflict("Codex cache changed during staging.")
        stage.rename(cache)


def apply(home: Path, current: Path, target: Path, repo: Path, rollback: str | None,
          confirm: str) -> dict:
    def confirmed() -> Plan:
        plan = preview(home, current, target, repo, rollback)
        if plan.report["plan_id"] != confirm:
            raise Conflict("Plan changed. Preview again.")
        return plan

    confirmed()  # Do not even create a lock for a stale or invalid approval.
    lock = status.checked(home / ".codex", directory=True) / ".agent-workshop-switch.lock"
    if os.path.lexists(lock):
        status.checked(lock)
    with FileLock(lock, timeout=5):
        plan = confirmed()
        prepare_cache(plan)
        # Keep both immutable Codex caches. The marketplace pointer changes last.
        written = []
        try:
            for file, (before, after) in plan.changes.items():
                replace(file, before, after)
                written.append((file, before, after))
            if (
                status.bundle_at(current) != plan.old or status.bundle_at(target) != plan.new
                or not status.installed(status.installation(home, plan.new))
            ):
                raise Conflict("Post-switch checks failed.")
        except BaseException as exc:
            incomplete = False
            for file, before, after in reversed(written):
                try:
                    replace(file, after, before)
                except (*status.INVALID, Conflict):
                    incomplete = True
            if incomplete:
                raise Conflict("Recovery incomplete. Review changed files before retrying.") from exc
            raise Conflict("Switch failed. Reverted this operation's file replacements.") from exc
        return plan.report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--rollback", metavar="SAVED_ROLLBACK_ID")
    parser.add_argument("--apply", metavar="PLAN_ID")
    args = parser.parse_args()
    params = (Path.home(), args.current, args.target, ROOT, args.rollback)
    try:
        if args.apply is None:
            result = {"status": "preview", **preview(*params).report}
        else:
            result = {"status": "applied", **apply(*params, args.apply)}
    except Conflict as exc:
        result = {"status": "blocked", "reason": str(exc)}
    except (*status.INVALID, FileLockError):
        result = {"status": "blocked", "reason": "Check the local bundles, profiles and lock."}
    print(json.dumps(result, indent=2))
    return 2 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    sys.exit(main())
