"""Layered cross-agent memory module (`memory`)."""

from __future__ import annotations


class MemoryError(RuntimeError):
    """Base error for layered memory operations."""


__all__ = ["MemoryError"]
