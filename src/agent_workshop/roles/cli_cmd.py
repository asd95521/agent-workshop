"""Argparse entry points for the role and team command groups."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agent_workshop.core.config import ALLOWED_SANDBOXES, AppConfig, ConfigError, load_config
from agent_workshop.core.locking import FileLockError
from agent_workshop.roles import RolesError
from agent_workshop.roles.context import preview_context
from agent_workshop.roles.evolution import (
    discard_candidate,
    distill_lessons,
    list_candidates,
    promote_candidate,
)
from agent_workshop.roles.lessons import (
    apply_consolidate_lessons,
    preview_consolidate_lessons,
    recall_lessons,
    record_lesson,
    rollback_lessons,
    undo_lesson,
)
from agent_workshop.roles.registry import (
    ALLOWED_ACTIVATION_MODES,
    RoleSpec,
    TeamSpec,
    build_role_context,
    check_role_content,
    check_session_activation,
    create_role,
    create_team,
    list_roles,
    list_teams,
    load_role,
    load_team,
    role_to_dict,
    team_to_dict,
    update_role,
    update_team,
)
from agent_workshop.roles.regression import MAX_BATCH_BYTES, run_route_regression
from agent_workshop.roles.route_history import route_interaction
from agent_workshop.roles.session import activate_session, deactivate_session, get_active_session
from agent_workshop.roles.team_runner import inspect_team_state, run_team


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    # Keep options parsed on the parent when the child does not repeat them.
    parser.add_argument("--project", type=Path, default=argparse.SUPPRESS,
                        help="Project directory (default: current directory).")
    parser.add_argument("--user-dir", type=Path, default=argparse.SUPPRESS,
                        help="Override the user definitions directory.")
    parser.add_argument("--config", type=Path, default=argparse.SUPPRESS,
                        help="Optional path to a TOML configuration file.")
    parser.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS,
                        help="Override the runtime state directory.")
    parser.add_argument("--json", action="store_true", dest="json_output",
                        default=argparse.SUPPRESS, help="Emit JSON output.")


def _add_activation_arguments(parser: argparse.ArgumentParser, *, update: bool = False) -> None:
    parser.add_argument("--activation-mode", choices=sorted(ALLOWED_ACTIVATION_MODES))
    parser.add_argument("--activation-when")
    parser.add_argument("--activation-keyword", action="append", dest="activation_keywords",
                        help="A domain phrase or alias. Repeat to replace the keyword list.")
    parser.add_argument("--activation-workspace-trigger", action=argparse.BooleanOptionalAction,
                        default=None, help="Explicitly allow workspace-only matches in previews.")
    parser.add_argument("--activation-workspace", action="append", dest="activation_workspaces",
                        help="Repeat to set the complete workspace list.")
    parser.add_argument("--activation-glob", action="append", dest="activation_file_globs",
                        help="Repeat to set the complete file glob list.")
    parser.add_argument("--activation-priority", type=int)
    if update:
        parser.add_argument("--clear-activation", action="store_true",
                            help="Remove all activation conditions and restore explicit mode.")


def _activation_edits(
    args: argparse.Namespace, load: Callable[..., RoleSpec | TeamSpec] | None = None,
    **roots: Path | None,
) -> dict[str, Any]:
    fields = {
        key: value for key in ("mode", "when", "workspaces", "file_globs", "priority",
                               "keywords", "workspace_trigger")
        if (value := getattr(args, f"activation_{key}")) is not None
    }
    if getattr(args, "clear_activation", False):
        if fields:
            raise RolesError("--clear-activation cannot be combined with --activation-* options.")
        return {"activation": {"mode": "explicit"}}
    if not fields:
        return {}
    # Updates retain omitted fields. Explicit mode always starts from a clean slate.
    if load is not None and fields.get("mode") != "explicit":
        current = load(args.name, scope=args.scope, **roots)
        fields = {**asdict(current.activation), **fields}
    return {"activation": fields}


def _load_roles_config(args: argparse.Namespace, project: Path) -> AppConfig:
    state_dir = getattr(args, "state_dir", None)
    cfg = load_config(
        project_root=project, config_path=getattr(args, "config", None),
        overrides={"state_dir": str(state_dir)} if state_dir is not None else None,
    )
    if not cfg.modules.roles:
        raise RolesError("Module 'roles' is disabled in configuration.")
    return cfg


def _add_context_preview(commands: argparse._SubParsersAction) -> None:
    preview = commands.add_parser("preview", help="Preview a saved definition's context without activation.")
    preview.add_argument("name")
    preview.add_argument("--scope", choices=("project", "user"), required=True)
    preview.add_argument("--user-only", action="store_true", help="Ignore project member definitions.")
    preview.add_argument("--query", default="")
    preview.add_argument("--tag", action="append", dest="tags", default=[])
    preview.add_argument("--topic-limit", type=int, default=10)
    preview.add_argument("--char-budget", type=int, default=16000, help="Character budget per role.")


def _preview(args: argparse.Namespace, cfg: AppConfig, kind: str, **roots: Any) -> dict[str, Any]:
    if args.user_only:
        if args.scope != "user":
            raise RolesError("--user-only requires --scope user.")
        roots["project_root"] = None
    return preview_context(
        kind, args.name, scope=args.scope, query=args.query, tags=args.tags, topic_limit=args.topic_limit,
        char_budget=args.char_budget, extra_patterns=cfg.secret_guard.extra_patterns, **roots,
    )


def _print_preview(report: dict[str, Any]) -> None:
    print(f"{report['name']} [{report['scope']}] context only: {report['transport']['context_bytes']} bytes"
          " (MCP delivery unverified)")
    if "charter" in report:
        charter = report["charter"]
        print(f"TEAM.md ({charter['chars']} chars) {charter.get('excerpt', '')}")
    for member in report["members"]:
        print(f"{member['name']} [{member['scope']}] {member['prompt_chars']}/{report['char_budget']} chars")
        for part in member["sections"]:
            detail = " ".join(str(part[k]) for k in ("kind", "tier", "position", "lesson_id") if k in part)
            print(f"  {detail}: {part['status']} {part['visible_chars']}/{part['chars']}"
                  f" {part.get('reason', '')}")
            if "excerpt" in part:
                print(part["excerpt"] + ("…" if part["excerpt_shortened"] else ""))
    print("Skill and reference listings do not indicate execution or reading.")


def _read_route_cases(source: str) -> dict[str, Any]:
    if source == "-":
        raw = sys.stdin.buffer.read(MAX_BATCH_BYTES + 1)
    else:
        path = Path(source).expanduser()
        if path.as_posix().startswith("//") or path.is_symlink() or not path.is_file():
            raise RolesError("Select a regular local JSON file.")
        with path.open("rb") as stream:
            raw = stream.read(MAX_BATCH_BYTES + 1)
    if len(raw) > MAX_BATCH_BYTES:
        raise RolesError("Regression input exceeds 256 KiB.")

    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise RolesError("Duplicate JSON field in route cases.")
        return dict(pairs)

    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise RolesError("Expected a UTF-8 JSON regression file.") from None
    if (not isinstance(data, dict) or "cases" not in data or data.keys() - {"cases", "overrides"}
            or not isinstance(data.get("overrides", []), list)):
        raise RolesError("Provide cases and optional overrides.")
    return data


def _print_regression(report: dict[str, Any]) -> None:
    print(f"Scored {report['scored']} of {report['total']}, passed {report['passed_before']}"
          + (f" → {report['passed_after']}" if report["passed_after"] is not None else ""))
    for row in report["cases"]:
        print(row["id"])
        for stage in ("before", "after"):
            result = row[stage]
            if result is None:
                continue
            verdict = {None: "unscored", True: "pass", False: "fail"}[result["passed"]]
            print(f"  {stage} [{verdict}] first={result['first']} decision={result['decision']}"
                  f" target={result['target']} reason={result['reason']}")
            for c in result["candidates"]:
                print(f"    #{c['rank']} {c['target']} priority={c['priority']} signals={c['signals']}"
                      f" keywords={c['keywords']} terms={c['terms']} files={c['files']} tie={c['tie']}")
            for key in result["outside_top_five"]:
                print(f"    {key}: outside top five")
            for issue in result["issues"]:
                print(f"    {issue['field']}: {issue['reason']}")
        if row["changes"]:
            print("  changes", json.dumps(row["changes"], ensure_ascii=False))


def register_role_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Attach the role commands to an existing CLI parser."""
    role = subparsers.add_parser("role", help="Manage role definitions and lessons.")
    _add_common_arguments(role)
    commands = role.add_subparsers(dest="role_command", required=True)

    create = commands.add_parser("create", help="Create a role from a bundled template.")
    create.add_argument("name")
    create.add_argument("--scope", choices=("project", "user"), default="project")
    create.add_argument("--sandbox", choices=sorted(ALLOWED_SANDBOXES), default="read-only")
    create.add_argument("--desc", dest="description")
    create.add_argument("--from-template", default="blank-role")
    create.add_argument("--force", action="store_true", help="Replace the scaffold files.")
    _add_activation_arguments(create)

    update = commands.add_parser("update", help="Update selected role fields.")
    update.add_argument("name")
    update.add_argument("--scope", choices=("project", "user"))
    update.add_argument("--sandbox", choices=sorted(ALLOWED_SANDBOXES))
    update.add_argument("--desc", dest="description")
    _add_activation_arguments(update, update=True)

    _add_context_preview(commands)
    commands.add_parser("list", help="List visible role metadata.")
    sync = commands.add_parser("sync-shortcuts", help="Sync managed role and team shortcuts.")
    health = commands.add_parser("health", help="Inspect definitions, references and client files without changes.")
    preview = commands.add_parser("sync-preview", help="Plan selected shortcuts without writing.")
    apply = commands.add_parser("sync-apply", help="Apply an explicitly reviewed shortcut plan.")
    for command in (preview, apply):
        command.add_argument("--select", action="append", default=[], dest="selection", metavar="KIND:SCOPE:NAME",
                             help="Repeat for each selected definition. Omit only for full cleanup.")
        command.add_argument("--mode", choices=("add", "update", "cleanup"), default="add",
                             help="Add missing files, include managed updates, or only clean stale files.")
    apply.add_argument("--expected-plan-hash", required=True, help="Exact plan_hash from sync-preview.")
    apply.add_argument("--confirm", action="store_true", help="Confirm the reviewed file operations.")
    apply.add_argument("--confirm-cleanup", action="store_true", help="Also authorize the separate cleanup plan.")
    for command in (sync, health, preview, apply):
        command.add_argument("--target", choices=("antigravity", "codex", "all"), default="all")
        command.add_argument("--user-only", action="store_true")
        command.add_argument("--plugin-dir", type=Path)
        command.add_argument("--codex-skills-dir", type=Path)
    load = commands.add_parser("load", help="Read a role's contract.")
    load.add_argument("name")

    candidates = commands.add_parser("candidates", help="Read proposed candidates for a role.")
    candidates.add_argument("name")
    promote = commands.add_parser("promote", help="Promote a candidate's rule.")
    promote.add_argument("name")
    promote.add_argument("candidate_id")
    promote.add_argument("--target", choices=("lessons", "playbook"), default="lessons")
    discard = commands.add_parser("discard", help="Remove a candidate.")
    discard.add_argument("name")
    discard.add_argument("candidate_id")
    distill = commands.add_parser("distill", help="Check lesson limits or deduplicate entries.")
    distill.add_argument("name")
    distill.add_argument("--apply", action="store_true", help="Write the deduplicated lessons.")

    learn = commands.add_parser("learn", help="Record one correction as a structured lesson.")
    learn.add_argument("name")
    learn.add_argument("--trigger", required=True)
    learn.add_argument("--rule", required=True)
    learn.add_argument("--reason", required=True)
    learn.add_argument("--tier", choices=("core", "topic"), default="core")
    learn.add_argument("--tag", action="append", dest="tags", default=[])
    learn.add_argument("--scope", default="general", help="Scope of the lesson.")
    learn.add_argument("--idempotency-key")
    learn.add_argument("--session-id")

    undo = commands.add_parser("undo", help="Undo a lesson by ID or the session's last recording.")
    undo.add_argument("name")
    undo.add_argument("lesson_id", nargs="?")
    undo.add_argument("--session-id")

    recall = commands.add_parser("recall", help="Read core lessons and matching topics.")
    recall.add_argument("name")
    recall.add_argument("--query", default="")
    recall.add_argument("--tag", action="append", dest="tags", default=[])
    recall.add_argument("--topic-limit", type=int, default=10)
    recall.add_argument("--record-hits", action="store_true")

    consolidate = commands.add_parser("consolidate", help="Preview, apply or roll back a merge.")
    consolidate.add_argument("name")
    mode = consolidate.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Apply a preview with both hashes.")
    mode.add_argument("--rollback", action="store_true", help="Restore a lesson snapshot.")
    consolidate.add_argument("--expected-source-hash")
    consolidate.add_argument("--expected-plan-hash")
    consolidate.add_argument("--snapshot-id")
    consolidate.add_argument("--expected-current-hash")
    consolidate.add_argument("--confirm-overwrite", action="store_true")

    activate = commands.add_parser("activate", help="Activate a role or team for a conversation.")
    activate.add_argument("name")
    activate.add_argument("--team", action="store_true")
    active = commands.add_parser("active", help="Show the active role or team and live context.")
    deactivate = commands.add_parser("deactivate", help="End a conversation's role session.")
    regression = commands.add_parser("route-regression", help="Compare saved rules with in-memory edits.")
    regression.add_argument("--input", required=True, help="Local UTF-8 JSON case file or - for stdin.")
    regression.add_argument("--user-only", action="store_true", help="Ignore project definitions.")
    route = commands.add_parser("route", help="Recommend a role or team for a conversation.")
    route.add_argument("--query", default="")
    route.add_argument("--tag", action="append", dest="tags", default=[],
                       help="One optional intent tag: route:none, route:mention, route:excluded, "
                            "route:uncertain, route:role:<name> or route:team:<name>.")
    route.add_argument("--path", action="append", dest="paths", default=[])
    route.add_argument("--auto-activate", action="store_true",
                       help="Compatibility flag. Automatic activation is paused in 1.0.5.")
    route.add_argument("--no-context", action="store_false", dest="include_context", default=True)
    for command in (activate, active, deactivate, route):
        command.add_argument("--client", dest="client_id", required=True)
        command.add_argument("--session", dest="session_handle", required=True)

    for command in commands.choices.values():
        _add_common_arguments(command)
        command.set_defaults(handler=_run_role)


