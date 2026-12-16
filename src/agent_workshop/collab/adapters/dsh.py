"""DeepSeek Harness (dsh) CLI backend adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from agent_workshop.collab.adapters.base import (
    WORKER_SESSION_ENV,
    AdapterCommand,
    AdapterError,
    ParsedRunResult,
    iter_json_lines,
    read_non_empty_file,
    resolve_executable_list,
)
from agent_workshop.collab.policy import validate_extra_args, validate_sandbox


def _string_list(config: Mapping[str, Any], name: str) -> Sequence[str]:
    values = config.get(name, ())
    if not isinstance(values, (list, tuple)) or any(
        not isinstance(value, str) or not value.strip() for value in values
    ):
        raise AdapterError(f"dsh '{name}' must be a list or tuple of non-empty strings.")
    return values


class DshAdapter:
    """Adapter for DeepSeek Harness (``dsh --profile headless``)."""

    name = "dsh"
    supported_sandboxes = ("workspace-write", "read-only")
    supports_resume = True

    def _build_argv(
        self, backend_config: Mapping[str, Any] | None, extra_args: Sequence[str], *, resume: bool,
    ) -> tuple[str, ...]:
        cfg = backend_config or {}
        exe = resolve_executable_list(["dsh"], cfg)
        profile = cfg.get("profile", "headless")
        if not isinstance(profile, str) or not profile.strip():
            raise AdapterError("dsh 'profile' must be a non-empty string.")

        argv = [*exe, "--profile", profile.strip()]
        for patch in _string_list(cfg, "patches"):
            argv.extend(["--patch", patch.strip()])
        resume_args = validate_extra_args(_string_list(cfg, "resume_args"))
        if resume:
            argv.extend(resume_args)
        argv.extend(validate_extra_args(extra_args))
        argv.append("-")
        return tuple(argv)

    def _build_env_overrides(
        self,
        *,
        sandbox: str,
        model: str | None,
        effort: str | None,
        session_id: str | None = None,
    ) -> dict[str, str]:
        env_overrides: dict[str, str] = {"DSH_SANDBOX_MODE": sandbox}
        if model:
            env_overrides["DSH_MODEL"] = model
        if effort:
            env_overrides["DSH_EFFORT"] = effort
        if session_id is not None:
            env_overrides["DSH_RUN_RESUME"] = "1"
            env_overrides["DSH_RUN_SESSION_ID"] = session_id
        return env_overrides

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
        return AdapterCommand(
            argv=self._build_argv(backend_config, extra_args, resume=False),
            env_unset=WORKER_SESSION_ENV,
            stdin_text=prompt,
            env_overrides=self._build_env_overrides(
                sandbox=sandbox,
                model=model,
                effort=effort,
            ),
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
        return AdapterCommand(
            argv=self._build_argv(backend_config, extra_args, resume=True),
            env_unset=WORKER_SESSION_ENV,
            stdin_text=prompt,
            env_overrides=self._build_env_overrides(
                sandbox=sandbox,
                model=model,
                effort=effort,
                session_id=session_id,
            ),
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
            for key in ("last_message", "message", "content", "text"):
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
