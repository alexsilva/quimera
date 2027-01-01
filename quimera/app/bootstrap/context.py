"""Opções de construção de `QuimeraApp` (parâmetros do `__init__` atual)."""
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ...domain.task_states import Visibility
from ...profiles.base import ProfileRegistry
from ...session_paths import SessionPaths
from ...workspace import Workspace


@dataclass(frozen=True)
class AppOptions:
    """Parâmetros imutáveis recebidos por `QuimeraApp.__init__`."""

    workspace: Workspace
    session_paths: SessionPaths
    debug: bool = False
    history_window: int | None = None
    agents: list | None = None
    threads: int = 1
    idle_timeout_seconds: int | None = None
    max_execution_hours: float | None = None
    visibility: Visibility = Visibility.SUMMARY
    theme: str | None = None
    auto_approve_mutations: bool = False
    profile_registry: ProfileRegistry | None = None
    renderer_override: object = None
    input_gate_factory: Callable[..., Any] | None = None
    #: ``interactive`` (chat) ou ``headless`` (``quimera --prompt``); ver
    #: ``quimera.storage``.
    session_mode: str = "interactive"