def _consolidate(
    args: argparse.Namespace, cfg: AppConfig, **roots: Path | None,
) -> dict[str, Any]:
    if not args.apply and (
        args.expected_source_hash is not None or args.expected_plan_hash is not None
    ):
        raise RolesError("--expected-source-hash and --expected-plan-hash require --apply.")
    if not args.rollback and (
        args.snapshot_id is not None or args.expected_current_hash is not None
        or args.confirm_overwrite
    ):
        raise RolesError("Snapshot and overwrite options require --rollback.")
    if args.apply:
        if not args.expected_source_hash or not args.expected_plan_hash:
            raise RolesError("--apply requires --expected-source-hash and --expected-plan-hash.")
        return apply_consolidate_lessons(
            args.name, expected_source_hash=args.expected_source_hash,
            expected_plan_hash=args.expected_plan_hash, state_dir=cfg.state_dir,
            extra_patterns=cfg.secret_guard.extra_patterns, **roots,
        )
    if args.rollback:
        return rollback_lessons(
            args.name, snapshot_id=args.snapshot_id,
            expected_current_hash=args.expected_current_hash,
            confirm_overwrite=args.confirm_overwrite,
            extra_patterns=cfg.secret_guard.extra_patterns, **roots,
        )
    return preview_consolidate_lessons(args.name, state_dir=cfg.state_dir, **roots)


