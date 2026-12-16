"""Backend adapter protocol and shared command/event helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping, Protocol, Sequence

from agent_workshop.collab.policy import validate_extra_args, validate_sandbox


class AdapterError(RuntimeError):
    """Raised when a backend adapter cannot construct or parse a worker run."""


@dataclass(frozen=True)
class AdapterCommand:
    """Resolved subprocess invocation produced by a ``BackendAdapter``."""

    argv: tuple[str, ...]
    stdin_text: str | None = None
    env_overrides: dict[str, str] = field(default_factory=dict)
    env_unset: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParsedRunResult:
    """Normalized run telemetry extracted from worker output files."""

    session_id: str | None = None
    usage: dict[str, Any] | None = None
    last_message: str | None = None


class BackendAdapter(Protocol):
    """Contract implemented by all CLI worker backend adapters."""

    name: str
    supported_sandboxes: tuple[str, ...]
    supports_resume: bool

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
    ) -> AdapterCommand: ...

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
    ) -> AdapterCommand: ...

    def parse_events(
        self,
        events_path: Path,
        last_message_path: Path | None = None,
    ) -> ParsedRunResult: ...


def resolve_executable_list(
    default: Sequence[str],
    backend_config: Mapping[str, Any] | None,
) -> list[str]:
    """Resolve an executable command prefix from *backend_config* or *default*."""
    if not backend_config or "executable" not in backend_config:
        return list(default)
    raw = backend_config["executable"]
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise AdapterError("Adapter 'executable' must not be empty.")
        return [stripped]
    if isinstance(raw, (list, tuple)) and raw:
        parts: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise AdapterError("All entries in adapter 'executable' list must be non-empty strings.")
            parts.append(item.strip())
        return parts
    raise AdapterError("Adapter 'executable' must be a non-empty string or list of strings.")


def read_non_empty_file(path: Path | None) -> str | None:
    """Read UTF-8 text from *path*, returning None if missing or whitespace-only."""
    if path is None or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    return text or None


def iter_json_lines(path: Path) -> Iterator[dict[str, Any]]:
    """Yield parsed JSON object dicts from JSONL file *path*, ignoring non-JSON lines."""
    if not path.is_file():
        return
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj


# These settings belong to a single invocation, never to a parent CLI session.
WORKER_SESSION_ENV = (
    "DSH_RUN_RESUME", "DSH_RUN_SESSION_ID", "DSH_MODEL", "DSH_EFFORT", "AGY_EFFORT",
)


@dataclass
class StreamJsonState:
    """Accumulate one run without sharing state between adapter invocations."""

    session_id: str | None = None
    usage: dict[str, Any] | None = None
    chunks: list[str] = field(default_factory=list)
    result_msg: str | None = None


class StreamJsonCliAdapter:
    """Shared command construction and stream-json output handling for Gemini-style CLIs."""

    supported_sandboxes = ("workspace-write", "read-only")
    supports_resume = True
    default_executable: tuple[str, ...]
    mode_flag = "--approval-mode"
    write_mode = "auto_edit"
    prompt_via_stdin = False
    effort_flag: str | None = None
    effort_env_var: str | None = None
    env_unset: tuple[str, ...] = ()
    fallback_to_plain_events = False

    def _sandbox_flags(
        self,
        sandbox: str,
        backend_config: Mapping[str, Any] | None,
    ) -> list[str]:
        validate_sandbox(sandbox)
        use_container = (backend_config or {}).get("use_container_sandbox", True)
        if type(use_container) is not bool:
            raise AdapterError("Adapter 'use_container_sandbox' must be a boolean.")
        if sandbox == "read-only":
            return [self.mode_flag, "plan"]
        flags = ["--sandbox"] if use_container else []
        return [*flags, self.mode_flag, self.write_mode]

    def _validate_extra_args(self, extra_args: Sequence[str]) -> tuple[str, ...]:
        return validate_extra_args(extra_args)

    def _build_command(
        self,
        *,
        prompt: str,
        sandbox: str,
        model: str | None,
        effort: str | None,
        extra_args: Sequence[str],
        backend_config: Mapping[str, Any] | None,
        session_id: str | None = None,
    ) -> AdapterCommand:
        safe_extra = self._validate_extra_args(extra_args)
        argv = resolve_executable_list(self.default_executable, backend_config)
        if session_id is not None:
            argv.extend(["--resume", session_id])
        argv.extend(["--input-format", "text"] if self.prompt_via_stdin else ["-p", prompt])
        argv.extend(["--output-format", "stream-json"])
        argv.extend(self._sandbox_flags(sandbox, backend_config))
        if model:
            argv.extend(["--model", model])
        if self.effort_flag and effort:
            argv.extend([self.effort_flag, effort])
        argv.extend(safe_extra)
        overrides = {self.effort_env_var: effort} if self.effort_env_var and effort else {}
        return AdapterCommand(
            argv=tuple(argv), stdin_text=prompt if self.prompt_via_stdin else None,
            env_overrides=overrides, env_unset=self.env_unset,
        )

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
        return self._build_command(
            prompt=prompt, sandbox=sandbox, model=model, effort=effort,
            extra_args=extra_args, backend_config=backend_config,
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
        return self._build_command(
            prompt=prompt, sandbox=sandbox, model=model, effort=effort,
            extra_args=extra_args, backend_config=backend_config, session_id=session_id,
        )

    def _handle_event(self, ev: dict[str, Any], state: StreamJsonState) -> None:
        ev_type = ev.get("type")
        if ev_type == "init" and isinstance(ev.get("session_id"), str):
            state.session_id = ev["session_id"]
        elif ev_type == "message":
            role = ev.get("role")
            if role in (None, "assistant", "model"):
                text = ev.get("content") or ev.get("text")
                if isinstance(text, str) and text:
                    state.chunks.append(text)
        elif ev_type == "result":
            stats = ev.get("stats") or ev.get("usage")
            if isinstance(stats, dict):
                state.usage = stats
            for key in ("response", "result", "text"):
                val = ev.get(key)
                if isinstance(val, str) and val.strip():
                    state.result_msg = val.strip()
                    break

    def parse_events(
        self,
        events_path: Path,
        last_message_path: Path | None = None,
    ) -> ParsedRunResult:
        state = StreamJsonState()
        saw_json_events = False
        for ev in iter_json_lines(events_path):
            saw_json_events = True
            self._handle_event(ev, state)

        file_msg = read_non_empty_file(last_message_path)
        message = file_msg or state.result_msg or "".join(state.chunks).strip() or None
        if self.fallback_to_plain_events and not message and not saw_json_events:
            message = read_non_empty_file(events_path)
        return ParsedRunResult(session_id=state.session_id, usage=state.usage, last_message=message)
