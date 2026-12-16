"""Unified CLI entrypoint for agent-workshop."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from agent_workshop import __version__
from agent_workshop.collab.adapters import AdapterError, list_adapters
from agent_workshop.collab.engine import (
    CollabError,
    TaskNotFoundError,
    apply_task,
    check_task,
    cleanup_task,
    get_task_status,
    list_tasks,
    resume_task,
    start_task,
)
from agent_workshop.collab.policy import PolicyError
from agent_workshop.core.config import ALLOWED_SANDBOXES, AppConfig, ConfigError, load_config
from agent_workshop.core.git_ops import GitError
from agent_workshop.core.locking import FileLockError
from agent_workshop.core.paths import PathSecurityError
from agent_workshop.core.secret_guard import scan_path
from agent_workshop.jobs.cli_cmd import register_inbox_subcommands, register_job_subcommands
from agent_workshop.memory import MemoryError
from agent_workshop.memory.collectors import collect_daily_memory, list_collectors
from agent_workshop.memory.init_cmd import init_memory_store
from agent_workshop.memory.lint import lint_memory
from agent_workshop.memory.router import route_memory
from agent_workshop.memory.sync import SyncBlockedError, sync_memory, verify_sync_manifest
from agent_workshop.roles.cli_cmd import register_role_subcommands, register_team_subcommands


def _add_guard_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "target",
        nargs="?",
        default=".",
        help="File or directory path to scan (default: current directory).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional path to a TOML configuration file.",
    )


def _add_runtime_config_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional path to a TOML configuration file.",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Override runtime state directory.",
    )


def _add_collab_common_arguments(parser: argparse.ArgumentParser) -> None:
    _add_runtime_config_arguments(parser)
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )


def _add_memory_arguments(parser: argparse.ArgumentParser, *, with_root: bool = True) -> None:
    if with_root:
        parser.add_argument("--root", type=Path, help="Memory store directory.")
    parser.add_argument("--config", type=Path, help="Optional TOML configuration file.")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")


def _read_prompt_arg(prompt: str | None, prompt_file: str | None) -> str:
    if prompt is not None and prompt_file is not None:
        raise CollabError("Specify either --prompt or --prompt-file, not both.")
    if prompt is not None:
        text = prompt
    elif prompt_file is not None:
        if prompt_file == "-":
            text = sys.stdin.read()
        else:
            try:
                text = Path(prompt_file).read_text(encoding="utf-8")
            except OSError as exc:
                raise CollabError(f"Failed to read --prompt-file {prompt_file}: {exc}") from exc
    else:
        raise CollabError("One of --prompt or --prompt-file is required.")
    if not text.strip():
        raise CollabError("Prompt must not be empty.")
    return text


def _load_collab_config(args: argparse.Namespace, *, project_root: Path | None = None) -> AppConfig:
    overrides: dict[str, Any] = {}
    if getattr(args, "state_dir", None) is not None:
        overrides["state_dir"] = str(args.state_dir)
    cfg = load_config(
        project_root=project_root or Path.cwd(),
        config_path=getattr(args, "config", None),
        overrides=overrides or None,
    )
    if not cfg.modules.collab:
        raise CollabError("Module 'collab' is disabled in configuration.")
    return cfg


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _emit_command_error(args: argparse.Namespace, message: str) -> None:
    if args.json_output:
        _emit_json({"error": message})
    else:
        print(f"[agent-workshop] error: {message}", file=sys.stderr)


def _print_warnings(warnings: Sequence[str]) -> None:
    for warning in warnings:
        print(f"WARNING: {warning}", file=sys.stderr)


def _run_collab_with_errors(
    args: argparse.Namespace,
    fn: Callable[[], int],
) -> int:
    try:
        return fn()
    except (
        CollabError,
        TaskNotFoundError,
        PolicyError,
        AdapterError,
        GitError,
        PathSecurityError,
        ConfigError,
        FileLockError,
        OSError,
    ) as exc:
        _emit_command_error(args, str(exc))
        return 1


def _run_guard(args: argparse.Namespace) -> int:
    target = Path(args.target)
    project_root = target if target.is_dir() else target.parent
    try:
        cfg = load_config(project_root=project_root, config_path=args.config)
    except ConfigError as exc:
        if args.json_output:
            _emit_json({"clean": False, "errors": [str(exc)]})
        else:
            print(f"[agent-workshop] config error: {exc}", file=sys.stderr)
        return 1
    if args.command == "memory" and not cfg.modules.memory:
        _emit_command_error(args, "Module 'memory' is disabled in configuration.")
        return 1

    report = scan_path(
        target,
        extra_patterns=(*cfg.secret_guard.extra_patterns, *getattr(args, "extra_pattern", ())),
        extra_blocked_filenames=cfg.secret_guard.extra_blocked_filenames,
        ignore_paths=cfg.secret_guard.ignore_paths,
    )

    if args.json_output:
        _emit_json(report.to_dict())
    else:
        if report.clean:
            print(f"OK: scanned {report.scanned_files} file(s), no secrets found.")
        else:
            for finding in report.findings:
                loc = f"{finding.path}:{finding.line}" if finding.line else finding.path
                print(
                    f"[{finding.severity.upper()}] {loc} ({finding.rule}): {finding.message}",
                    file=sys.stderr,
                )
            for err in report.errors:
                print(f"[ERROR] {err}", file=sys.stderr)

    return 0 if report.clean else 2


def _run_memory(args: argparse.Namespace) -> int:
    try:
        return args.memory_handler(args)
    except (MemoryError, ConfigError, PathSecurityError, FileLockError, OSError, UnicodeError) as exc:
        _emit_command_error(args, str(exc))
        return 2 if isinstance(exc, SyncBlockedError) else 1


def _load_memory_config(args: argparse.Namespace) -> AppConfig:
    root = getattr(args, "root", None)
    cfg = load_config(
        project_root=root.expanduser() if root is not None else Path.cwd(),
        config_path=args.config,
    )
    if not cfg.modules.memory:
        raise MemoryError("Module 'memory' is disabled in configuration.")
    return cfg


def _memory_root(args: argparse.Namespace, cfg: AppConfig) -> Path:
    root = args.root or cfg.memory.root
    if root is None:
        raise MemoryError("Specify --root or set memory.root in the configuration.")
    return root


def _run_memory_init(args: argparse.Namespace) -> int:
    cfg = _load_memory_config(args)
    payload = init_memory_store(
        root=_memory_root(args, cfg),
        lang=args.lang,
        link_entry=args.link_entry,
        dry_run=args.dry_run,
        force=args.force,
    )
    if args.json_output:
        _emit_json(payload)
    else:
        action = "Would initialize" if args.dry_run else "Initialized"
        print(f"{action} memory store at {payload['memory_root']}.")
        for path in payload["written_files"]:
            print(f"  {path}")
        _print_warnings(payload["warnings"])
    return 0


def _run_memory_route(args: argparse.Namespace) -> int:
    cfg = _load_memory_config(args)
    payload = route_memory(
        memory_root=_memory_root(args, cfg),
        project_path=args.project,
        query=args.query,
        max_cards=args.max_cards,
    )
    if args.json_output:
        _emit_json(payload)
    else:
        if payload["index_excerpt"]:
            print(payload["index_excerpt"])
        for card in payload["matched_cards"]:
            print(f"{card['title']} ({card['rel_path']})")
        print(payload["ground_truth_reminder"])
    return 0


def _run_memory_lint(args: argparse.Namespace) -> int:
    cfg = _load_memory_config(args)
    report = lint_memory(
        memory_root=_memory_root(args, cfg),
        max_index_lines=cfg.memory.max_index_lines,
        max_card_lines=cfg.memory.max_card_lines,
        max_file_bytes=cfg.memory.max_file_bytes,
        strict=args.strict,
    )
    if args.json_output:
        _emit_json(report.to_dict())
    elif report.clean:
        print(f"OK: checked {report.checked_files} memory file(s).")
    else:
        for issue in (
            report.broken_links
            + report.oversized_files
            + report.schema_errors
            + report.boundary_errors
        ):
            location = f"{issue.path}:{issue.line}" if issue.line is not None else issue.path
            print(f"{location} ({issue.code}) {issue.message}", file=sys.stderr)
    return 0 if report.clean else 2


def _run_memory_collect(args: argparse.Namespace) -> int:
    cfg = _load_memory_config(args)
    payload = collect_daily_memory(
        memory_root=_memory_root(args, cfg),
        source=args.source,
        collector_name=args.collector,
        date_str=args.date,
        mode=args.mode,
        dry_run=args.dry_run,
        extra_patterns=cfg.secret_guard.extra_patterns,
    )
    if args.json_output:
        _emit_json(payload)
    else:
        action = "Would add" if args.dry_run else "Added"
        print(
            f"{action} {payload['added_turns']} turn(s) to {payload['daily_file']} "
            f"({payload['skipped_duplicates']} duplicate, {payload['blocked_turns']} blocked)."
        )
    return 0


def _run_memory_sync(args: argparse.Namespace) -> int:
    cfg = _load_memory_config(args)
    if args.verify_only:
        payload = verify_sync_manifest(args.target)
        if args.json_output:
            _emit_json(payload)
        elif payload["valid"]:
            print(f"Verified {payload['checked']} file(s) against the sync manifest.")
        else:
            for path in payload["missing"]:
                print(f"Missing {path}", file=sys.stderr)
            for path in payload["mismatched"]:
                print(f"Changed {path}", file=sys.stderr)
            for error in payload["errors"]:
                print(error, file=sys.stderr)
        return 0 if payload["valid"] else 2

    payload = sync_memory(
        source_dir=args.source,
        target_dir=args.target,
        sources_conf=args.sources_conf,
        allow_patterns=args.allow_path,
        allow_delete=args.allow_delete,
        dry_run=args.dry_run,
        extra_patterns=cfg.secret_guard.extra_patterns,
        extra_blocked_filenames=cfg.secret_guard.extra_blocked_filenames,
    )
    if args.json_output:
        _emit_json(payload)
    else:
        action = "Would copy" if args.dry_run else "Copied"
        deletion = "to delete" if args.dry_run else "deleted"
        print(
            f"{action} {payload['copied_files']} file(s) to {payload['target_dir']} "
            f"({payload['skipped_unchanged']} unchanged, {payload['deleted_files']} {deletion})."
        )
    return 0


def _print_run_payload(payload: dict[str, Any]) -> None:
    run = payload["run"]
    print(f"task_id:      {payload['task_id']}")
    print(f"status:       {payload['status']}")
    print(f"backend/mode: {payload['backend']} / {payload['mode']} (sandbox={payload['sandbox']})")
    print(f"model/effort: {payload.get('model') or '<default>'} / {payload.get('effort') or '<default>'}")
    if payload.get("worktree_path"):
        print(f"worktree:     {payload['worktree_path']} (branch={payload.get('branch')})")
    else:
        print(f"worker_cwd:   {payload['worker_cwd']}")
    print(f"session_id:   {payload.get('session_id') or '<none>'}")
    print(f"exit_code:    {run['exit_code']} (elapsed={run['elapsed_sec']}s)")
    if run.get("usage"):
        print(f"usage:        {json.dumps(run['usage'], ensure_ascii=False)}")
    print(f"last_message: {run['last_message_path']}")


def _run_collab_start(args: argparse.Namespace) -> int:
    def _exec() -> int:
        repo_path = Path(args.repo).expanduser().resolve()
        cfg = _load_collab_config(args, project_root=repo_path if repo_path.is_dir() else None)
        prompt = _read_prompt_arg(args.prompt, args.prompt_file)
        payload = start_task(
            config=cfg,
            repo=repo_path,
            prompt=prompt,
            role=args.role,
            allow_paths=args.allow_path,
            backend=args.backend,
            sandbox=args.sandbox,
            model=args.model,
            effort=args.effort,
            name=args.name,
            task_id=args.task_id,
            base_ref=args.base_ref,
            allow_in_place=args.allow_in_place,
            timeout_sec=args.timeout,
            extra_args=args.extra_arg,
            keep_all_proxy=args.keep_all_proxy,
        )
        _print_warnings(payload.get("warnings", []))
        if args.json_output:
            _emit_json(payload)
        else:
            _print_run_payload(payload)
        return int(payload["run"]["exit_code"])

    return _run_collab_with_errors(args, _exec)


def _run_collab_resume(args: argparse.Namespace) -> int:
    def _exec() -> int:
        cfg = _load_collab_config(args)
        prompt = _read_prompt_arg(args.prompt, args.prompt_file)
        payload = resume_task(
            config=cfg,
            task_id=args.task_id,
            prompt=prompt,
            model=args.model,
            effort=args.effort,
            timeout_sec=args.timeout,
            extra_args=args.extra_arg,
            keep_all_proxy=args.keep_all_proxy,
        )
        if args.json_output:
            _emit_json(payload)
        else:
            _print_run_payload(payload)
        return int(payload["run"]["exit_code"])

    return _run_collab_with_errors(args, _exec)


def _run_collab_check(args: argparse.Namespace) -> int:
    def _exec() -> int:
        cfg = _load_collab_config(args)
        payload = check_task(
            config=cfg,
            task_id=args.task_id,
            stat_only=args.stat_only,
        )
        if args.json_output:
            _emit_json(payload)
        else:
            print(f"=== TASK CHECK: {payload['task_id']} ===")
            print(f"status:     {payload['status']}")
            print(f"backend:    {payload['backend']} (mode={payload['mode']})")
            if payload.get("branch"):
                base_short = str(payload.get("base_commit") or "")[:8]
                print(f"branch:     {payload['branch']} (base={base_short})")
            if payload.get("worktree_path"):
                print(f"worktree:   {payload['worktree_path']}")
            print(f"session_id: {payload.get('session_id') or '<none>'}")
            if payload.get("allowed_paths"):
                print(f"allow_path: {', '.join(payload['allowed_paths'])}")

            print("\n--- Changed Files ---")
            if payload["changed_files"]:
                for item in payload["changed_files"]:
                    print(f"  {item}")
            else:
                print("  (none)")

            if payload["policy_violations"]:
                print("\n[POLICY VIOLATION]")
                for item in payload["policy_violations"]:
                    print(f"  {item}")

            if payload["scope_violations"]:
                print("\n[SCOPE VIOLATION] Changed files outside --allow-path:")
                for item in payload["scope_violations"]:
                    print(f"  {item}")

            print("\n--- Diff Stat ---")
            print(payload.get("diff_stat") or "(empty)")

            if not args.stat_only and payload.get("patch") is not None:
                print("\n--- Full Diff ---")
                patch_text = str(payload["patch"]).rstrip("\n")
                print(patch_text if patch_text else "(empty)")

            print("\n--- Worker Last Message ---")
            print(payload.get("last_message") or "(empty)")

        if args.strict_scope and not payload["passed_checks"]:
            return 2
        return 0

    return _run_collab_with_errors(args, _exec)


def _run_collab_apply(args: argparse.Namespace) -> int:
    def _exec() -> int:
        cfg = _load_collab_config(args)
        payload = apply_task(
            config=cfg,
            task_id=args.task_id,
            dry_run=args.dry_run,
            force_out_of_scope=args.force_out_of_scope,
        )
        _print_warnings(payload.get("warnings", []))
        if args.json_output:
            _emit_json(payload)
        else:
            print(payload["message"])
            if payload.get("diff_stat"):
                print(payload["diff_stat"])
        return 0

    return _run_collab_with_errors(args, _exec)


def _run_collab_cleanup(args: argparse.Namespace) -> int:
    def _exec() -> int:
        cfg = _load_collab_config(args)
        payload = cleanup_task(
            config=cfg,
            task_id=args.task_id,
            force=args.force,
            purge=args.purge,
        )
        _print_warnings(payload.get("warnings", []))
        if args.json_output:
            _emit_json(payload)
        else:
            if payload["purged"]:
                print(f"Purged task {args.task_id!r}.")
            else:
                print(
                    f"Cleaned up task {args.task_id!r} "
                    f"(metadata retained at {payload['retained_meta_path']})."
                )
        return 0

    return _run_collab_with_errors(args, _exec)


def _run_collab_list(args: argparse.Namespace) -> int:
    def _exec() -> int:
        cfg = _load_collab_config(args)
        items = list_tasks(config=cfg)
        if args.json_output:
            _emit_json({"tasks": items})
        elif not items:
            print("No tasks recorded.")
        else:
            header = f"{'TASK_ID':<28} {'STATUS':<11} {'BACKEND':<8} {'MODE':<16} {'UPDATED_AT'}"
            print(header)
            print("-" * len(header))
            for item in items:
                print(
                    f"{str(item.get('task_id', '')):<28} "
                    f"{str(item.get('status', '')):<11} "
                    f"{str(item.get('backend', '')):<8} "
                    f"{str(item.get('mode', '')):<16} "
                    f"{item.get('updated_at', '')}"
                )
        return 0

    return _run_collab_with_errors(args, _exec)


def _run_collab_status(args: argparse.Namespace) -> int:
    def _exec() -> int:
        cfg = _load_collab_config(args)
        meta = get_task_status(config=cfg, task_id=args.task_id)
        if args.json_output:
            _emit_json(meta)
        else:
            print(f"task_id:    {meta['task_id']}")
            print(f"status:     {meta['status']}")
            print(f"backend:    {meta['backend']}")
            print(f"model:      {meta.get('model') or '<default>'} (effort={meta.get('effort') or '<default>'})")
            print(f"mode:       {meta['mode']} (sandbox={meta['sandbox']})")
            print(f"worker_cwd: {meta['worker_cwd']}")
            if meta.get("branch"):
                print(f"branch:     {meta['branch']} (base={str(meta.get('base_commit', ''))[:8]})")
            print(f"session_id: {meta.get('session_id') or '<none>'}")
            print(f"runs:       {len(meta.get('runs', []))}")
            if meta.get("runs"):
                last_run = meta["runs"][-1]
                print(
                    f"last_run:   #{last_run['index']} {last_run['action']} "
                    f"exit={last_run['exit_code']} elapsed={last_run['elapsed_sec']}s"
                )
                print(f"last_msg:   {last_run['last_message_path']}")
        return 0

    return _run_collab_with_errors(args, _exec)


def _run_mcp_serve(args: argparse.Namespace) -> int:
    from agent_workshop.mcp_server import AgentWorkshopMCPServer

    AgentWorkshopMCPServer(config_path=args.config, state_dir=args.state_dir).serve_stdio(
        sys.stdin, sys.stdout
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-workshop",
        description="Agent Workshop: manage specialists, review Git changes and inspect scheduled reports.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command")

    # guard
    guard_parser = subparsers.add_parser(
        "guard",
        help="Scan a file or directory for secrets and blocked credential files.",
    )
    _add_guard_arguments(guard_parser)
    guard_parser.set_defaults(handler=_run_guard)

    # memory
    memory_parser = subparsers.add_parser(
        "memory",
        help="Layered cross-agent memory commands.",
    )
    memory_sub = memory_parser.add_subparsers(dest="memory_command")
    p_init = memory_sub.add_parser("init", help="Initialize a layered memory store.")
    _add_memory_arguments(p_init)
    p_init.add_argument("--lang", choices=("en", "zh"), default="en")
    p_init.add_argument("--link-entry", type=Path)
    p_init.add_argument("--dry-run", action="store_true")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(handler=_run_memory, memory_handler=_run_memory_init)

    p_route = memory_sub.add_parser("route", help="Find relevant memory cards.")
    _add_memory_arguments(p_route)
    p_route.add_argument("--project")
    p_route.add_argument("--query")
    p_route.add_argument("--max-cards", type=int, default=2)
    p_route.set_defaults(handler=_run_memory, memory_handler=_run_memory_route)

    p_lint = memory_sub.add_parser("lint", help="Check memory store integrity and limits.")
    _add_memory_arguments(p_lint)
    p_lint.add_argument("--strict", action="store_true")
    p_lint.set_defaults(handler=_run_memory, memory_handler=_run_memory_lint)

    memory_guard_parser = memory_sub.add_parser(
        "guard",
        help="Alias for `agent-workshop guard`.",
    )
    _add_guard_arguments(memory_guard_parser)
    memory_guard_parser.add_argument("--extra-pattern", action="append", default=[])
    memory_guard_parser.set_defaults(handler=_run_guard)

    p_collect = memory_sub.add_parser("collect", help="Collect dialogue turns from session logs.")
    _add_memory_arguments(p_collect)
    p_collect.add_argument("--source", type=Path, required=True)
    p_collect.add_argument("--collector", choices=list_collectors(), default="codex")
    p_collect.add_argument("--date", help="Daily file date in YYYY-MM-DD format (default: today UTC).")
    p_collect.add_argument("--mode", choices=("redact", "block"), default="redact")
    p_collect.add_argument("--dry-run", action="store_true")
    p_collect.set_defaults(handler=_run_memory, memory_handler=_run_memory_collect)

    p_sync = memory_sub.add_parser("sync", help="Synchronize allowlisted memory files.")
    _add_memory_arguments(p_sync, with_root=False)
    p_sync.add_argument("--source", type=Path, required=True)
    p_sync.add_argument("--target", type=Path, required=True)
    p_sync.add_argument("--sources-conf", type=Path)
    p_sync.add_argument("--allow-path", action="append", default=[], help="Allowed path or glob.")
    p_sync.add_argument("--allow-delete", action="store_true", help="Remove extra target files.")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--verify-only", action="store_true", help="Verify the target manifest.")
    p_sync.set_defaults(handler=_run_memory, memory_handler=_run_memory_sync)

    # collab
    collab_parser = subparsers.add_parser(
        "collab",
        help="Worktree-isolated, allowlist-scoped multi-agent delegation.",
    )
    collab_sub = collab_parser.add_subparsers(dest="collab_command")

    p_start = collab_sub.add_parser("start", help="Start a new delegated task.")
    p_start.add_argument("--repo", "--cwd", dest="repo", default=".", help="Target repository or directory.")
    p_start.add_argument("--task-id", help="Explicit path-safe task ID.")
    p_start.add_argument("--name", help="Optional short slug for auto-generated task ID.")
    p_start.add_argument(
        "--backend",
        choices=list_adapters(),
        default=None,
        help="Worker CLI backend adapter.",
    )
    p_start.add_argument(
        "--sandbox",
        choices=sorted(ALLOWED_SANDBOXES),
        default=None,
        help="Sandbox mode (workspace-write or read-only).",
    )
    p_start.add_argument("-m", "--model", default=None, help="Worker model override.")
    p_start.add_argument("--effort", default=None, help="Reasoning effort override.")
    p_start.add_argument("--base-ref", default="HEAD", help="Git ref for worktree base.")
    p_start.add_argument(
        "--allow-path",
        action="append",
        default=[],
        help="Repository-relative path or glob permitted for edits (repeatable).",
    )
    p_start.add_argument(
        "--allow-in-place",
        action="store_true",
        help="Permit workspace-write directly without a worktree (for non-Git dirs).",
    )
    p_start.add_argument("--prompt", default=None, help="Task prompt text.")
    p_start.add_argument("--prompt-file", default=None, help="Read prompt from file ('-' for stdin).")
    p_start.add_argument("--role", default=None, help="Inject the named role contract into the task prompt.")
    p_start.add_argument("--timeout", type=int, default=None, help="Worker timeout in seconds.")
    p_start.add_argument(
        "--extra-arg",
        action="append",
        default=[],
        help="Additional safe CLI argument passed to the backend (repeatable).",
    )
    p_start.add_argument(
        "--keep-all-proxy",
        action="store_true",
        help="Do not unset SOCKS all_proxy/ALL_PROXY.",
    )
    _add_collab_common_arguments(p_start)
    p_start.set_defaults(handler=_run_collab_start)

    p_resume = collab_sub.add_parser("resume", help="Resume an existing delegated task.")
    p_resume.add_argument("task_id", help="Task ID to resume.")
    p_resume.add_argument("--prompt", default=None, help="Follow-up prompt text.")
    p_resume.add_argument("--prompt-file", default=None, help="Read follow-up prompt from file.")
    p_resume.add_argument("-m", "--model", default=None, help="Optional model override.")
    p_resume.add_argument("--effort", default=None, help="Optional reasoning effort override.")
    p_resume.add_argument("--timeout", type=int, default=None, help="Worker timeout in seconds.")
    p_resume.add_argument(
        "--extra-arg",
        action="append",
        default=[],
        help="Additional safe CLI argument passed to the backend (repeatable).",
    )
    p_resume.add_argument(
        "--keep-all-proxy",
        action="store_true",
        help="Do not unset SOCKS all_proxy/ALL_PROXY.",
    )
    _add_collab_common_arguments(p_resume)
    p_resume.set_defaults(handler=_run_collab_resume)

    p_check = collab_sub.add_parser(
        "check", aliases=["review"], help="Check the Git diff, allowed paths and worker commits locally."
    )
    p_check.add_argument("task_id", help="Task ID to check.")
    p_check.add_argument("--stat-only", action="store_true", help="Omit full patch text.")
    p_check.add_argument(
        "--strict-scope",
        action="store_true",
        help="Exit with code 2 when scope or policy violations are detected.",
    )
    _add_collab_common_arguments(p_check)
    p_check.set_defaults(handler=_run_collab_check)

    p_apply = collab_sub.add_parser("apply", help="Apply reviewed worktree patch unstaged.")
    p_apply.add_argument("task_id", help="Task ID to apply.")
    p_apply.add_argument("--dry-run", action="store_true", help="Validate patch without modifying working tree.")
    p_apply.add_argument(
        "--force-out-of-scope",
        action="store_true",
        help="Allow applying patches that touch files outside --allow-path.",
    )
    _add_collab_common_arguments(p_apply)
    p_apply.set_defaults(handler=_run_collab_apply)

    p_cleanup = collab_sub.add_parser("cleanup", help="Remove temporary worktree and branch.")
    p_cleanup.add_argument("task_id", help="Task ID to clean up.")
    p_cleanup.add_argument("--force", action="store_true", help="Discard unapplied changes.")
    p_cleanup.add_argument("--purge", action="store_true", help="Delete task metadata and logs.")
    _add_collab_common_arguments(p_cleanup)
    p_cleanup.set_defaults(handler=_run_collab_cleanup)

    p_list = collab_sub.add_parser("list", help="List recorded delegation tasks.")
    _add_collab_common_arguments(p_list)
    p_list.set_defaults(handler=_run_collab_list)

    p_status = collab_sub.add_parser("status", help="Inspect status and metadata for a task.")
    p_status.add_argument("task_id", help="Task ID to inspect.")
    _add_collab_common_arguments(p_status)
    p_status.set_defaults(handler=_run_collab_status)

    mcp_parser = subparsers.add_parser("mcp", help="Model Context Protocol commands.")
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_command")
    p_serve = mcp_sub.add_parser("serve", help="Serve agent-workshop tools over MCP stdio.")
    _add_runtime_config_arguments(p_serve)
    p_serve.set_defaults(handler=_run_mcp_serve)

    register_role_subcommands(subparsers)
    register_team_subcommands(subparsers)
    register_job_subcommands(subparsers)
    register_inbox_subcommands(subparsers)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 0
    return int(handler(args))


if __name__ == "__main__":
    sys.exit(main())
