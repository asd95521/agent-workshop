"""Argparse commands for scheduled jobs and the review inbox."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agent_workshop.core.config import AppConfig, ConfigError, load_config
from agent_workshop.core.locking import FileLockError
from agent_workshop.roles.cli_cmd import _add_common_arguments

from . import (
    DEFAULT_SERVER_NAME,
    JobsError,
    append_review,
    create_job,
    delete_job,
    get_inbox_item,
    inbox_summary,
    job_to_dict,
    list_inbox_items,
    list_jobs,
    load_job,
    mark_inbox_item,
    merge_selected_branches,
    remove_antigravity_job,
    run_job,
    sync_antigravity_job,
    update_job,
)
from .inbox import _STATUSES

_SCOPES = ("project", "user")


def _add_job_settings(parser: argparse.ArgumentParser, *, create: bool) -> None:
    parser.add_argument("--name")
    parser.add_argument("--description", "--desc")
    parser.add_argument("--cron", required=create)
    parser.add_argument("--tz", dest="timezone", help="IANA time zone (default: UTC).")
    parser.add_argument("--enabled", action=argparse.BooleanOptionalAction)
    parser.add_argument("--reuse-conversation", action=argparse.BooleanOptionalAction)
    parser.add_argument("--model")
    parser.add_argument("--repo", required=create)
    parser.add_argument("--base-branch", help="Branch to review against (default: main).")
    parser.add_argument("--remote")
    parser.add_argument("--watch-branch", dest="watch_branches", action="append")
    parser.add_argument("--author", dest="authors", action="append")
    parser.add_argument("--match-mode", choices=("and", "or"))
    parser.add_argument("--fetch", action=argparse.BooleanOptionalAction)
    parser.add_argument("--max-branches", type=int)
    parser.add_argument("--assignee", required=create, metavar="role:NAME|team:NAME")
    parser.add_argument("--assignee-scope", choices=_SCOPES)
    parser.add_argument("--antigravity-conversation", action=argparse.BooleanOptionalAction)
    parser.add_argument("--inbox", action=argparse.BooleanOptionalAction)
    parser.add_argument("--desktop-alert", action=argparse.BooleanOptionalAction)


def register_job_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Attach job operations to the unified CLI."""
    job = subparsers.add_parser("job", help="Manage, inspect and schedule jobs.")
    _add_common_arguments(job)
    commands = job.add_subparsers(dest="job_command", required=True)
    commands.add_parser("list", help="List job definitions and errors.")
    commands.add_parser("show", help="Show a job definition.")
    create = commands.add_parser("create", help="Create a job.")
    update = commands.add_parser("update", help="Change only the supplied job settings.")
    commands.add_parser("delete", help="Delete a scoped job definition.")
    run = commands.add_parser("run", help="Inspect a job in isolation.")
    sync = commands.add_parser("sync-antigravity", help="Install or refresh a schedule.")
    remove = commands.add_parser("remove-antigravity", help="Remove a managed schedule.")
    merge = commands.add_parser(
        "merge", allow_abbrev=False, help="Preview or explicitly apply reviewed branches.",
    )
    for name, command in commands.choices.items():
        if name != "list":
            command.add_argument("job_id")
        command.add_argument("--scope", choices=_SCOPES,
                             required=name in ("create", "delete", "remove-antigravity"))
        _add_common_arguments(command)
        command.set_defaults(handler=_run_command)

    _add_job_settings(create, create=True)
    _add_job_settings(update, create=False)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--force-review", action="store_true")
    for command in (sync, remove):
        command.add_argument("--config-dir", type=Path)
    sync.add_argument("--server-name", default=DEFAULT_SERVER_NAME)

    merge.add_argument("--base-oid", required=True)
    merge.add_argument("--branch", action="append", required=True, metavar="NAME=OID")
    mode = merge.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default).")
    mode.add_argument("--apply-merge", dest="dry_run", action="store_false",
                      help="Requires --confirm-merge.")
    merge.set_defaults(dry_run=True)
    merge.add_argument("--confirm-merge", action="store_true")


