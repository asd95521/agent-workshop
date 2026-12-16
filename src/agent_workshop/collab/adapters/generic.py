"""Generic configurable CLI command template adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from agent_workshop.collab.adapters.base import (
    AdapterCommand,
    AdapterError,
    ParsedRunResult,
    iter_json_lines,
    read_non_empty_file,
)
from agent_workshop.collab.policy import validate_extra_args, validate_sandbox


class GenericAdapter:
    """Adapter driven by ``command`` / ``resume_command`` templates in config."""

    name = "generic"
    supported_sandboxes = ("workspace-write", "read-only")
    supports_resume = True

    def _resolve_template(
        self,
        *,
        is_resume: bool,
        backend_config: Mapping[str, Any] | None,
    ) -> list[str]:
        cfg = backend_config or {}
        if is_resume:
            raw = cfg.get("resume_command") or cfg.get("resume_command_template")
            if raw is None:
                raw = cfg.get("command") or cfg.get("command_template")
        else:
            raw = cfg.get("command") or cfg.get("command_template")

        if raw is None:
            return []
        if isinstance(raw, str):
            stripped = raw.strip()
            return [stripped] if stripped else []
        if isinstance(raw, (list, tuple)):
            parts: list[str] = []
            for item in raw:
                if not isinstance(item, str):
                    raise AdapterError("Generic adapter command template items must be strings.")
                parts.append(item)
            return parts
        raise AdapterError("Generic adapter 'command' must be a string or list of strings.")

    def _format_args(
        self,
        template: Sequence[str],
        *,
        cwd: Path,
        prompt: str,
        sandbox: str,
        model: str | None,
        effort: str | None,
        session_id: str | None,
        last_message_path: Path,
    ) -> list[str]:
        context = {
            "cwd": str(cwd),
            "prompt": prompt,
            "sandbox": sandbox,
            "model": model or "",
            "effort": effort or "",
            "session_id": session_id or "",
            "last_message_path": str(last_message_path),
        }
        rendered: list[str] = []
        for token in template:
            try:
                rendered.append(token.format(**context))
            except KeyError as exc:
                raise AdapterError(f"Unknown placeholder {exc} in generic command template.") from exc
        return rendered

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
        safe_extra = list(validate_extra_args(extra_args))
        template = self._resolve_template(is_resume=False, backend_config=backend_config)
        if not template and not safe_extra:
            raise AdapterError(
                "Generic adapter requires `[collab.backends.generic].command` in config "
                "or explicit extra_args."
            )
        argv = self._format_args(
            template,
            cwd=cwd,
            prompt=prompt,
            sandbox=sandbox,
            model=model,
            effort=effort,
            session_id=None,
            last_message_path=last_message_path,
        ) + safe_extra

        pass_stdin = bool((backend_config or {}).get("pass_prompt_via_stdin", True))
        return AdapterCommand(
            argv=tuple(argv),
            stdin_text=prompt if pass_stdin else None,
        )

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
        safe_extra = list(validate_extra_args(extra_args))
        template = self._resolve_template(is_resume=True, backend_config=backend_config)
        if not template and not safe_extra:
            raise AdapterError(
                "Generic adapter requires `[collab.backends.generic].command` or "
                "`resume_command` in config."
            )
        argv = self._format_args(
            template,
            cwd=cwd,
            prompt=prompt,
            sandbox=sandbox,
            model=model,
            effort=effort,
            session_id=session_id,
            last_message_path=last_message_path,
        ) + safe_extra

        pass_stdin = bool((backend_config or {}).get("pass_prompt_via_stdin", True))
        return AdapterCommand(
            argv=tuple(argv),
            stdin_text=prompt if pass_stdin else None,
        )

    def parse_events(
        self,
        events_path: Path,
        last_message_path: Path | None = None,
    ) -> ParsedRunResult:
        session_id: str | None = None
        usage: dict[str, Any] | None = None
        event_msg: str | None = None

        for ev in iter_json_lines(events_path):
            if isinstance(ev.get("session_id"), str):
                session_id = ev["session_id"]
            elif isinstance(ev.get("thread_id"), str):
                session_id = ev["thread_id"]

            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            elif isinstance(ev.get("stats"), dict):
                usage = ev["stats"]

            for key in ("last_message", "message", "text", "result"):
                val = ev.get(key)
                if isinstance(val, str) and val.strip():
                    event_msg = val.strip()
                    break

        file_msg = read_non_empty_file(last_message_path)
        fallback_plain = None if event_msg is not None else read_non_empty_file(events_path)
        return ParsedRunResult(
            session_id=session_id,
            usage=usage,
            last_message=file_msg or event_msg or fallback_plain,
        )
