"""Backend CLI adapter registry for `collab`."""

from __future__ import annotations

from agent_workshop.collab.adapters.base import (
    AdapterCommand,
    AdapterError,
    BackendAdapter,
    ParsedRunResult,
)
from agent_workshop.collab.adapters.antigravity import AntigravityAdapter
from agent_workshop.collab.adapters.codex import CodexAdapter
from agent_workshop.collab.adapters.dsh import DshAdapter
from agent_workshop.collab.adapters.gemini import GeminiAdapter
from agent_workshop.collab.adapters.generic import GenericAdapter

_REGISTRY: dict[str, BackendAdapter] = {
    "antigravity": AntigravityAdapter(),
    "codex": CodexAdapter(),
    "dsh": DshAdapter(),
    "gemini": GeminiAdapter(),
    "generic": GenericAdapter(),
}


def list_adapters() -> tuple[str, ...]:
    """Return sorted registered backend adapter names."""
    return tuple(sorted(_REGISTRY))


def get_adapter(name: str) -> BackendAdapter:
    """Lookup a registered backend adapter by *name*."""
    key = name.strip().lower()
    adapter = _REGISTRY.get(key)
    if adapter is None:
        available = ", ".join(list_adapters())
        raise AdapterError(f"Unknown backend adapter {name!r}; available: {available}.")
    return adapter


__all__ = [
    "AdapterCommand",
    "AdapterError",
    "AntigravityAdapter",
    "BackendAdapter",
    "CodexAdapter",
    "DshAdapter",
    "GeminiAdapter",
    "GenericAdapter",
    "ParsedRunResult",
    "get_adapter",
    "list_adapters",
]