def register_inbox_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Attach inbox operations to the unified CLI."""
    inbox = subparsers.add_parser("inbox", help="Read and review job reports.")
    _add_common_arguments(inbox)
    commands = inbox.add_subparsers(dest="inbox_command", required=True)
    listing = commands.add_parser("list", help="Page through inbox metadata.")
    listing.add_argument("--status", choices=_STATUSES)
    listing.add_argument("--job-id")
    listing.add_argument("--limit", type=int, default=50)
    listing.add_argument("--offset", type=int, default=0)
    show = commands.add_parser("show", help="Read a report and its reviews.")
    mark = commands.add_parser("mark", help="Change an item's status.")
    review = commands.add_parser("append-review", help="Attach a review to inspected branch tips.")
    commands.add_parser("summary", help="Count items by status.")
    for command in (show, mark, review):
        command.add_argument("item_id")
    mark.add_argument("--status", required=True, choices=_STATUSES)
    review.add_argument("--run-id", required=True)
    review.add_argument("--branch-oid", action="append", required=True, metavar="NAME=OID")
    review.add_argument("--review-json", required=True, help="A branch review or JSON array.")
    for command in commands.choices.values():
        _add_common_arguments(command)
        command.set_defaults(handler=_run_command)


def _settings(args: argparse.Namespace) -> dict[str, Any]:
    # Leave defaults to the registry so an update never resets unspecified fields.
    def supplied(*keys: str) -> dict[str, Any]:
        return {key: getattr(args, key) for key in keys if getattr(args, key) is not None}

    settings = supplied("name", "description")
    settings["schedule"] = supplied("cron", "timezone", "enabled", "reuse_conversation", "model")
    settings["source"] = supplied(
        "repo", "base_branch", "remote", "watch_branches", "authors", "match_mode",
        "fetch", "max_branches",
    )
    settings["notify"] = supplied("antigravity_conversation", "inbox", "desktop_alert")
    assignee = {}
    if args.assignee is not None:
        kind, _, name = args.assignee.partition(":")
        if kind not in ("role", "team") or not name:
            raise JobsError("--assignee must be role:NAME or team:NAME.")
        assignee.update(target_type=kind, name=name)
    if args.assignee_scope:
        assignee["scope"] = args.assignee_scope
    settings["assignee"] = assignee
    return settings


def _branch_oids(pairs: list[str]) -> dict[str, str]:
    result = {}
    for pair in pairs:
        name, _, oid = pair.rpartition("=")
        if not name or not oid:
            raise JobsError("Expected a branch in NAME=OID format.")
        if name in result:
            raise JobsError("Duplicate branch name.")
        result[name] = oid
    return result


def _job(args: argparse.Namespace, cfg: AppConfig, project: Path) -> dict[str, Any]:
    roots = dict(project_root=project, user_root=getattr(args, "user_dir", None), scope=args.scope)
    patterns = cfg.secret_guard.extra_patterns
    command = args.job_command
    if command == "list":
        return list_jobs(**roots)
    if command in ("create", "update"):
        save = create_job if command == "create" else update_job
        return save(args.job_id, **roots, extra_patterns=patterns, **_settings(args))
    if command == "delete":
        return delete_job(args.job_id, **roots)
    if command == "remove-antigravity":
        return remove_antigravity_job(
            args.job_id, scope=args.scope, config_dir=args.config_dir, project_root=project,
        )
    job = load_job(args.job_id, **roots)
    if command == "run":
        if job.assignee.target_type in ("role", "team") and not cfg.modules.roles:
            raise JobsError("Module 'roles' is disabled in configuration.")
        return run_job(
            args.job_id, **roots, state_dir=cfg.state_dir, dry_run=args.dry_run,
            force_review=args.force_review, extra_patterns=patterns,
            extra_blocked_filenames=cfg.secret_guard.extra_blocked_filenames,
        )
    if command == "show":
        return job_to_dict(job)
    if command == "sync-antigravity":
        return sync_antigravity_job(
            job, config_dir=args.config_dir, project_root=project,
            server_name=args.server_name, extra_patterns=patterns,
        )
    if command == "merge":
        if not args.dry_run and not args.confirm_merge:
            raise JobsError("--apply-merge requires --confirm-merge.")
        source = job.source
        return merge_selected_branches(
            repo=project / Path(source.repo).expanduser(), base_branch=source.base_branch,
            remote=source.remote, fetch=source.fetch, expected_base_oid=args.base_oid,
            branch_oids=_branch_oids(args.branch), dry_run=args.dry_run,
            confirm_merge=args.confirm_merge, state_dir=cfg.state_dir, extra_patterns=patterns,
        )
    raise JobsError(f"Unknown job command: {command!r}.")


def _inbox(args: argparse.Namespace, cfg: AppConfig) -> dict[str, Any]:
    options = dict(state_dir=cfg.state_dir, extra_patterns=cfg.secret_guard.extra_patterns)
    command = args.inbox_command
    if command == "list":
        return list_inbox_items(
            status=args.status, job_id=args.job_id, limit=args.limit, offset=args.offset, **options,
        )
    if command == "show":
        return get_inbox_item(args.item_id, **options)
    if command == "mark":
        return mark_inbox_item(args.item_id, status=args.status, **options)
    if command == "append-review":
        try:
            reviews = json.loads(args.review_json)
        except (ValueError, RecursionError) as exc:
            raise JobsError("Invalid --review-json.") from exc
        return append_review(
            args.item_id, run_id=args.run_id, expected_branch_oids=_branch_oids(args.branch_oid),
            branch_reviews=[reviews] if isinstance(reviews, dict) else reviews, **options,
        )
    if command == "summary":
        return inbox_summary(**options)
    raise JobsError(f"Unknown inbox command: {command!r}.")


def _run_command(args: argparse.Namespace) -> int:
    json_output = getattr(args, "json_output", False)
    state_dir = getattr(args, "state_dir", None)
    try:
        project = getattr(args, "project", Path.cwd()).expanduser().resolve()
        cfg = load_config(
            project_root=project, config_path=getattr(args, "config", None),
            overrides={"state_dir": str(state_dir)} if state_dir is not None else None,
        )
        if not cfg.modules.jobs:
            raise JobsError("Module 'jobs' is disabled in configuration.")
        result = _job(args, cfg, project) if hasattr(args, "job_command") else _inbox(args, cfg)
    except (JobsError, ConfigError, FileLockError, OSError, UnicodeError) as exc:
        if json_output:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[agent-workshop] error: {exc}", file=sys.stderr)
        return 1

    if json_output:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif getattr(args, "job_command", None) == "list":
        for entry in result["jobs"]:
            status = "enabled" if entry["schedule"]["enabled"] else "disabled"
            print(f"{entry['job_id']} [{entry['scope']}, {status}] {entry['name']}")
        for error in result["definition_errors"]:
            print(f"{error['path']}: {error['error']}", file=sys.stderr)
    elif getattr(args, "inbox_command", None) == "list":
        for item in result["items"]:
            print(f"{item['item_id']} [{item['status']}, {item['severity']}] {item['title']}")
    else:
        for key, value in result.items():
            print(f"{key}: {value}")
    return 0
