"""Pool de executores de tasks: lifecycle, dispatch de background e aprovação.

Extraído de ``AppTaskServices`` na Fase 4 da refatoração arquitetural
(PLAN_APP_CORE_REFACTOR.md). Agrupa responsabilidades de lifecycle dos
executores, dispatch assíncrono de background e gerenciamento de
aprovação automática de tools para tasks.
"""

from __future__ import annotations

import logging
import re
import threading
import weakref
from collections.abc import Iterable
from typing import Any, Callable

from ..agents import AgentClient
from ..agents.capabilities import get_pause_idle_if, is_user_cancelled, share_cancel_event
from ..app.agent_call_service import DEFAULT_MAX_RATE_LIMIT_WAIT
from ..app.dispatch import AppDispatchServices, DispatchDependencies
from ..runtime.approval import ApprovalManager
from ..runtime.config import ToolRuntimeConfig
from ..runtime.executor import ToolExecutor
from .approval_policy import TaskApprovalPolicy
from .executor import create_executor
from .runner import TaskRunner
from .failover import TaskFailoverPolicy
from .repository import TaskRepository
from .reviewer import TaskReviewer
from ..runtime.tools.todo import TodoRegistry
from ..modes import read_only_mode
from ..workflows.execution import WorkflowTaskHooks
from ..workflows.models import WorkflowLimits
from ..workflows.repository import WorkflowRepository


_BACKGROUND_AGENT_TIMEOUT_SECONDS = 120
# delegation_id das execuções/revisões de tasks: identifica a task a que a run pertence.
_TASK_RUN_ID = re.compile(r"^task-(?:review-)?(\d+)$")

_logger = logging.getLogger(__name__)


class _BackgroundMetricsView:
    """Contrato mínimo exigido por SessionMetricsService: expõe ``session_state``."""

    def __init__(self, get_session_state: Callable[[], Any]) -> None:
        self._get_session_state = get_session_state

    @property
    def session_state(self):
        return self._get_session_state()


class _BackgroundDispatchPerCall:
    """Proxy que cria dispatch/AgentClient/ToolExecutor isolados para cada chamada."""

    def __init__(
        self,
        owner: "TaskExecutorPool",
        *,
        auto_approve_task_tools: bool = False,
        rate_limit_unavailable: bool = False,
    ) -> None:
        """``rate_limit_unavailable``: execução/revisão de task não espera rate
        limit; o agente sem cota sai da rotação na hora e a task segue com outro."""
        self._owner = owner
        self._auto_approve_task_tools = auto_approve_task_tools
        self._rate_limit_unavailable = rate_limit_unavailable

    def delegate(self, target_agent: str, **kwargs):
        delegation = kwargs.get("delegation")
        read_only = isinstance(delegation, dict) and delegation.get("read_only") is True
        background_dispatch = self._owner._create_background_dispatch_services(
            execution_mode_override=(
                read_only_mode(self._owner.get_execution_mode()) if read_only else None
            ),
            rate_limit_unavailable=self._rate_limit_unavailable,
        )
        if background_dispatch is None:
            fallback_delegate = self._owner._delegate if self._owner._allow_delegate_fallback else None
            if fallback_delegate is not None:
                return fallback_delegate(target_agent, **kwargs)
            raise RuntimeError("dispatch de background indisponível para task")
        if background_dispatch is self._owner.get_dispatch_services():
            raise RuntimeError("dispatch de background indisponível para task")
        approval_handler = getattr(
            getattr(background_dispatch, "_tool_executor_override", None),
            "approval_handler",
            None,
        )
        if self._auto_approve_task_tools:
            self._owner._enable_task_tool_auto_approval(target_agent, approval_handler=approval_handler)
        task_id = _task_id_of(kwargs.get("delegation"))
        client = getattr(background_dispatch, "_agent_client_override", None)
        try:
            if task_id is not None and client is not None:
                if not self._owner._track_task_run(task_id, client):
                    # Cancelada entre o claim e o dispatch: o agente não chega a rodar.
                    return None
            return background_dispatch.delegate(target_agent, **kwargs)
        finally:
            if task_id is not None and client is not None:
                self._owner._untrack_task_run(task_id, client)
            if self._auto_approve_task_tools:
                self._owner._disable_task_tool_auto_approval(target_agent, approval_handler=approval_handler)
            close = getattr(background_dispatch, "close", None)
            if callable(close):
                close()


def _task_id_of(delegation: Any) -> int | None:
    """Id da task cuja execução/revisão a delegação representa (None para outras delegações)."""
    if not isinstance(delegation, dict):
        return None
    match = _TASK_RUN_ID.match(str(delegation.get("delegation_id") or ""))
    return int(match.group(1)) if match else None


