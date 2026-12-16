"""Antigravity CLI (`agy`) backend adapter."""

from typing import Any, Sequence

from agent_workshop.collab.adapters.base import (
    WORKER_SESSION_ENV,
    StreamJsonCliAdapter,
    StreamJsonState,
)
from agent_workshop.collab.policy import PolicyError


class AntigravityAdapter(StreamJsonCliAdapter):
    """Use plain agy output only when the CLI emitted no JSON events."""

    name = "antigravity"
    default_executable = ("agy",)
    mode_flag = "--mode"
    write_mode = "accept-edits"
    prompt_via_stdin = True
    effort_flag = "--effort"
    effort_env_var = "AGY_EFFORT"
    env_unset = WORKER_SESSION_ENV
    fallback_to_plain_events = True

    def _validate_extra_args(self, extra_args: Sequence[str]) -> tuple[str, ...]:
        safe_extra = super()._validate_extra_args(extra_args)
        for arg in safe_extra:
            flag = arg.strip().partition("=")[0]
            if flag in (self.mode_flag, "-p", "--prompt"):
                raise PolicyError(f"Forbidden CLI argument {flag!r} violates safety policy.")
        return safe_extra

    def _handle_event(self, ev: dict[str, Any], state: StreamJsonState) -> None:
        event = ev.get("event")
        if event == "init":
            if isinstance(ev.get("conversation_id"), str):
                state.session_id = ev["conversation_id"]
        elif event == "step_update":
            step = ev.get("step_update")
            if isinstance(step, dict) and step.get("step_type") == "agent_response":
                delta = step.get("text_delta")
                if isinstance(delta, str) and delta:
                    state.chunks.append(delta)
        elif event == "result":
            result = ev.get("result")
            if not isinstance(result, dict):
                return
            if state.session_id is None and isinstance(result.get("conversation_id"), str):
                state.session_id = result["conversation_id"]
            if isinstance(result.get("usage"), dict):
                state.usage = result["usage"]
            response = result.get("response")
            if isinstance(response, str) and response.strip():
                state.result_msg = response.strip()
        else:
            super()._handle_event(ev, state)
