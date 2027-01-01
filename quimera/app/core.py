"""Composição fina de `QuimeraApp`."""

import sys  # noqa: F401
from pathlib import Path
from typing import Any

from .bootstrap import AppAssembler, AppOptions
from .bootstrap.wiring import normalize_agent_name  # noqa: F401
from .core_facade import CoreFacadeMixin
from .runtime_state import AppRuntimeState
from .turn import TurnManager
from .worker import ChatWorker
from .chat_processor import run_chat_loop
from .. import profiles  # noqa: F401
from ..domain.task_states import Visibility
from ..profiles.base import ProfileRegistry
from ..session_paths import SessionPaths
from ..workspace import Workspace


class QuimeraApp(CoreFacadeMixin):
    """Orquestra comandos locais, roteamento entre agentes e ciclo da sessão."""

    # Construído pelo AppAssembler; declarado aqui para expor a API do objeto
    # sem depender de getattr dinâmico no pacote quimera.app.
    tool_executor: Any

    _SESSION_LOG_DISPLAY_MAX_CHARS = 96

    def __init__(
        self,
        cwd: Path,
        debug: bool = False,
        history_window: int | None = None,
        agents: list | None = None,
        threads: int = 1,
        idle_timeout_seconds: int | None = None,
        max_execution_hours: float | None = None,
        visibility: Visibility = Visibility.SUMMARY,
        theme: str | None = None,
        workspace: Workspace | None = None,
        auto_approve_mutations: bool = False,
        profile_registry: ProfileRegistry | None = None,
        renderer_override=None,
        input_gate_factory=None,
        session_mode: str = "interactive",
    ):
        """Inicializa uma instância de QuimeraApp montando os bundles via `AppAssembler`."""
        workspace = workspace or Workspace(cwd)
        session_paths = SessionPaths(workspace)
        opts = AppOptions(
            workspace=workspace,
            session_paths=session_paths,
            debug=debug,
            history_window=history_window,
            agents=agents,
            threads=threads,
            idle_timeout_seconds=idle_timeout_seconds,
            max_execution_hours=max_execution_hours,
            visibility=visibility,
            theme=theme,
            auto_approve_mutations=auto_approve_mutations,
            profile_registry=profile_registry,
            renderer_override=renderer_override,
            input_gate_factory=input_gate_factory,
            session_mode=session_mode,
        )
        self._execution_mode_state = self._create_execution_mode_state()
        self.internal_mcp_server = None
        self.mcp_socket_path = None
        self.mcp_http_url = None
        # runtime_state precisa existir antes do assembler: builders de sessão
        # (AppInputServices) capturam seus setters durante a montagem.
        self.runtime_state = AppRuntimeState()
        AppAssembler().assemble(opts, self)

    def run(self):
        """Executa o loop interativo do chat multiagente."""
        run_chat_loop(
            self,
            chat_worker_cls=ChatWorker,
            turn_manager_cls=TurnManager,
        )