def _run_role(args: argparse.Namespace) -> int:
    project = getattr(args, "project", None) or Path.cwd()
    user_dir = getattr(args, "user_dir", None)
    json_output = getattr(args, "json_output", False)
    roots = {"project_root": project, "user_root": user_dir}

    try:
        cfg = _load_roles_config(args, project)
        if args.role_command == "create":
            result = create_role(
                args.name,
                scope=args.scope,
                sandbox=args.sandbox,
                description=args.description,
                from_template=args.from_template,
                force=args.force,
                extra_patterns=cfg.secret_guard.extra_patterns,
                **_activation_edits(args),
                **roots,
            )
        elif args.role_command == "update":
            result = update_role(
                args.name, scope=args.scope, description=args.description,
                default_sandbox=args.sandbox, extra_patterns=cfg.secret_guard.extra_patterns,
                **_activation_edits(args, load_role, **roots), **roots,
            )
        elif args.role_command == "preview":
            result = _preview(args, cfg, "role", **roots)
        elif args.role_command == "list":
            result = list_roles(**roots)
        elif args.role_command in ("sync-preview", "sync-apply"):
            from agent_workshop.mcp_server.shortcut_sync import shortcut_plan

            result = shortcut_plan(
                cfg, operation=args.role_command.replace("-", "_"), target=args.target,
                mode=args.mode, selection=args.selection,
                project_root=None if args.user_only else project, user_root=user_dir,
                user_only=args.user_only, plugin_dir=args.plugin_dir, codex_skills_dir=args.codex_skills_dir,
                expected_plan_hash=getattr(args, "expected_plan_hash", None),
                confirm=getattr(args, "confirm", False), confirm_cleanup=getattr(args, "confirm_cleanup", False),
            )
        elif args.role_command in ("sync-shortcuts", "health"):
            from agent_workshop.mcp_server.health import check_role_health
            from agent_workshop.mcp_server.studio import sync_client_shortcuts

            action = check_role_health if args.role_command == "health" else sync_client_shortcuts
            result = action(
                cfg, target=args.target, project_root=None if args.user_only else project,
                user_root=user_dir, user_only=args.user_only, plugin_dir=args.plugin_dir,
                codex_skills_dir=args.codex_skills_dir,
            )
        elif args.role_command == "load":
            role = load_role(args.name, **roots)
            result = role_to_dict(role)
            if not json_output:
                check_role_content(result, cfg.secret_guard.extra_patterns)
                prompt = build_role_context(role, **roots)["prompt"]
                check_role_content(prompt, cfg.secret_guard.extra_patterns)
                print(prompt, end="")
                return 0
        elif args.role_command == "candidates":
            result = list_candidates(args.name, **roots)
        elif args.role_command == "promote":
            result = promote_candidate(
                args.name, args.candidate_id, target=args.target,
                extra_patterns=cfg.secret_guard.extra_patterns, **roots,
            )
        elif args.role_command == "discard":
            result = discard_candidate(args.name, args.candidate_id, **roots)
        elif args.role_command == "distill":
            result = distill_lessons(
                args.name, apply=args.apply,
                extra_patterns=cfg.secret_guard.extra_patterns, **roots,
            )
        elif args.role_command == "learn":
            result = record_lesson(
                args.name, trigger=args.trigger, rule=args.rule, reason=args.reason,
                tier=args.tier, tags=args.tags, scope=args.scope,
                idempotency_key=args.idempotency_key, session_id=args.session_id,
                state_dir=cfg.state_dir, extra_patterns=cfg.secret_guard.extra_patterns, **roots,
            )
        elif args.role_command == "undo":
            result = undo_lesson(
                args.name, args.lesson_id, session_id=args.session_id,
                state_dir=cfg.state_dir, extra_patterns=cfg.secret_guard.extra_patterns, **roots,
            )
        elif args.role_command == "recall":
            result = recall_lessons(
                args.name, query=args.query, tags=args.tags, topic_limit=args.topic_limit,
                record_hits=args.record_hits, state_dir=cfg.state_dir, **roots,
            )
        elif args.role_command == "consolidate":
            result = _consolidate(args, cfg, **roots)
        elif args.role_command == "activate":
            session = dict(
                target_type="team" if args.team else "role", name=args.name,
                client_id=args.client_id, session_handle=args.session_handle,
                state_dir=cfg.state_dir, **roots,
            )
            check_session_activation(cfg.secret_guard.extra_patterns, **session)
            result = activate_session(**session)
        elif args.role_command == "active":
            result = get_active_session(
                client_id=args.client_id, session_handle=args.session_handle,
                state_dir=cfg.state_dir, **roots,
            )
            if result is None:
                result = {"active": False}
        elif args.role_command == "route-regression":
            result = run_route_regression(
                **_read_route_cases(args.input), project_root=None if args.user_only else project,
                user_root=user_dir, trusted_projects=cfg.roles.trusted_auto_activation_projects,
                extra_patterns=cfg.secret_guard.extra_patterns,
            )
        elif args.role_command == "route":
            result = route_interaction(
                client_id=args.client_id, session_handle=args.session_handle,
                state_dir=cfg.state_dir, query=args.query, tags=args.tags, paths=args.paths,
                auto_activate=args.auto_activate, include_context=args.include_context,
                trusted_projects=cfg.roles.trusted_auto_activation_projects,
                extra_patterns=cfg.secret_guard.extra_patterns, **roots,
            )
        elif args.role_command == "deactivate":
            result = deactivate_session(
                client_id=args.client_id, session_handle=args.session_handle,
                project_root=project, state_dir=cfg.state_dir,
            )
        else:
            raise RolesError(f"Unknown role command: {args.role_command!r}.")
        if args.role_command in ("list", "load", "activate", "active", "route", "update"):
            check_role_content(result, cfg.secret_guard.extra_patterns)
    except (RolesError, ConfigError, FileLockError, OSError, UnicodeError) as exc:
        if json_output:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[agent-workshop] error: {exc}", file=sys.stderr)
        return 1

    if json_output:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    elif args.role_command == "preview":
        _print_preview(result)
    elif args.role_command == "list":
        for role in result:
            print(f"{role['name']} [{role['scope']}] {role['description']}")
    elif args.role_command == "route-regression":
        _print_regression(result)
    elif args.role_command in ("sync-preview", "sync-apply"):
        print(f"{result['status']} ({result['mode']}) plan_hash={result['plan_hash']}")
        for client, info in result["clients"].items():
            print(client, info["status"], info.get("reason", ""))
        for row in result["files"]:
            delta = row["diff"]
            counts = f" +{delta['added_lines']}/-{delta['removed_lines']}" if delta else ""
            print(f"{row['client']} {row['path']} [{row['status']}] {row['action']} ({row['reason']}){counts}")
    elif args.role_command == "health":
        for client, state in result["clients"].items():
            print(f"{client} [{state['status']}] host recognition: {state['recognition']}")
        for row in result["items"]:
            print(f"{row['scope']} {row['kind']} {row['name'] or '-'} [{row['status']}]"
                  + (" (shadowed)" if row["shadowed"] else ""))
            for check in row["checks"]:
                detail = " ".join(str(check[k]) for k in ("client", "check", "position", "name", "scope")
                                  if check.get(k))
                print(f"  {detail}: {check['status']}")
        print("Context not checked. No skill was run and no reference content was read.")
    elif args.role_command == "candidates":
        for candidate in result:
            print(f"{candidate['candidate_id']}\n{candidate['content']}")
    else:
        for key, value in result.items():
            print(f"{key}: {value}")
    if args.role_command in ("sync-preview", "sync-apply") and result["status"] not in ("preview", "applied", "no_changes"):
        return 1
    return 0


