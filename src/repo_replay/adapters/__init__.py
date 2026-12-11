"""Agent adapter interfaces and registry."""

from __future__ import annotations

from repo_replay.adapters._common import AdapterContext, AdapterResult, BaseAdapter
from repo_replay.adapters.antigravity import AntigravityAdapter
from repo_replay.adapters.claude import ClaudeAdapter
from repo_replay.adapters.codex import CodexAdapter
from repo_replay.adapters.generic import GenericAdapter
from repo_replay.adapters.opencode import OpenCodeAdapter
from repo_replay.adapters.scripted import ScriptedAdapter

_ADAPTER_CLASSES: dict[str, type[BaseAdapter]] = {
    "antigravity": AntigravityAdapter,
    "claude": ClaudeAdapter,
    "codex": CodexAdapter,
    "generic": GenericAdapter,
    "opencode": OpenCodeAdapter,
    "scripted": ScriptedAdapter,
}


def list_adapters() -> list[str]:
    """Return sorted names of all registered agent adapters."""
    return sorted(_ADAPTER_CLASSES.keys())


def get_adapter(name: str) -> BaseAdapter:
    """Instantiate a registered adapter by name."""
    key = (name or "").strip().lower()
    cls = _ADAPTER_CLASSES.get(key)
    if cls is None:
        raise ValueError(
            f"Unknown adapter '{name}'. Available adapters: {', '.join(list_adapters())}"
        )
    return cls()


__all__ = [
    "AdapterContext",
    "AdapterResult",
    "AntigravityAdapter",
    "BaseAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "GenericAdapter",
    "OpenCodeAdapter",
    "ScriptedAdapter",
    "get_adapter",
    "list_adapters",
]
