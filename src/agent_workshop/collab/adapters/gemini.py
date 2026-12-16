"""Gemini CLI backend adapter."""

from agent_workshop.collab.adapters.base import StreamJsonCliAdapter


class GeminiAdapter(StreamJsonCliAdapter):
    """Adapter for headless ``gemini`` CLI (``stream-json`` + ``--resume``)."""

    name = "gemini"
    default_executable = ("gemini",)