def register_team_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Attach the team commands to an existing CLI parser."""
    team = subparsers.add_parser("team", help="Manage and run teams of roles.")
    _add_common_arguments(team)
    commands = team.add_subparsers(dest="team_command", required=True)

    create = commands.add_parser("create", help="Create a team definition.")
    create.add_argument("name")
    create.add_argument("--kind", choices=("panel", "race", "squad"), default="panel")
    create.add_argument("--members", help="Comma-separated role names.")
    create.add_argument("--desc", dest="description")
    create.add_argument("--scope", choices=("project", "user"), default="project")
    create.add_argument("--from-template")
    create.add_argument("--force", action="store_true", help="Replace the scaffold files.")
    _add_activation_arguments(create)

    update = commands.add_parser("update", help="Update selected team fields.")
    update.add_argument("name")
    update.add_argument("--scope", choices=("project", "user"))
    update.add_argument("--kind", choices=("panel", "race", "squad"))
    update.add_argument("--members", help="Comma-separated role names.")
    update.add_argument("--sandbox", choices=sorted(ALLOWED_SANDBOXES))
    update.add_argument("--desc", dest="description")
    _add_activation_arguments(update, update=True)

    _add_context_preview(commands)
    commands.add_parser("list", help="List visible team metadata.")
    load = commands.add_parser("load", help="Read a team's instructions.")
    load.add_argument("name")
    load.add_argument("--scope", choices=("project", "user"))
    state = commands.add_parser("state", help="Inspect and scan a squad's shared files.")
    state.add_argument("team_name")
    state.add_argument("--no-check", action="store_true", help="Skip the secret scan.")

    run = commands.add_parser("run", help="Run a panel, race, or squad action.")
    run.add_argument("team_name")
    run.add_argument("--action")
    target = run.add_mutually_exclusive_group()
    target.add_argument("--target", help="File, directory, or Git diff revision.")
    target.add_argument("--from-task", help="Review a task after its collab checks pass.")
    run.add_argument("--focus")
    run.add_argument("--repo", type=Path)
    run.add_argument("--allow-path", dest="allow_paths", action="append", default=[])
    run.add_argument("--timeout", type=int, dest="timeout_sec", help="Timeout per worker in seconds.")
    run.add_argument("--effort", help="Override worker reasoning effort.")
    run.add_argument("-m", "--model", help="Override the worker model.")

    for command in commands.choices.values():
        _add_common_arguments(command)
        command.set_defaults(handler=_run_team)


def _run_team(args: argparse.Namespace) -> int:
    project = getattr(args, "project", None) or Path.cwd()
    roots = {"project_root": project, "user_root": getattr(args, "user_dir", None)}
    json_output = getattr(args, "json_output", False)

    try:
        cfg = _load_roles_config(args, project)
        if args.team_command == "create":
            result = create_team(
                args.name,
                kind=args.kind,
                members=[name.strip() for name in args.members.split(",")] if args.members else (),
                description=args.description,
                scope=args.scope,
                from_template=args.from_template,
                force=args.force,
                extra_patterns=cfg.secret_guard.extra_patterns,
                **_activation_edits(args),
                **roots,
            )
        elif args.team_command == "update":
            members = None if args.members is None else [s.strip() for s in args.members.split(",")]
            result = update_team(
                args.name, scope=args.scope, kind=args.kind, members=members, sandbox=args.sandbox,
                description=args.description, extra_patterns=cfg.secret_guard.extra_patterns,
                **_activation_edits(args, load_team, **roots), **roots,
            )
        elif args.team_command == "preview":
            result = _preview(args, cfg, "team", **roots)
        elif args.team_command == "list":
            result = list_teams(**roots)
        elif args.team_command == "load":
            result = team_to_dict(load_team(args.name, scope=args.scope, **roots))
        elif args.team_command == "state":
            result = inspect_team_state(
                args.team_name, check_secrets=not args.no_check,
                extra_patterns=cfg.secret_guard.extra_patterns, **roots,
            )
        elif args.team_command == "run":
            result = run_team(
                config=cfg, team_name=args.team_name, action=args.action, target=args.target,
                from_task=args.from_task, focus=args.focus, repo=args.repo,
                allow_paths=args.allow_paths, model=args.model, effort=args.effort,
                timeout_sec=args.timeout_sec, **roots,
            )
        else:
            raise RolesError(f"Unknown team command: {args.team_command!r}.")
        if args.team_command in ("list", "load", "update"):
            check_role_content(result, cfg.secret_guard.extra_patterns)
    except (RolesError, ConfigError, FileLockError, OSError, UnicodeError) as exc:
        if json_output:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[agent-workshop] error: {exc}", file=sys.stderr)
        return 1

    if json_output:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.team_command == "load":
        print(result["team_md"] or result["description"], end="")
    elif args.team_command == "preview":
        _print_preview(result)
    elif args.team_command == "list":
        for team in result:
            print(f"{team['name']} [{team['kind']}, {team['scope']}] {team['description']}")
    else:
        for key, value in result.items():
            print(f"{key}: {value}")
    return 0