class TaskExecutorPool:
    """Pool de executores de tasks: lifecycle, dispatch de background e aprovação.

    Encapsula a criação/parada de executores assíncronos, o dispatch de
    background isolado e o gerenciamento de aprovação automática de tools.
    """

    def __init__(
        self,
        *,
        task_executor_factory: Callable[..., Any] = create_executor,
        agent_pool: Any = None,
        get_active_agents: Callable[[], list[Any]] | None = None,
        get_available_agents: Callable[[], list[Any]] | None = None,
        workspace: Any = None,
        get_workspace: Callable[[], Any] | None = None,
        session_paths: Any = None,
        renderer: Any = None,
        get_renderer: Callable[[], Any] | None = None,
        input_gate: Any = None,
        get_input_gate: Callable[[], Any] | None = None,
        event_sink: Any = None,
        get_event_sink: Callable[[], Any] | None = None,
        agent_run_sink: Any = None,
        get_agent_run_sink: Callable[[], Any] | None = None,
        agent_client: Any = None,
        get_agent_client: Callable[[], Any] | None = None,
        visibility: Any = None,
        get_visibility: Callable[[], Any] | None = None,
        auto_approve_mutations: bool = False,
        get_auto_approve_mutations: Callable[[], bool] | None = None,
        system_layer: Any = None,
        get_system_layer: Callable[[], Any] | None = None,
        get_dispatch_tool_executor: Callable[[], ToolExecutor | None] | None = None,
        get_dispatch_services: Callable[[], Any] | None = None,
        get_approval_handler: Callable[[], Any] | None = None,
        set_approval_handler: Callable[[Any], None] | None = None,
        get_agent_profile: Callable[[str], Any] | None = None,
        get_workflow_limits: Callable[[], WorkflowLimits] | None = None,
        session_state: Any = None,
        get_session_state: Callable[[], Any] | None = None,
        get_execution_mode: Callable[[], Any] | None = None,
        record_tool_event: Callable[..., None] | None = None,
        get_record_tool_event: Callable[[], Callable[..., None] | None] | None = None,
        record_failure: Callable[[str], None] | None = None,
        get_record_failure: Callable[[], Callable[[str], None] | None] | None = None,
        record_success: Callable[[str], None] | None = None,
        get_record_success: Callable[[], Callable[[str], None] | None] | None = None,
        record_rate_limited: Callable[[str, float | None], None] | None = None,
        show_muted_message: Callable[[str], None] | None = None,
        get_show_muted_message: Callable[[], Callable[[str], None] | None] | None = None,
        session_metrics: Any = None,
        get_session_metrics: Callable[[], Any] | None = None,
        get_debug_prompt_metrics: Callable[[], bool] | None = None,
        redisplay_prompt: Callable[[], None] | None = None,
        get_redisplay_prompt: Callable[[], Callable[[], None] | None] | None = None,
        output_lock: Any = None,
        get_output_lock: Callable[[], Any] | None = None,
        counter_lock: Any = None,
        get_counter_lock: Callable[[], Any] | None = None,
        shared_state_lock: Any = None,
        get_shared_state_lock: Callable[[], Any] | None = None,
        get_session_services: Callable[[], Any] | None = None,
        max_retries: int = 2,
        retry_backoff_seconds: int = 1,
        get_rate_limit_backoff_seconds: Callable[[], int] | None = None,
        get_workspace_policy: Callable[[], Any] | None = None,
        parse_response: Callable[[Any], tuple[Any, Any, Any, Any]] | None = None,
        classify_task_execution_result: Callable[[str | None], tuple[bool, str]] | None = None,
        classify_task_review_result: Callable[[str | None], tuple[bool, str, str]] | None = None,
        delegate: Callable[..., Any] | None = None,
        allow_delegate_fallback: bool = False,
        approval_owner_id: int | None = None,
        # Accessors from protocol service
        get_prompt_builder: Callable[[], Any] | None = None,
        get_history: Callable[[], Any] | None = None,
        get_shared_state: Callable[[], Any] | None = None,
    ) -> None:
        self._task_executor_factory = task_executor_factory
        self._agent_pool = agent_pool
        self._get_active_agents = get_active_agents
        self._get_available_agents = get_available_agents
        self._workspace = workspace
        self._get_workspace = get_workspace
        self._session_paths = session_paths
        self._renderer = renderer
        self._get_renderer = get_renderer
        self._input_gate = input_gate
        self._get_input_gate = get_input_gate
        self._event_sink = event_sink
        self._get_event_sink = get_event_sink
        self._agent_run_sink = agent_run_sink
        self._get_agent_run_sink = get_agent_run_sink
        self._agent_client = agent_client
        self._get_agent_client = get_agent_client
        self._visibility = visibility
        self._get_visibility = get_visibility
        self._auto_approve_mutations = auto_approve_mutations
        self._get_auto_approve_mutations = get_auto_approve_mutations
        self._system_layer = system_layer
        self._get_system_layer = get_system_layer
        self._get_dispatch_tool_executor = get_dispatch_tool_executor
        self._get_dispatch_services = get_dispatch_services
        self._get_approval_handler = get_approval_handler
        self._set_approval_handler = set_approval_handler
        self._get_agent_profile = get_agent_profile
        self._get_workflow_limits = get_workflow_limits or WorkflowLimits
        self._session_state = session_state
        self._get_session_state_fn = get_session_state
        self._get_execution_mode = get_execution_mode
        self._record_tool_event = record_tool_event
        self._get_record_tool_event = get_record_tool_event
        self._record_failure = record_failure
        self._get_record_failure = get_record_failure
        self._record_success = record_success
        self._get_record_success = get_record_success
        self._record_rate_limited = record_rate_limited
        self._show_muted_message = show_muted_message
        self._get_show_muted_message = get_show_muted_message
        self._session_metrics = session_metrics
        self._get_session_metrics = get_session_metrics
        self._get_debug_prompt_metrics = get_debug_prompt_metrics
        self._redisplay_prompt = redisplay_prompt
        self._get_redisplay_prompt = get_redisplay_prompt
        self._output_lock = output_lock
        self._get_output_lock = get_output_lock
        self._counter_lock = counter_lock
        self._get_counter_lock = get_counter_lock
        self._shared_state_lock = shared_state_lock
        self._get_shared_state_lock = get_shared_state_lock
        self._get_session_services = get_session_services
        self._max_retries = max_retries
        self._retry_backoff_seconds = retry_backoff_seconds
        self._get_rate_limit_backoff_seconds = get_rate_limit_backoff_seconds
        self._get_workspace_policy = get_workspace_policy
        self._parse_response = parse_response
        self._classify_task_execution_result = classify_task_execution_result
        self._classify_task_review_result = classify_task_review_result
        self._delegate = delegate
        self._allow_delegate_fallback = allow_delegate_fallback
        self._get_prompt_builder_fn = get_prompt_builder
        self._get_history_fn = get_history
        self._get_shared_state_fn = get_shared_state
        self._get_session_state_fn = get_session_state
        self._approval_policy = TaskApprovalPolicy(
            get_approval_handler=self.get_approval_handler,
            owner_id=approval_owner_id if approval_owner_id is not None else id(self),
        )
        # Mutable state
        self._task_executors_ref: list[Any] | None = None
        self._task_executors_getter: Callable[[], list[Any]] | None = None
        self._task_executors_setter: Callable[[list[Any]], None] | None = None
        self._current_job_id_value: Any = None
        self._current_job_id_getter: Callable[[], Any] | None = None
        self._background_dispatch_services: Any = None
        # Clients isolados vivos (delegações/tasks); alvo de propagação de cancel.
        self._background_agent_clients: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._background_clients_lock = threading.Lock()
        self._background_shutdown = False
        # Execuções vivas por task: permitem cancelar só as de um workflow.
        self._task_runs: dict[int, list[Any]] = {}
        # Tasks com execuções canceladas (terminal): barra runs que começariam depois.
        self._cancelled_task_runs: set[int] = set()
        self._approval_handler: Any = None
        self._dispatch_tool_executor: ToolExecutor | None = None
        self._dispatch_services: Any = None

    # ── Lifecycle: setup/stop ──────────────────────────────────────────

    def setup_task_executors(self, claim_gate=None, *, task_executors=None, task_executors_getter=None, task_executors_setter=None, current_job_id=None, current_job_id_getter=None):
        """Inicializa executores assíncronos para tasks humanas."""
        with self._background_clients_lock:
            self._background_shutdown = False
        self._task_executors_ref = task_executors
        self._task_executors_getter = task_executors_getter
        self._task_executors_setter = task_executors_setter
        self._current_job_id_value = current_job_id
        self._current_job_id_getter = current_job_id_getter
        failover_policy = self._build_task_failover_policy()
        task_execution_service = self._build_task_execution_service(failover_policy)
        task_review_service = self._build_task_review_service(failover_policy)
        repository = self._build_task_repository()
        job_id = self._current_job_id()
        executors = []
        for agent in self._agent_pool_agents():
            executor = self._task_executor_factory(
                agent,
                task_execution_service.handler_for(agent),
                job_id=job_id,
                repository=repository,
            )
            if hasattr(executor, "set_review_eligibility"):
                executor.set_review_eligibility(
                    lambda agent_name=agent: failover_policy.is_operational_review_agent(agent_name)
                )
            if agent in failover_policy.review_agents_for():
                executor.set_review_handler(task_review_service.handler_for(agent))
            if hasattr(executor, "set_claim_gate"):
                executor.set_claim_gate(
                    self._claim_gate_for(agent, failover_policy, claim_gate)
                )
            executors.append(executor)

        def _wake_peers() -> None:
            for peer in executors:
                wake = getattr(peer, "wake", None)
                if callable(wake):
                    wake()

        for executor in executors:
            if hasattr(executor, "set_peer_wake"):
                executor.set_peer_wake(_wake_peers)
            executor.start()
        self._replace_task_executors(executors)

    @staticmethod
    def _claim_gate_for(agent: str, failover_policy: TaskFailoverPolicy, claim_gate):
        """Gate de claim do executor de ``agent``: só reivindica enquanto estiver disponível.

        Um agente suspenso do pool (``AgentFailureTracker`` após falhas seguidas)
        mantém o executor vivo; sem este gate ele continuava reivindicando tasks
        livres e falhando em segundos, consumindo as tentativas de workflows.
        Vencido o prazo da suspensão, o mesmo gate volta a liberá-lo.
        """

        def _allowed() -> bool:
            if not failover_policy.is_available(agent):
                return False
            return claim_gate is None or bool(claim_gate())

        return _allowed

    def stop_task_executors(self):
        """Interrompe todos os executores de tasks em segundo plano."""
        self.shutdown_background_work()
        for executor in self._task_executors():
            try:
                executor.stop()
            except KeyboardInterrupt:
                pass
            except Exception as exc:
                _logger.warning("parar o executor de tasks falhou: %s", exc, exc_info=True)
        background_dispatch = self._background_dispatch_services
        if background_dispatch is not None:
            try:
                background_dispatch.close()
            except Exception as exc:
                _logger.warning("fechar o dispatch em background falhou: %s", exc, exc_info=True)
        job_id = self._current_job_id()
        if job_id is not None:
            TodoRegistry.cleanup(job_id)

    # ── Tool executor building ─────────────────────────────────────────

    def build_tool_executor(
        self,
        require_approval_for_mutations: bool = True,
        *,
        register_as_primary: bool = True,
        allow_ask_user: bool = True,
    ) -> ToolExecutor:
        """Cria o executor de ferramentas com configuração padrão."""
        renderer = self.get_renderer()
        input_gate = self.get_input_gate()
        workspace = self.get_workspace()
        rt_config = ToolRuntimeConfig(
            workspace=workspace,
            session_paths=self._session_paths,
            require_approval_for_mutations=require_approval_for_mutations,
            allow_ask_user=allow_ask_user,
            workspace_policy=self._get_workspace_policy() if self._get_workspace_policy else None,
        )
        approval_handler = ApprovalManager(
            rt_config,
            renderer=renderer,
            input_gate=input_gate,
        )
        if register_as_primary:
            self._approval_handler = approval_handler
            if self._set_approval_handler is not None:
                self._set_approval_handler(approval_handler)
        return ToolExecutor(
            config=rt_config,
            approval_handler=approval_handler,
        )

    # ── Cancelamento de dispatch de background ─────────────────────────

    @staticmethod
    def _register_parallel_cancel_handle(background_dispatch, cancel_handle) -> None:
        """Vincula timeout do step ao AgentClient de background, quando suportado."""
        register = getattr(cancel_handle, "register", None)
        if not callable(register):
            return
        get_agent_client = getattr(background_dispatch, "_get_agent_client", None)
        agent_client = get_agent_client() if callable(get_agent_client) else None
        cancel = getattr(agent_client, "cancel_active_work", None)
        if callable(cancel):
            register(cancel)

    # ── Bind methods ───────────────────────────────────────────────────

    def bind_dispatch_services(self, dispatch_services) -> None:
        """Vincula serviços de dispatch ao bootstrap."""
        self._dispatch_services = dispatch_services

    def bind_dispatch_tool_executor(self, tool_executor: ToolExecutor | None) -> None:
        """Vincula o ToolExecutor primário após sua criação."""
        self._dispatch_tool_executor = tool_executor

    def bind_primary_approval_handler(self, approval_handler) -> None:
        """Vincula o approval handler primário após o bootstrap."""
        self._approval_handler = approval_handler

    # ── Accessor methods (used by proxy and facade) ────────────────────

    def get_prompt_builder(self):
        return self._get_prompt_builder_fn() if self._get_prompt_builder_fn else None

    def get_renderer(self):
        if self._renderer is not None:
            return self._renderer
        return self._get_renderer() if self._get_renderer else None

    def get_input_gate(self):
        if self._input_gate is not None:
            return self._input_gate
        return self._get_input_gate() if self._get_input_gate else None

    def get_event_sink(self):
        if self._event_sink is not None:
            return self._event_sink
        return self._get_event_sink() if self._get_event_sink else None

    def get_agent_run_sink(self):
        if self._agent_run_sink is not None:
            return self._agent_run_sink
        return self._get_agent_run_sink() if self._get_agent_run_sink else None

    def get_agent_profile(self, agent_name):
        return self._get_agent_profile(agent_name) if self._get_agent_profile else None

    def get_workspace(self):
        if self._workspace is not None:
            return self._workspace
        return self._get_workspace() if self._get_workspace else None

    def get_history(self):
        if self._session_state is not None:
            return self._session_state.history
        return self._get_history_fn() if self._get_history_fn else []

    def get_shared_state(self):
        if self._session_state is not None:
            return self._session_state.shared_state
        return self._get_shared_state_fn() if self._get_shared_state_fn else None

    def get_execution_mode(self):
        return self._get_execution_mode() if self._get_execution_mode else None

    def get_session_state(self):
        if self._session_state is not None:
            return self._session_state.session_meta
        return self._get_session_state_fn() if self._get_session_state_fn else None

    def get_record_failure(self):
        if self._record_failure is not None:
            return self._record_failure
        return self._get_record_failure() if self._get_record_failure else None

    def get_record_success(self):
        if self._record_success is not None:
            return self._record_success
        return self._get_record_success() if self._get_record_success else None

    def get_record_tool_event(self):
        if self._record_tool_event is not None:
            return self._record_tool_event
        return self._get_record_tool_event() if self._get_record_tool_event else None

    def get_show_muted_message(self):
        if self._show_muted_message is not None:
            return self._show_muted_message
        return self._get_show_muted_message() if self._get_show_muted_message else None

    def get_session_metrics(self):
        if self._session_metrics is not None:
            return self._session_metrics
        return self._get_session_metrics() if self._get_session_metrics else None

    def get_redisplay_prompt(self):
        if self._redisplay_prompt is not None:
            return self._redisplay_prompt
        return self._get_redisplay_prompt() if self._get_redisplay_prompt else None

    def get_output_lock(self):
        if self._output_lock is not None:
            return self._output_lock
        return self._get_output_lock() if self._get_output_lock else None

    def get_counter_lock(self):
        if self._counter_lock is not None:
            return self._counter_lock
        return self._get_counter_lock() if self._get_counter_lock else None

    def get_shared_state_lock(self):
        if self._shared_state_lock is not None:
            return self._shared_state_lock
        return self._get_shared_state_lock() if self._get_shared_state_lock else None

    def get_agent_client(self):
        if self._agent_client is not None:
            return self._agent_client
        return self._get_agent_client() if self._get_agent_client else None

    def get_visibility(self):
        if self._visibility is not None:
            return self._visibility
        return self._get_visibility() if self._get_visibility else None

    def get_system_layer(self):
        if self._system_layer is not None:
            return self._system_layer
        return self._get_system_layer() if self._get_system_layer else None

    def get_auto_approve_mutations(self) -> bool:
        if self._get_auto_approve_mutations is not None:
            return bool(self._get_auto_approve_mutations())
        return bool(self._auto_approve_mutations)

    def get_dispatch_services(self):
        if self._dispatch_services is not None:
            return self._dispatch_services
        return self._get_dispatch_services() if self._get_dispatch_services else None

    def get_approval_handler(self):
        if self._approval_handler is not None:
            return self._approval_handler
        if self._get_approval_handler:
            return self._get_approval_handler()
        return None

    # ── Internal methods ───────────────────────────────────────────────

    def _current_job_id(self):
        if self._current_job_id_value is not None:
            return self._current_job_id_value
        return self._current_job_id_getter() if self._current_job_id_getter else None

    def _agent_pool_agents(self) -> list[Any]:
        if self._get_active_agents is not None:
            return list(self._get_active_agents() or [])
        if self._agent_pool is not None:
            return list(getattr(self._agent_pool, "agents", []) or [])
        return []

    def _available_agents(self) -> list[Any]:
        """Membros do pool fora de suspensão: os únicos que reivindicam trabalho agora."""
        if self._get_available_agents is not None:
            return list(self._get_available_agents() or [])
        return self._agent_pool_agents()

    def _task_executors(self) -> list[Any]:
        if self._task_executors_ref is not None:
            return list(self._task_executors_ref)
        return list(self._task_executors_getter() or []) if self._task_executors_getter else []

    def _replace_task_executors(self, executors: list[Any]) -> None:
        if self._task_executors_ref is not None:
            self._task_executors_ref.clear()
            self._task_executors_ref.extend(executors)
            return
        if self._task_executors_setter is not None:
            self._task_executors_setter(executors)

    def _delegate_call(self):
        if self._delegate is not None:
            return self._delegate
        dispatch_services = self.get_dispatch_services()
        if dispatch_services is not None:
            return dispatch_services.delegate
        raise RuntimeError("TaskExecutorPool.dispatch_services não foi associado")

    def _was_user_cancelled(self) -> bool:
        agent_client = self.get_agent_client()
        return is_user_cancelled(agent_client)

    def _background_was_user_cancelled(self) -> bool:
        return False

    def _build_background_tool_executor(self) -> ToolExecutor | None:
        if self.get_workspace() is None:
            return None
        return self.build_tool_executor(
            require_approval_for_mutations=not self.get_auto_approve_mutations(),
            register_as_primary=False,
            allow_ask_user=False,
        )

    def _get_background_tool_executor(self) -> ToolExecutor | None:
        background_dispatch = self._background_dispatch_services
        if background_dispatch is not None:
            executor = getattr(background_dispatch, "_tool_executor_override", None)
            if executor is not None:
                return executor
        return self._build_background_tool_executor()

    def _create_background_dispatch_services(
        self,
        *,
        cancel_checker_override=None,
        cancel_event: threading.Event | None = None,
        execution_mode_override=None,
        rate_limit_unavailable: bool = False,
    ):
        """Dispatch isolado; ``rate_limit_unavailable`` troca a espera do rate limit
        curto pela suspensão imediata do agente (``record_rate_limited``)."""
        with self._background_clients_lock:
            if self._background_shutdown:
                return None
        renderer = self.get_renderer()
        workspace = self.get_workspace()
        if renderer is None or workspace is None:
            return None

        chat_agent_client = self.get_agent_client()
        if chat_agent_client is None:
            return None
        background_timeout = getattr(chat_agent_client, "idle_timeout", None)
        if background_timeout is None or not isinstance(background_timeout, (int, float)) or background_timeout <= 0:
            background_timeout = _BACKGROUND_AGENT_TIMEOUT_SECONDS
        max_execution_seconds = getattr(
            chat_agent_client, "max_execution_seconds", None
        )
        _muted = self.get_show_muted_message()
        session_state = self.get_session_state()
        # Herda o probe escopado do client do chat quando disponível; o novo
        # client recebe um mcp_client_id próprio, então chamadas MCP de um
        # agente não pausam o idle de outro. Clients legados/fakes continuam
        # herdando o callback diretamente.
        mcp_pending_probe = getattr(chat_agent_client, "mcp_pending_probe", None)
        if callable(mcp_pending_probe):
            inherited_pause_idle_if = getattr(chat_agent_client, "_pause_idle_if", None)
            if not callable(inherited_pause_idle_if):
                inherited_pause_idle_if = None
        else:
            mcp_pending_probe = None
            inherited_pause_idle_if = get_pause_idle_if(chat_agent_client)
        background_agent_client = AgentClient(
            renderer,
            idle_timeout=background_timeout,
            max_execution_seconds=max_execution_seconds,
            visibility=self.get_visibility(),
            error_reporter=_muted,
            muted_reporter=_muted,
            session_id=session_state.get("session_id") if isinstance(session_state, dict) else None,
            # Herdados do client do chat: sem pause_idle_if, um delegado em
            # silêncio aguardando tool longa morre por idle timeout; sem
            # supervisor, seus subprocessos escapam do shutdown global. Cada
            # AgentClient usa um scope próprio para cancelamento isolado.
            process_supervisor=getattr(chat_agent_client, "process_supervisor", None),
            pause_idle_if=inherited_pause_idle_if,
            mcp_pending_probe=mcp_pending_probe,
            workspace=workspace,
        )
        effective_execution_mode = (
            execution_mode_override
            if execution_mode_override is not None
            else self.get_execution_mode()
        )
        background_agent_client.execution_mode = effective_execution_mode
        background_agent_client.tool_event_callback = self.get_record_tool_event()
        background_agent_client.tool_executor = self._build_background_tool_executor()
        if background_agent_client.tool_executor is None:
            return None
        # Drivers de API executam tools neste executor. Sem a fiação de
        # delegação do executor primário, um agente delegado por API não
        # enxerga `delegate_task`/`create_task` (live teste 4, 2026-10-12: claudecloud-sonnet
        # delegado não encontrou a tool), enquanto CLIs a têm via MCP.
        primary_wiring = getattr(
            getattr(chat_agent_client, "tool_executor", None), "_wiring", None
        )
        apply_delegation = getattr(primary_wiring, "apply_delegation_to", None)
        if callable(apply_delegation):
            apply_delegation(background_agent_client.tool_executor)
        if execution_mode_override is not None:
            policy = getattr(background_agent_client.tool_executor, "policy", None)
            if policy is not None:
                policy.blocked_tools = list(
                    getattr(execution_mode_override, "blocked_tools", ()) or ()
                )
                allowed_tools = getattr(execution_mode_override, "allowed_tools", None)
                policy.allowed_tools = (
                    None if allowed_tools is None else list(allowed_tools)
                )
        if cancel_event is not None:
            share_cancel_event(background_agent_client, cancel_event)
        if not self._register_background_agent_client(background_agent_client):
            return None

        def _redisplay_prompt():
            callback = self.get_redisplay_prompt()
            if callable(callback):
                callback()

        get_session_services = self._get_session_services or (lambda: None)

        def _persist_message(agent, text):
            persist = getattr(get_session_services(), "persist_message", None)
            if callable(persist):
                persist(agent, text)

        metrics_view = _BackgroundMetricsView(self.get_session_state)

        def _record_session_metric(agent, metric, elapsed, response_text=None):
            record = getattr(self.get_session_metrics(), "record_agent_metric", None)
            if callable(record):
                record(metrics_view, agent, metric, elapsed, response_text)

        def _record_tool_event(agent, **kw):
            record = getattr(self.get_session_metrics(), "record_tool_event", None)
            if callable(record):
                record(metrics_view, agent, **kw)

        return AppDispatchServices.from_dependencies(
            DispatchDependencies(
                agent_client_override=background_agent_client,
                tool_executor_override=background_agent_client.tool_executor,
                # Sem override, o dispatch consulta o cancelamento do próprio
                # AgentClient de background; um stub sempre falso fazia o
                # cancelamento do usuário contar como falha do agente.
                cancel_checker_override=cancel_checker_override,
                prompt_builder=self.get_prompt_builder,
                renderer=self.get_renderer,
                get_agent_profile=self.get_agent_profile,
                get_execution_mode=(
                    (lambda: execution_mode_override)
                    if execution_mode_override is not None
                    else self.get_execution_mode
                ),
                refresh_task_state=lambda: None,
                agent_run_sink=self.get_agent_run_sink,
                debug_prompt_metrics=self._get_debug_prompt_metrics or (lambda: False),
                redisplay_prompt=_redisplay_prompt,
                output_lock=self.get_output_lock,
                counter_lock=self.get_counter_lock,
                session_metrics=self.get_session_metrics,
                print_response_fn=self._background_print_response,
                persist_message_fn=_persist_message,
                record_session_metric=_record_session_metric,
                record_tool_event_fn=_record_tool_event,
                notify_warning=lambda message: None,
                notify_error=lambda message: None,
                max_retries=self._max_retries,
                retry_backoff=self._retry_backoff_seconds,
                rate_limit_backoff=self._get_rate_limit_backoff_seconds or (lambda: 30),
                max_rate_limit_wait=0 if rate_limit_unavailable else DEFAULT_MAX_RATE_LIMIT_WAIT,
                record_failure=self.get_record_failure(),
                record_success=self.get_record_success(),
                record_rate_limited=self._record_rate_limited,
            )
        )

    def _background_print_response(self, agent, response):
        """Renderiza resposta de agente em background via dispatch da sessão."""
        dispatch_services = self.get_dispatch_services()
        if dispatch_services is not None:
            return dispatch_services.print_response(agent, response)
        renderer = self.get_renderer()
        if renderer is not None and response is not None:
            renderer.show_message(agent, response)
        return None

    def _get_background_dispatch_services(self):
        if self._background_dispatch_services is not None:
            return self._background_dispatch_services
        self._background_dispatch_services = self._create_background_dispatch_services()
        return self._background_dispatch_services

    def _background_dispatch_per_call(
        self, *, auto_approve_task_tools: bool = False, rate_limit_unavailable: bool = False
    ):
        return _BackgroundDispatchPerCall(
            self,
            auto_approve_task_tools=auto_approve_task_tools,
            rate_limit_unavailable=rate_limit_unavailable,
        )

    def _register_background_agent_client(self, client) -> bool:
        should_cancel = False
        try:
            with self._background_clients_lock:
                if self._background_shutdown:
                    should_cancel = True
                else:
                    self._background_agent_clients.add(client)
        except TypeError:
            # Stubs sem suporte a weakref não participam da propagação de cancel.
            _logger.debug("background client sem suporte a weakref; cancel não propagará")
        if should_cancel:
            try:
                client.cancel_active_work()
            except Exception:
                _logger.debug("falha ao cancelar background client tardio", exc_info=True)
            return False
        return True

    def _track_task_run(self, task_id: int, client: Any) -> bool:
        """Registra a execução viva; False se a task já teve as execuções canceladas."""
        with self._background_clients_lock:
            self._task_runs.setdefault(task_id, []).append(client)
            return task_id not in self._cancelled_task_runs

    def _untrack_task_run(self, task_id: int, client: Any) -> None:
        with self._background_clients_lock:
            clients = self._task_runs.get(task_id, [])
            if client in clients:
                clients.remove(client)
            if not clients:
                self._task_runs.pop(task_id, None)

    def live_task_ids(self) -> set[int]:
        """Ids das tasks com execução ou revisão viva neste processo."""
        with self._background_clients_lock:
            return set(self._task_runs)

    def cancel_task_runs(self, task_ids: Iterable[int]) -> list[int]:
        """Interrompe (com seus subprocessos) apenas as execuções das tasks informadas.

        Devolve os ids que tinham uma execução viva alcançada.
        """
        wanted = {int(task_id) for task_id in task_ids}
        with self._background_clients_lock:
            # Mesma seção crítica do registro: run registrado depois enxerga o cancelamento.
            self._cancelled_task_runs.update(wanted)
            targets = {
                task_id: list(clients)
                for task_id, clients in self._task_runs.items()
                if task_id in wanted
            }
        for clients in targets.values():
            for client in clients:
                client.cancel_active_work()
        return sorted(targets)

    def cancel_background_work(self) -> None:
        """Propaga cancelamento do usuário aos AgentClients de background vivos."""
        with self._background_clients_lock:
            clients = list(self._background_agent_clients)
        for client in clients:
            try:
                client.cancel_active_work()
            except Exception:
                _logger.debug("falha ao cancelar background client", exc_info=True)

    def shutdown_background_work(self) -> None:
        """Fecha o ingresso e cancela todo background pertencente à sessão."""
        with self._background_clients_lock:
            self._background_shutdown = True
            clients = list(self._background_agent_clients)
        for client in clients:
            try:
                client.cancel_active_work()
            except Exception:
                _logger.debug("falha ao encerrar background client", exc_info=True)

    # ── Internal builders ──────────────────────────────────────────────

    def _build_task_repository(self) -> TaskRepository:
        workspace = self.get_workspace()
        if workspace is None:
            raise ValueError("Workspace is required to access task repository")
        return TaskRepository(workspace.tasks_db, event_sink=self.get_event_sink())

    def _build_task_execution_service(self, failover_policy: TaskFailoverPolicy) -> TaskRunner:
        classify = self._classify_task_execution_result
        if classify is None:
            raise RuntimeError("TaskExecutorPool sem classify_task_execution_result")
        return TaskRunner(
            dispatch_services=self._background_dispatch_per_call(
                auto_approve_task_tools=True, rate_limit_unavailable=True
            ),
            system_layer=self.get_system_layer(),
            repository=self._build_task_repository(),
            failover_policy=failover_policy,
            classify_task_execution_result=classify,
            was_user_cancelled=self._background_was_user_cancelled,
            task_hooks=self._build_workflow_hooks(),
        )

    def _build_task_review_service(self, failover_policy: TaskFailoverPolicy) -> TaskReviewer:
        classify = self._classify_task_review_result
        if classify is None:
            raise RuntimeError("TaskExecutorPool sem classify_task_review_result")
        return TaskReviewer(
            dispatch_services=self._background_dispatch_per_call(rate_limit_unavailable=True),
            system_layer=self.get_system_layer(),
            repository=self._build_task_repository(),
            failover_policy=failover_policy,
            classify_task_review_result=classify,
            was_user_cancelled=self._background_was_user_cancelled,
            event_sink=self.get_event_sink(),
            task_hooks=self._build_workflow_hooks(),
        )

    def _build_workflow_hooks(self) -> WorkflowTaskHooks:
        repository = self._build_task_repository()
        workspace = self.get_workspace()
        return WorkflowTaskHooks(
            WorkflowRepository(repository, self._get_workflow_limits()),
            repository,
            getattr(workspace, "cwd", None),
        )

    def _build_task_failover_policy(self) -> TaskFailoverPolicy:
        return TaskFailoverPolicy(
            active_agents=self._agent_pool_agents,
            get_agent_profile=self._get_agent_profile or (lambda _name: None),
            repository=self._build_task_repository(),
            available_agents=self._available_agents,
        )

    # ── Auto-approval (delegated to TaskApprovalPolicy) ────────────────

    def _enable_task_tool_auto_approval(self, agent_name: str, approval_handler=None) -> None:
        self._approval_policy.enable(agent_name, approval_handler=approval_handler)

    def _disable_task_tool_auto_approval(self, agent_name: str, approval_handler=None) -> None:
        self._approval_policy.disable(agent_name, approval_handler=approval_handler)

    def _task_approval_handlers(self, approval_handler=None) -> list[Any]:
        return self._approval_policy._resolve_handlers(approval_handler)
