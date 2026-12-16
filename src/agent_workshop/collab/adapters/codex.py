"""Codex CLI backend adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from agent_workshop.collab.adapters.base import (
    AdapterCommand,
    ParsedRunResult,
    iter_json_lines,
    read_non_empty_file,
    resolve_executable_list,
)
from agent_workshop.collab.policy import validate_extra_args, validate_sandbox


class CodexAdapter:
    """Adapter for ``codex exec`` and ``codex exec resume``."""

    name = "codex"
    supported_sandboxes = ("workspace-write", "read-only")
    supports_resume = True

    def build_start_cmd(
        self,
        *,
        cwd: Path,
        prompt: str,
        sandbox: str,
        model: str | None,
        effort: str | None,
        extra_args: Sequence[str],
        is_git_repo: bool,
        last_message_path: Path,
        backend_config: Mapping[str, Any] | None = None,
    ) -> AdapterCommand:
        validate_sandbox(sandbox)
        safe_extra = validate_extra_args(extra_args)
        exe = resolve_executable_list(["codex"], backend_config)

        argv: list[str] = [
            *exe,
            "exec",
            "-C",
            str(cwd),
            "-s",
            sandbox,
        ]
        if model:
            argv.extend(["-m", model])
        if effort:
            argv.extend(["-c", f'model_reasoning_effort="{effort}"'])
        argv.extend(["--json", "-o", str(last_message_path)])
        if not is_git_repo:
            argv.append("--skip-git-repo-check")
        argv.extend(safe_extra)
        argv.append("-")

        return AdapterCommand(argv=tuple(argv), stdin_text=prompt)

    def build_resume_cmd(
        self,
        *,
        cwd: Path,
        session_id: str,
        prompt: str,
        sandbox: str,
        model: str | None,
        effort: str | None,
        extra_args: Sequence[str],
        is_git_repo: bool,
        last_message_path: Path,
        backend_config: Mapping[str, Any] | None = None,
    ) -> AdapterCommand:
        validate_sandbox(sandbox)
        safe_extra = validate_extra_args(extra_args)
        exe = resolve_executable_list(["codex"], backend_config)

        # `codex exec resume` inherits cwd from process cwd and requires explicit
        # `-c sandbox_mode=...` so resumed sessions remain pinned to the sandbox.
        argv: list[str] = [
            *exe,
            "exec",
            "resume",
            "-c",
            f'sandbox_mode="{sandbox}"',
        ]
        if model:
            argv.extend(["-m", model])
        if effort:
            argv.extend(["-c", f'model_reasoning_effort="{effort}"'])
        argv.extend(["--json", "-o", str(last_message_path)])
        if not is_git_repo:
            argv.append("--skip-git-repo-check")
        argv.extend(safe_extra)
        argv.extend([session_id, "-"])

        return AdapterCommand(argv=tuple(argv), stdin_text=prompt)

    def parse_events(
        self,
        events_path: Path,
        last_message_path: Path | None = None,
    ) -> ParsedRunResult:
        thread_id: str | None = None
        usage: dict[str, Any] | None = None
        fallback_msg: str | None = None

        for ev in iter_json_lines(events_path):
            ev_type = ev.get("type")
            if ev_type == "thread.started" and isinstance(ev.get("thread_id"), str):
                thread_id = ev["thread_id"]
            elif ev_type == "turn.completed" and isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            elif ev_type == "item.completed":
                item = ev.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        fallback_msg = text.strip()

        file_msg = read_non_empty_file(last_message_path)
        return ParsedRunResult(
            session_id=thread_id,
            usage=usage,
            last_message=file_msg or fallback_msg,
        )
