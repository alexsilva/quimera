"""Componentes de `quimera.runtime.tools.delegate`."""
from __future__ import annotations

import inspect
import json
import logging
import math
import threading
import time
import uuid
from typing import TYPE_CHECKING, Callable, Protocol, cast

if TYPE_CHECKING:
    from typing_extensions import NotRequired, TypedDict

from ..config import (
    DEFAULT_DELEGATE_MAX_CONTEXT_CHARS,
    DEFAULT_DELEGATE_MAX_REQUEST_CHARS,
    ToolRuntimeConfig,
)
from ..errors import DelegationDispatchError
from ..models import ToolCall, ToolResult, TrajectoryEvent
from ..policy import ToolPolicyError
from ...prompt_kinds import PromptKind
from ...tasks.repository import TaskRepository
from ...tasks.planning import classify_task_type
from ...tasks.api import (
    add_job,
    cancel_task,
    complete_task,
    create_task,
    get_job,
    transition_task,
    update_job_status,
)
from ..approval import TrustedToolExecutionContext
from ...workflows.execution import is_workflow_task_run
from .base import ToolBase, ValidatableTool

logger = logging.getLogger(__name__)

_DELEGATE_TOOL_NAMES = ["delegate_task", "list_agents", "rate_delegation"]
_DELEGATE_ROLES = frozenset({"planner", "executor", "reviewer", "verifier", "synthesizer"})
_DELEGATE_TIMEOUT_CANCEL_JOIN_SECONDS = 2.0


class _DelegateStepCancelHandle:
    """Handle cooperativo para cancelar um step paralelo em execução."""

    def __init__(self) -> None:
        self._callbacks: list[Callable[[], None]] = []
        self._cancelled = False
        self._lock = threading.Lock()

    def register(self, callback: Callable[[], None]) -> None:
        """Registra callback de cancelamento, disparando imediatamente se vencido."""
        should_call = False
        with self._lock:
            if self._cancelled:
                should_call = True
            else:
                self._callbacks.append(callback)
        if should_call:
            callback()

    def cancel(self) -> None:
        """Aciona cancelamento uma única vez."""
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.warning("delegate cancel callback failed", exc_info=True)


def _watch_request_cancellation(
    cancel_event,
    cancel_handles: list[_DelegateStepCancelHandle],
    done_event: threading.Event,
) -> threading.Thread | None:
    """Propaga cancelamento da chamada MCP aos AgentClients do delegate."""
    if cancel_event is None:
        return None

    def _watch() -> None:
        while not done_event.wait(0.05):
            if cancel_event.is_set():
                for handle in cancel_handles:
                    handle.cancel()
                return

    watcher = threading.Thread(
        target=_watch,
        daemon=True,
        name="delegate-request-cancel",
    )
    watcher.start()
    return watcher


class _CancelSignal(Protocol):
    """Qualquer objeto consultável por is_set() — Event ou agregado."""

    def is_set(self) -> bool: ...


class _AnyCancelSignal:
    """Agrega sinais de cancelamento heterogêneos sob a interface is_set()."""

    def __init__(self, *events) -> None:
        self._events = tuple(event for event in events if event is not None)

    def is_set(self) -> bool:
        return any(event.is_set() for event in self._events)


class ActiveDelegationEntry:
    """Delegação em execução neste processo, cancelável pelo delegador.

    Cancelamento e finalização disputam o mesmo lock: ou o cancel entra antes
    de a execução gravar o desfecho (e a task vira cancelled), ou a finalização
    vence e cancelamentos posteriores são rejeitados — nunca os dois.
    """

    def __init__(
        self,
        task_id: int,
        *,
        job_id: int | None = None,
        source_agent: str = "",
        targets: tuple[str, ...] = (),
    ) -> None:
        self.task_id = task_id
        self.job_id = job_id
        self.source_agent = source_agent
        self.targets = targets
        self.started_at = time.monotonic()
        self.cancel_event = threading.Event()
        self.cancelled_by: str | None = None
        self.cancel_reason: str | None = None
        self._lock = threading.Lock()
        self._finalized = False

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def request_cancel(self, requested_by: str, reason: str | None = None) -> str:
        """Tenta cancelar; retorna 'cancelled', 'already_cancelling' ou 'finalized'."""
        with self._lock:
            if self._finalized:
                return "finalized"
            if self.cancel_event.is_set():
                return "already_cancelling"
            self.cancelled_by = requested_by
            self.cancel_reason = (reason or "").strip() or None
            self.cancel_event.set()
            return "cancelled"

    def mark_finalized(self) -> bool:
        """Fecha a janela de cancelamento; retorna True se a entry foi cancelada."""
        with self._lock:
            self._finalized = True
            return self.cancel_event.is_set()


_ACTIVE_DELEGATIONS: dict[int, ActiveDelegationEntry] = {}
_ACTIVE_DELEGATIONS_LOCK = threading.Lock()


def _register_active_delegation(
    task_id: int,
    *,
    job_id: int | None,
    source_agent: str,
    targets: tuple[str, ...],
) -> ActiveDelegationEntry:
    """Registra uma delegação rastreada como cancelável no processo atual."""
    entry = ActiveDelegationEntry(
        task_id, job_id=job_id, source_agent=source_agent, targets=targets,
    )
    with _ACTIVE_DELEGATIONS_LOCK:
        _ACTIVE_DELEGATIONS[task_id] = entry
    return entry


def _unregister_active_delegation(task_id: int) -> None:
    with _ACTIVE_DELEGATIONS_LOCK:
        _ACTIVE_DELEGATIONS.pop(task_id, None)


def get_active_delegation(task_id: int) -> ActiveDelegationEntry | None:
    """Retorna a delegação ativa com esse task_id, se executando neste processo."""
    with _ACTIVE_DELEGATIONS_LOCK:
        return _ACTIVE_DELEGATIONS.get(task_id)


def _get_host_memory_snapshot() -> dict | None:
    """Captura pressão de memória do host no momento da falha (best-effort).

    Neste host Android, exit -9 + MemAvailable baixo distingue LMK de crash.
    """
    try:
        fields = {}
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable", "SwapFree", "SwapTotal"):
                    fields[key] = int(rest.strip().split()[0])
                if len(fields) == 4:
                    break
        if not fields:
            return None
        snapshot = {
            "mem_total_mb": round(fields.get("MemTotal", 0) / 1024),
            "mem_available_mb": round(fields.get("MemAvailable", 0) / 1024),
        }
        if fields.get("SwapTotal"):
            snapshot["swap_free_mb"] = round(fields.get("SwapFree", 0) / 1024)
        return snapshot
    except OSError:
        return None


class _DelegateFnProto(Protocol):
    """Protocolo para a função de despacho de tarefas entre agentes."""

    def __call__(
        self,
        agent: str,
        *,
        delegation: dict[str, object] | None = None,
        delegation_only: bool = True,
        protocol_mode: str = "delegation",
        prompt_kind: PromptKind | str = PromptKind.DELEGATION,
        primary: bool = False,
        silent: bool = True,
        show_output: bool = False,
        persist_history: bool = True,
        history_snapshot: list | None = None,
        max_retries: int = 1,
        from_agent: str | None = None,
        progress_callback: Callable[[str], None] | None = None,
        cancel_handle: _DelegateStepCancelHandle | None = None,
    ) -> str | None: ...


if TYPE_CHECKING:
    class _DelegateOptions(TypedDict):
        delegation: dict[str, object] | None
        delegation_only: bool
        protocol_mode: str
        prompt_kind: PromptKind | str
        primary: bool
        silent: bool
        show_output: bool
        persist_history: bool
        history_snapshot: list[object] | None
        max_retries: int
        from_agent: str | None
        progress_callback: Callable[[str], None] | None
        cancel_handle: NotRequired[_DelegateStepCancelHandle]


class DelegateTools(ToolBase):
    """Ferramentas de delegação entre agentes via MCP."""

    _DELEGATE_MAX_REQUEST_CHARS = DEFAULT_DELEGATE_MAX_REQUEST_CHARS
    _DELEGATE_MAX_CONTEXT_CHARS = DEFAULT_DELEGATE_MAX_CONTEXT_CHARS

    def __init__(self, config: ToolRuntimeConfig) -> None:
        """Inicializa uma instância de DelegateTools."""
        super().__init__(config)
        self._delegate_fn: _DelegateFnProto | None = None
        self._background_delegate_fn: _DelegateFnProto | None = None
        self._active_agents_provider = None
        self._agent_suspensions_provider = None
        self._agent_stats_provider = None
        self._orchestrator_provider = None
        self._progress_callback: Callable[[str], None] | None = None
        self._cleanup_callback: Callable[[str], None] | None = None
        self._cancel_checker: Callable[[], bool] | None = None

    def set_delegate_fn(self, fn: _DelegateFnProto) -> None:
        """Injeta callable para despachar tarefas a outro agente."""
        self._delegate_fn = fn

    def set_background_delegate_fn(self, fn: _DelegateFnProto | None) -> None:
        """Injeta callable independente para delegação assíncrona via HTTP MCP.

        Deve usar dispatch services com AgentClient próprio (cancel_event isolado),
        garantindo que cancelamentos do fluxo do chat não interfiram no delegate
        assíncrono e vice-versa.
        """
        self._background_delegate_fn = fn

    def set_active_agents_provider(self, fn) -> None:
        """Injeta provider que retorna agentes ativos no momento da delegação."""
        self._active_agents_provider = fn

    def set_agent_suspensions_provider(self, fn) -> None:
        """Injeta suspensoes temporarias sem torna-las alvos delegaveis."""
        self._agent_suspensions_provider = fn

    def set_agent_stats_provider(self, fn) -> None:
        """Injeta provider de métricas observadas por agente."""
        self._agent_stats_provider = fn

    def set_orchestrator_provider(self, fn) -> None:
        """Injeta provider que retorna o agente orquestrador ativo (ou None)."""
        self._orchestrator_provider = fn

    def set_progress_callback(self, fn: Callable[[str], None] | None) -> None:
        """Injeta callback para reporte de progresso."""
        self._progress_callback = fn

    def _progress_callback_for(self, call: ToolCall) -> Callable[[str], None] | None:
        """Resolve progresso por chamada antes do fallback global legado."""
        metadata = call.metadata if isinstance(call.metadata, dict) else {}
        callback = metadata.get("_tool_progress_callback")
        return callback if callable(callback) else self._progress_callback

    def set_cleanup_callback(self, fn: Callable[[str], None] | None) -> None:
        """Injeta callback para limpeza do estado de render após cada step."""
        self._cleanup_callback = fn

    def set_cancel_checker(self, fn: Callable[[], bool] | None) -> None:
        """Injeta checker de cancelamento do usuário."""
        self._cancel_checker = fn

    @staticmethod
    def _accepts_keyword(fn: Callable[..., object], keyword: str) -> bool:
        """Retorna se callable aceita um kwarg específico sem invocar a função."""
        try:
            signature = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        for parameter in signature.parameters.values():
            if parameter.kind is inspect.Parameter.VAR_KEYWORD:
                return True
            if parameter.name == keyword and parameter.kind in {
                inspect.Parameter.KEYWORD_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            }:
                return True
        return False

    def is_delegate_available(self) -> bool:
        """Indica se a tool delegate_task está operável no contexto atual."""
        return callable(self._delegate_fn)

    @staticmethod
    def _normalize_agent_identity(agent_name: str | None) -> str:
        """Normaliza o nome de um agente para comparação."""
        if agent_name is None:
            return ""
        return str(agent_name).strip().lower().lstrip("/")

    def _resolve_active_agents(self) -> set[str]:
        """Retorna o conjunto de agentes ativos via o provider injetado."""
        provider = self._active_agents_provider
        if not callable(provider):
            return set()
        try:
            raw_agents = provider() or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("_resolve_active_agents: falha ao consultar provider: %s", exc)
            return set()
        active: set[str] = set()
        for item in raw_agents:
            normalized = self._normalize_agent_identity(item)
            if normalized:
                active.add(normalized)
        return active

    def _build_agent_descriptor(self, agent_name: str) -> dict[str, object]:
        """Monta catálogo compacto para orientar a escolha de um delegado."""
        descriptor: dict[str, object] = {"name": agent_name}

        # O registry de profiles já é a fonte de verdade para capacidades e
        # conexão efetiva. Import local evita acoplar a carga das tools ao
        # carregamento de todos os profiles.
        from ... import profiles

        profile = profiles.get(agent_name)
        if profile is not None:
            base_profile = getattr(profile, "_profile_name", None) or profile.name
            descriptor["profile"] = base_profile

            try:
                model = profile.resolve_runtime_model(
                    cwd=str(self.workspace.cwd) if self.workspace is not None else None,
                )
            except Exception:  # noqa: BLE001 - metadado opcional não pode quebrar list_agents
                model = profile.effective_model()
            if model:
                descriptor["model"] = model

            if profile.capabilities:
                descriptor["capabilities"] = list(profile.capabilities)
            if profile.preferred_task_types:
                descriptor["preferred_task_types"] = list(profile.preferred_task_types)

            descriptor["tier"] = profile.base_tier
            descriptor["tools"] = (
                profile.tool_use_reliability if profile.supports_tools else "none"
            )
            if profile.supports_long_context:
                descriptor["long_context"] = True

        db_path = self._get_db_path()
        if db_path:
            try:
                best_for = TaskRepository(db_path).get_agent_ratings(agent_name)
                if best_for:
                    descriptor["best_for"] = best_for
            except Exception as exc:
                logger.warning("list_agents: falha ao consultar avaliações de %s: %s", agent_name, exc)

        stats_provider = self._agent_stats_provider
        if callable(stats_provider):
            try:
                summary = stats_provider(agent_name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("list_agents: falha ao consultar stats de %s: %s", agent_name, exc)
                summary = None
            if isinstance(summary, dict):
                observed: dict[str, object] = {}
                responses = int(summary.get("responses_total") or 0)
                tool_calls = int(summary.get("tool_calls_total") or 0)
                if responses:
                    observed["responses"] = responses
                    latency = float(summary.get("avg_latency_seconds") or 0.0)
                    if latency:
                        observed["latency_s"] = latency
                if tool_calls:
                    observed["tool_calls"] = tool_calls
                    observed["tool_success"] = float(summary.get("tool_success_rate") or 0.0)
                invalid_tools = int(summary.get("invalid_tool_calls") or 0)
                if invalid_tools:
                    observed["invalid_tools"] = invalid_tools
                tool_aborts = int(summary.get("tool_loop_abortions") or 0)
                if tool_aborts:
                    observed["tool_aborts"] = tool_aborts
                if observed:
                    descriptor["observed"] = observed

        return descriptor

    def _resolve_agent_suspensions(self) -> dict[str, dict[str, object]]:
        """Return compact temporary unavailability data indexed by agent."""
        provider = self._agent_suspensions_provider
        if not callable(provider):
            return {}
        try:
            suspensions = provider() or []
        except Exception as exc:  # noqa: BLE001 - optional availability metadata
            logger.warning("list_agents: failed to read suspensions: %s", exc)
            return {}

        result: dict[str, dict[str, object]] = {}
        for item in suspensions:
            name = self._normalize_agent_identity(getattr(item, "name", None))
            if not name and isinstance(item, dict):
                name = self._normalize_agent_identity(item.get("name"))
            if not name:
                continue
            remaining = getattr(item, "remaining_seconds", None)
            reason = getattr(item, "reason", None)
            if isinstance(item, dict):
                remaining = item.get("remaining_seconds", remaining)
                reason = item.get("reason", reason)
            try:
                retry_after = max(1, math.ceil(float(remaining)))
            except (TypeError, ValueError, OverflowError):
                retry_after = None
            availability: dict[str, object] = {"available": False}
            if retry_after is not None:
                availability["retry_after_s"] = retry_after
            if isinstance(reason, str) and reason.strip():
                availability["reason"] = reason.strip()
            result[name] = availability
        return result

    def rate_delegation(self, call: ToolCall) -> ToolResult:
        """Registra avaliação explícita do executor pelo agente delegador."""
        ctx = TrustedToolExecutionContext.from_trusted_metadata(call.metadata)
        evaluator = (ctx.agent_name or "").strip().lower().lstrip("/")
        if not evaluator:
            return ToolResult(ok=False, tool_name=call.name,
                              error="contexto confiável não identifica o agente avaliador")
        try:
            task_id = call.arguments.get("task_id")
            step_index = call.arguments.get("step_index", 0)
            rating = call.arguments.get("rating")
            if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
                raise ValueError("task_id deve ser inteiro positivo")
            if isinstance(step_index, bool) or not isinstance(step_index, int) or step_index < 0:
                raise ValueError("step_index deve ser inteiro não negativo")
            result = TaskRepository(self._get_db_path()).rate_delegation_step(
                task_id, step_index, evaluator, rating
            )
            return ToolResult(ok=True, tool_name=call.name,
                              content=json.dumps(result, ensure_ascii=False))
        except (ValueError, PermissionError, TypeError) as exc:
            return ToolResult(ok=False, tool_name=call.name, error=str(exc))
        except Exception as exc:
            logger.exception("rate_delegation failed")
            return ToolResult(ok=False, tool_name=call.name, error=f"falha ao registrar avaliação: {exc}")

    def list_agents(self, call: ToolCall) -> ToolResult:
        """Lista membros do pool; suspensos incluem available=false, retry_after_s e reason.

        Agentes sem o campo available estao disponiveis para delegacao.
        """
        agents = self._resolve_active_agents()
        suspended = self._resolve_agent_suspensions()
        agents.update(suspended)
        catalog = []
        for agent in sorted(agents):
            descriptor = self._build_agent_descriptor(agent)
            if agent in suspended:
                descriptor.update(suspended[agent])
            catalog.append(descriptor)
        content = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
        return ToolResult(ok=True, tool_name=call.name, content=content)

    # ── transport detection ──────────────────────────────────────────────

    @staticmethod
    def _get_transport(call: ToolCall) -> str:
        """Extrai o transporte do contexto confiável no metadata do ToolCall."""
        ctx = call.metadata.get("trusted_context", {})
        if isinstance(ctx, TrustedToolExecutionContext):
            return ctx.transport
        if isinstance(ctx, dict):
            return str(ctx.get("transport", "native_tool_call"))
        return "native_tool_call"

    @staticmethod
    def _get_calling_agent(call: ToolCall) -> str | None:
        """Extrai o nome do agente que emitiu o tool call, se disponível."""
        raw = call.metadata.get("calling_agent")
        if raw and isinstance(raw, str):
            return raw.strip().lower().lstrip("/")
        ctx = call.metadata.get("trusted_context")
        if isinstance(ctx, TrustedToolExecutionContext) and ctx.agent_name:
            return ctx.agent_name.strip().lower().lstrip("/")
        if isinstance(ctx, dict):
            name = ctx.get("agent_name")
            if name and isinstance(name, str):
                return name.strip().lower().lstrip("/")
        return None

    @staticmethod
    def _get_parent_agent(call: ToolCall) -> str | None:
        """Extrai o agente pai (quem delegou para o agente atual), se disponível."""
        ctx = call.metadata.get("trusted_context")
        if isinstance(ctx, TrustedToolExecutionContext) and ctx.parent_agent:
            return ctx.parent_agent.strip().lower().lstrip("/")
        if isinstance(ctx, dict):
            name = ctx.get("parent_agent")
            if name and isinstance(name, str):
                return name.strip().lower().lstrip("/")
        return None

    def _get_db_path(self) -> str | None:
        """Retorna o banco de tasks definido pelo Workspace atual."""
        workspace = getattr(self.config, "workspace", None)
        if workspace is None:
            return None
        return str(workspace.tasks_db)

    # ── tracking unificado (job/task no banco) ───────────────────────────

    @staticmethod
    def _tracking_job_desc(steps: list[dict]) -> str:
        """Descrição curta do job que representa a delegação no banco."""
        step_one = steps[0]
        return f"delegate → {step_one['target_agent']}: {step_one['request'][:80]}"

    def _tracking_created_by(self, call: ToolCall) -> str:
        """Identifica quem originou a delegação para o registro no banco."""
        calling_agent = self._get_calling_agent(call)
        if calling_agent:
            return calling_agent
        return "mcp_http" if self._get_transport(call) == "http_mcp" else "delegate"

    def _insert_tracking_task(
        self, job_id: int, steps: list[dict], db_path: str, call: ToolCall,
    ) -> tuple[int, dict]:
        """Cria a task de acompanhamento e ativa o job; levanta exceção em falha."""
        step_one = steps[0]
        body = json.dumps(steps, ensure_ascii=False)
        trusted_caller = TrustedToolExecutionContext.from_trusted_metadata(call.metadata).agent_name
        trusted_caller = trusted_caller.strip().lower().lstrip("/") if trusted_caller else None
        task_id = create_task(
            job_id,
            step_one["request"][:120],
            task_type=classify_task_type(step_one["request"]),
            body=body,
            assigned_to=step_one["target_agent"],
            origin="delegate",
            status="in_progress",
            created_by=step_one.get("source_agent") or None,
            requested_by=trusted_caller,
            db_path=db_path,
        )
        update_job_status(job_id, "active", db_path=db_path)
        job_snapshot = get_job(job_id, db_path=db_path) or {}
        return task_id, job_snapshot

    def _finalize_tracking(
        self,
        job_id: int,
        task_id: int,
        result: ToolResult,
        db_path: str | None,
        cancel_entry: ActiveDelegationEntry | None = None,
    ) -> None:
        """Grava o desfecho da delegação na task/job de acompanhamento.

        O recibo estruturado de falha (quando existir em result.data) é
        persistido nas notes da task, para que o delegador possa diagnosticar
        a causa via list_tasks mesmo em delegações assíncronas. No sucesso via
        fallback, o recibo de fallback vai para as notes e assigned_to passa a
        refletir o agente que de fato executou.
        """
        execution_steps = (
            result.data.get("execution_receipt") if isinstance(result.data, dict) else None
        )
        if isinstance(execution_steps, list) and execution_steps:
            try:
                TaskRepository(str(db_path)).record_delegation_steps(task_id, execution_steps)
            except Exception as exc:  # tracking must not break the delegated result
                logger.warning("delegate tracking: failed to persist step receipts for %s: %s", task_id, exc)
        receipt = (
            result.data.get("failure_receipt")
            if isinstance(result.data, dict)
            else None
        )
        fallback_receipt = (
            result.data.get("fallback_receipt")
            if isinstance(result.data, dict)
            else None
        )
        # Fecha a janela de cancelamento ANTES de decidir o desfecho: um
        # cancel concorrente ou entra aqui como cancelled, ou é rejeitado
        # pelo request_cancel — nunca "cancelling" sobre task completed.
        was_cancelled = (
            cancel_entry.mark_finalized() if cancel_entry is not None else False
        )
        try:
            if cancel_entry is not None and was_cancelled:
                cancelled_by = cancel_entry.cancelled_by or "desconhecido"
                reason = f"Delegação cancelada por {cancelled_by}"
                if cancel_entry.cancel_reason:
                    reason += f": {cancel_entry.cancel_reason}"
                cancel_receipt = dict(receipt) if isinstance(receipt, dict) else {}
                if isinstance(fallback_receipt, dict):
                    cancel_receipt["fallback_receipt"] = fallback_receipt
                cancel_receipt["cancelled_by"] = cancelled_by
                if cancel_entry.cancel_reason:
                    cancel_receipt["cancel_reason"] = cancel_entry.cancel_reason
                cancel_receipt["duration_s"] = round(
                    time.monotonic() - cancel_entry.started_at, 1
                )
                executed_by = (
                    DelegateTools._fallback_executor(fallback_receipt)
                    or DelegateTools._cancelled_executor(receipt)
                )
                result.ok = False
                result.error = reason
                result.data["failure_receipt"] = cancel_receipt
                self._persist_terminal_status(
                    task_id,
                    "cancelled",
                    db_path,
                    lambda: cancel_task(
                        task_id,
                        reason=reason,
                        notes=json.dumps(cancel_receipt, ensure_ascii=False),
                        executed_by=executed_by,
                        db_path=db_path,
                    ),
                )
                update_job_status(job_id, "cancelled", db_path=db_path)
            elif result.ok:
                success_notes = (
                    json.dumps(fallback_receipt, ensure_ascii=False)
                    if isinstance(fallback_receipt, dict)
                    else None
                )
                executed_by = DelegateTools._fallback_executor(fallback_receipt)
                self._persist_terminal_status(
                    task_id,
                    "completed",
                    db_path,
                    lambda: complete_task(
                        task_id,
                        result=result.content,
                        notes=success_notes,
                        executed_by=executed_by,
                        db_path=db_path,
                    ),
                )
                update_job_status(job_id, "completed", db_path=db_path)
            else:
                notes_payload = dict(receipt) if isinstance(receipt, dict) else None
                if isinstance(fallback_receipt, dict):
                    notes_payload = notes_payload or {}
                    notes_payload["fallback_receipt"] = fallback_receipt
                notes = (
                    json.dumps(notes_payload, ensure_ascii=False)
                    if isinstance(notes_payload, dict)
                    else result.error
                )
                self._persist_terminal_status(
                    task_id,
                    "failed",
                    db_path,
                    lambda: transition_task(
                        task_id,
                        "failed",
                        result=result.error,
                        notes=notes,
                        db_path=db_path,
                    ),
                )
                update_job_status(job_id, "failed", db_path=db_path)
        except Exception as exc:
            logger.warning(
                "delegate tracking: failed to update task/job %s: %s", task_id, exc
            )

    def _persist_terminal_status(
        self,
        task_id: int,
        status: str,
        db_path: str | None,
        write: Callable[[], bool],
    ) -> None:
        """Grava o status terminal mesmo se outro escritor resetou a task.

        Um escritor concorrente (ex.: release_agent_tasks ao remover um agente
        do pool) pode devolver a task a pending entre a falha e o finalize;
        pending→terminal não é transição válida, então re-entra em in_progress
        e regrava — o desfecho da delegação carrega a causa real e deve vencer.
        """
        if write():
            return
        transition_task(task_id, "in_progress", db_path=db_path)
        if write():
            logger.warning(
                "delegate tracking: task %s foi resetada por escritor concorrente; "
                "status terminal %s regravado",
                task_id,
                status,
            )
        else:
            logger.warning(
                "delegate tracking: task %s recusou o status terminal %s; "
                "recibo da delegação pode ter sido perdido",
                task_id,
                status,
            )

    # ── async path (wait=false e HTTP MCP sem SSE) ───────────────────────

    def _delegate_async(
        self,
        call: ToolCall,
        steps: list[dict],
        parallel: bool = False,
    ) -> ToolResult:
        """Registra a delegação como job/task e executa em background thread.

        Retorna imediatamente {job_id, task_id, status: in_progress} para o
        chamador acompanhar via list_tasks/get_job; o resultado final é
        persistido na task (completed/failed). Usado por wait=false em
        qualquer transporte e sempre por HTTP MCP sem SSE, que não sustenta
        uma chamada bloqueante longa.
        """
        db_path = self._get_db_path()
        if not db_path:
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error="db_path not configured — cannot run delegate async (wait=false / HTTP MCP)",
            )

        try:
            job_id = add_job(
                self._tracking_job_desc(steps),
                created_by=self._tracking_created_by(call),
                db_path=db_path,
            )
        except Exception as exc:
            return ToolResult(ok=False, tool_name=call.name, error=f"Failed to create job: {exc}")

        try:
            task_id, job_snapshot = self._insert_tracking_task(job_id, steps, db_path, call)
        except Exception as exc:
            return ToolResult(ok=False, tool_name=call.name, error=f"Failed to create task: {exc}")

        # Só chamado por delegate_task, após o gate de is_delegate_available.
        _fn = cast(
            _DelegateFnProto,
            self._background_delegate_fn or self._delegate_fn,
        )
        _progress_cb = self._progress_callback_for(call)
        _resolve_active = self._resolve_active_agents
        _normalize = self._normalize_agent_identity
        _cleanup_cb = self._cleanup_callback

        # A delegação assíncrona vira endereçável: o delegador (ou o humano)
        # pode cancelá-la via cancel_task {task_id}.
        entry = _register_active_delegation(
            task_id,
            job_id=job_id,
            source_agent=self._normalize_agent_identity(steps[0].get("source_agent")),
            targets=tuple(step["target_agent"] for step in steps),
        )

        def _run() -> None:
            try:
                if parallel and len(steps) > 1:
                    result = self._execute_steps_parallel(
                        steps,
                        _fn,
                        _progress_cb,
                        _resolve_active,
                        _normalize,
                        cleanup_callback=_cleanup_cb,
                        cancel_checker=entry.cancel_event.is_set,
                        request_cancel_event=entry.cancel_event,
                    )
                else:
                    result = self._execute_steps_inner(
                        steps,
                        _fn,
                        _progress_cb,
                        _resolve_active,
                        _normalize,
                        cleanup_callback=_cleanup_cb,
                        cancel_checker=entry.cancel_event.is_set,
                        request_cancel_event=entry.cancel_event,
                    )
                self._finalize_tracking(
                    job_id, task_id, result, db_path, cancel_entry=entry,
                )
            finally:
                _unregister_active_delegation(task_id)

        t = threading.Thread(target=_run, daemon=True, name=f"delegate-{task_id}")
        try:
            t.start()
        except Exception as exc:  # noqa: BLE001 - exaustão de threads do host
            _unregister_active_delegation(task_id)
            failed = ToolResult(
                ok=False,
                tool_name=call.name,
                error=f"failed to start delegate thread: {exc}",
            )
            self._finalize_tracking(job_id, task_id, failed, db_path)
            return failed

        payload = {
            "job_id": job_id,
            "task_id": task_id,
            "status": "in_progress",
            "job_status": job_snapshot.get("status", "active"),
            "task_status": "in_progress",
            "started_at": job_snapshot.get("started_at"),
            "hint": (
                f"acompanhe com list_tasks {{\"id\": {task_id}}}; "
                "o resultado final é salvo na task"
            ),
        }
        return ToolResult(
            ok=True,
            tool_name=call.name,
            content=json.dumps(payload, ensure_ascii=False),
            data=dict(payload),
        )

    def _delegate_http_async(
        self,
        call: ToolCall,
        steps: list[dict],
        parallel: bool = False,
        cancel_checker: Callable[[], bool] | None = None,
        request_cancel_event: _CancelSignal | None = None,
    ) -> ToolResult:
        """Executa delegate via HTTP MCP.

        Com SSE: executa inline na thread pool (bloqueante, com tracking) — o
        resultado chega ao cliente via SSE quando a thread pool completar, e o
        cancelamento da request (notifications/cancelled) é propagado.
        Sem SSE: delegação assíncrona idêntica a wait=false — job/task no
        banco, execução em background e {job_id, task_id} imediato p/ polling.
        """
        meta_state = call.metadata.get("_mcp_state") or {}
        sse_available = meta_state.get("sse_queue") is not None

        if sse_available:
            # Só chamado por delegate_task, após o gate de is_delegate_available.
            _bg_fn = cast(
                _DelegateFnProto,
                self._background_delegate_fn or self._delegate_fn,
            )
            return self._execute_tracked_sync(
                call,
                steps,
                parallel,
                _bg_fn,
                cancel_checker=cancel_checker,
                request_cancel_event=request_cancel_event,
            )

        return self._delegate_async(call, steps, parallel)

    # ── synchronous execution core ───────────────────────────────────────

    @staticmethod
    def _attach_trajectory_event(result: ToolResult, steps: list[dict]) -> ToolResult:
        """Anexa o desfecho confirmado da delegação sem copiar o conteúdo delegado."""
        if not result.ok:
            return result
        agents = [
            str(step.get("target_agent") or "").strip()
            for step in steps
            if str(step.get("target_agent") or "").strip()
        ]
        if not agents:
            return result
        data = result.data if isinstance(result.data, dict) else {}
        status = "iniciada" if data.get("status") == "in_progress" else "concluída"
        task_id = data.get("task_id")
        detail = f"Delegação {status} para: {', '.join(agents[:6])}"
        if task_id is not None:
            detail += f" (task_id={task_id})"
        result.trajectory_events.append(TrajectoryEvent(
            category="outcome",
            description=detail,
            retention="critical",
        ))
        return result

    @staticmethod
    def _new_delegation_id() -> str:
        """Gera identificador curto para correlacionar uma delegação no feed."""
        return f"dlg-{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _delegation_chain(source_agent: str | None, target_agent: str | None) -> list[str]:
        """Monta cadeia visual mínima, sem valores vazios ou duplicados adjacentes."""
        chain: list[str] = []
        for value in (source_agent, target_agent):
            normalized = str(value or "").strip()
            if normalized and (not chain or chain[-1] != normalized):
                chain.append(normalized)
        return chain

    @staticmethod
    def _normalize_role(value: object, field_name: str = "role") -> str:
        """Normaliza papel opcional da delegação."""
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"'{field_name}' must be a string when provided")
        role = value.strip()
        if not role:
            raise ValueError(f"'{field_name}' must be a non-empty string when provided")
        if role not in _DELEGATE_ROLES:
            allowed = ", ".join(sorted(_DELEGATE_ROLES))
            raise ValueError(f"'{field_name}' must be one of: {allowed}")
        return role

    @staticmethod
    def _normalize_access_list(value: object, field_name: str = "access_list") -> list[str]:
        """Normaliza escopo declarado opcional da delegação."""
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError(f"'{field_name}' must be a list of strings when provided")
        normalized: list[str] = []
        for idx, item in enumerate(value):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"'{field_name}[{idx}]' must be a non-empty string")
            normalized.append(item.strip())
        return normalized

    @staticmethod
    def _execute_single_step(
        step: dict,
        delegate_fn: _DelegateFnProto,
        progress_callback: Callable[[str], None] | None,
        normalize_agent_fn: Callable[[str | None], str],
        cleanup_callback: Callable[[str], None] | None = None,
        cancel_checker: Callable[[], bool] | None = None,
        cancel_handle: _DelegateStepCancelHandle | None = None,
    ) -> tuple[str | None, str | None, str | None, list[dict]]:
        """Executa um único step.

        Retorna (selected_agent, result_str, error_str, attempts), onde
        attempts carrega o diagnóstico estruturado de cada tentativa que
        falhou (agente, error_kind, exit code, stderr, duração...).
        """
        attempt_targets = [step["target_agent"], *step["fallback_agents"]]
        step_result = None
        last_error = None
        selected_agent = None
        normalized_target_agent = ""
        attempts: list[dict] = []
        source_agent = str(step.get("source_agent") or "").strip() or None
        delegation_id = str(step.get("delegation_id") or "").strip() or DelegateTools._new_delegation_id()

        def _cancelled_result(active_agent: str | None = None):
            if active_agent:
                attempts.append(
                    {
                        "agent": active_agent,
                        "error_kind": "cancelled",
                        "message": "execução cancelada pelo delegador",
                    }
                )
            return active_agent, None, "Execução cancelada", attempts

        for target_agent in attempt_targets:
            if callable(cancel_checker) and cancel_checker():
                return _cancelled_result()
            normalized_target_agent = normalize_agent_fn(target_agent)
            delegation = {
                "task": step["request"],
                "context": step["context"],
                "delegation_id": delegation_id,
                "chain": DelegateTools._delegation_chain(source_agent, normalized_target_agent or target_agent),
                "tool_call_id": str(step.get("tool_call_id") or ""),
                "source_run_id": str(step.get("source_run_id") or ""),
                "step_index": step.get("step_index", 0),
            }
            parent_run_id = str(step.get("parent_run_id") or "").strip()
            if parent_run_id:
                # Delegação a partir de uma task de workflow: o run filho herda o
                # prefixo do run da task, para que as guardas de workflow (sem
                # cascatas) valham em qualquer profundidade.
                delegation["parent_run_id"] = parent_run_id
                delegation["run_id"] = f"{parent_run_id}-d{uuid.uuid4().hex[:8]}"
            role = str(step.get("role") or "").strip()
            access_list = step.get("access_list") or []
            if role:
                delegation["role"] = role
            if access_list:
                delegation["access_list"] = list(access_list)
            try:
                delegate_options: _DelegateOptions = {
                    "delegation": delegation,
                    "delegation_only": True,
                    "protocol_mode": "delegation",
                    # Agente falando com agente: template próprio, sem o
                    # contexto da conversa humana (quimera/delegate_prompt.md).
                    "prompt_kind": PromptKind.DELEGATION,
                    "primary": False,
                    "silent": False,
                    "show_output": False,
                    "persist_history": True,
                    "history_snapshot": [],
                    "max_retries": 3,
                    "from_agent": source_agent,
                    "progress_callback": progress_callback,
                }
                if cancel_handle is not None and DelegateTools._accepts_keyword(
                    delegate_fn,
                    "cancel_handle",
                ):
                    delegate_options["cancel_handle"] = cancel_handle
                result = delegate_fn(normalized_target_agent, **delegate_options)
            except Exception as dispatch_error:
                if callable(cancel_checker) and cancel_checker():
                    return _cancelled_result(target_agent)
                last_error = str(dispatch_error)
                attempt_record: dict = {"agent": target_agent}
                if isinstance(dispatch_error, DelegationDispatchError):
                    attempt_record.update(dispatch_error.receipt)
                attempt_record.setdefault("error_kind", "dispatch_error")
                attempt_record.setdefault("message", last_error)
                attempts.append(attempt_record)
                logger.warning(
                    "delegate: dispatch to '%s' failed: %s",
                    target_agent, last_error,
                )
                continue
            if result is None:
                if callable(cancel_checker) and cancel_checker():
                    return _cancelled_result(target_agent)
                last_error = f"Agent '{target_agent}' returned no response"
                attempts.append(
                    {
                        "agent": target_agent,
                        "error_kind": "empty_response",
                        "message": last_error,
                    }
                )
                logger.warning(
                    "delegate: dispatch to '%s' returned no response",
                    target_agent,
                )
                continue
            selected_agent = target_agent
            step_result = str(result)
            if cleanup_callback and normalized_target_agent:
                try:
                    cleanup_callback(normalized_target_agent)
                except Exception:
                    logger.warning(
                        "cleanup_callback failed for %s",
                        normalized_target_agent, exc_info=True,
                    )
            break

        if step_result is None:
            if cleanup_callback and normalized_target_agent:
                try:
                    cleanup_callback(normalized_target_agent)
                except Exception:
                    logger.warning(
                        "cleanup_callback failed for %s",
                        normalized_target_agent, exc_info=True,
                    )
            error_detail = (
                f"{last_error}. Tried: {', '.join(attempt_targets)}"
                if last_error
                else f"No response from any target. Tried: {', '.join(attempt_targets)}"
            )
            return None, None, error_detail, attempts

        return selected_agent, step_result, None, attempts

    @staticmethod
    def _build_failure_receipt(
        failures: list[tuple[int, dict, str | None, list[dict]]],
    ) -> dict | None:
        """Monta o recibo estruturado de falha a partir dos steps que falharam."""
        steps_out: list[dict] = []
        for step_index, step, error, attempts in failures:
            item: dict = {
                "step": step_index,
                "target_agent": step.get("target_agent"),
            }
            if error:
                item["error"] = error
            if attempts:
                item["attempts"] = attempts
            steps_out.append(item)
        if not steps_out:
            return None
        receipt: dict = {"steps": steps_out}
        host = _get_host_memory_snapshot()
        if host:
            receipt["host"] = host
        return receipt

    @staticmethod
    def _build_fallback_receipt(
        successes: list[tuple[int, dict, str | None, list[dict]]],
    ) -> dict | None:
        """Monta o recibo de fallback: steps que sucederam após tentativas falhas.

        Sem snapshot de host — o estado da máquina no momento do sucesso não
        representa o momento das falhas e induziria diagnóstico errado.
        """
        steps_out: list[dict] = []
        for step_index, step, selected_agent, attempts in successes:
            if not attempts:
                continue
            steps_out.append(
                {
                    "step": step_index,
                    "target_agent": step.get("target_agent"),
                    "selected_agent": selected_agent,
                    "attempts": attempts,
                }
            )
        if not steps_out:
            return None
        return {"steps": steps_out}

    @staticmethod
    def _fallback_executor(receipt: dict | None) -> str | None:
        """Agente que de fato executou o step 0, quando veio de fallback."""
        if not isinstance(receipt, dict):
            return None
        for entry in receipt.get("steps", []):
            if entry.get("step") == 0:
                selected = entry.get("selected_agent")
                return str(selected) if selected else None
        return None

    @staticmethod
    def _cancelled_executor(receipt: dict | None) -> str | None:
        """Agente que estava executando o step 0 quando houve cancelamento."""
        if not isinstance(receipt, dict):
            return None
        for entry in receipt.get("steps", []):
            if entry.get("step") != 0:
                continue
            for attempt in reversed(entry.get("attempts", [])):
                if attempt.get("error_kind") == "cancelled":
                    agent = attempt.get("agent")
                    return str(agent) if agent else None
        return None

    @staticmethod
    def _execute_steps_inner(
        steps: list[dict],
        delegate_fn: _DelegateFnProto,
        progress_callback: Callable[[str], None] | None,
        resolve_active_agents_fn: Callable[[], set[str]],
        normalize_agent_fn: Callable[[str | None], str],
        cleanup_callback: Callable[[str], None] | None = None,
        cancel_checker: Callable[[], bool] | None = None,
        request_cancel_event: _CancelSignal | None = None,
    ) -> ToolResult:
        """Loop sequencial de execução dos steps — reusado síncrono e assíncrono."""
        tool_name = "delegate_task"
        step_outputs: list[str] = []
        successes: list[tuple[int, dict, str | None, list[dict]]] = []
        execution_steps: list[dict] = []

        def _with_fallback_receipt(result: ToolResult) -> ToolResult:
            # Todo retorno terminal carrega os sucessos-via-fallback já obtidos,
            # senão a evidência some em wait=false (o resultado não volta ao
            # chamador, só a task).
            receipt = DelegateTools._build_fallback_receipt(successes)
            if receipt is not None:
                result.data["fallback_receipt"] = receipt
            result.data["execution_receipt"] = list(execution_steps)
            return result

        try:
            for step_index, step in enumerate(steps):
                if callable(cancel_checker) and cancel_checker():
                    return _with_fallback_receipt(ToolResult(
                        ok=False,
                        tool_name=tool_name,
                        error="Execução cancelada",
                    ))
                active_agents = resolve_active_agents_fn()
                if active_agents:
                    invalid_targets: list[str] = []
                    targets = [step["target_agent"], *step["fallback_agents"]]
                    for target in targets:
                        normalized_target = normalize_agent_fn(target)
                        if normalized_target and normalized_target not in active_agents:
                            invalid_targets.append(target)
                    if invalid_targets:
                        invalid_label = ", ".join(dict.fromkeys(invalid_targets))
                        active_label = ", ".join(sorted(active_agents))
                        return _with_fallback_receipt(ToolResult(
                            ok=False,
                            tool_name=tool_name,
                            error=(
                                f"Agents not active in current pool: {invalid_label}. "
                                f"Active agents: {active_label}"
                            ),
                        ))

                cancel_handle = (
                    _DelegateStepCancelHandle()
                    if request_cancel_event is not None
                    else None
                )
                step_done = threading.Event()
                watcher = _watch_request_cancellation(
                    request_cancel_event,
                    [cancel_handle] if cancel_handle is not None else [],
                    step_done,
                )
                try:
                    selected_agent, step_result, error, attempts = DelegateTools._execute_single_step(
                        step, delegate_fn, progress_callback, normalize_agent_fn,
                        cleanup_callback, cancel_checker, cancel_handle,
                    )
                finally:
                    step_done.set()
                    if watcher is not None:
                        watcher.join(timeout=0.1)

                if step_result is None:
                    result = ToolResult(ok=False, tool_name=tool_name, error=error)
                    receipt = DelegateTools._build_failure_receipt(
                        [(step_index, step, error, attempts)]
                    )
                    if receipt is not None:
                        result.data["failure_receipt"] = receipt
                    return _with_fallback_receipt(result)

                successes.append((step_index, step, selected_agent, attempts))
                execution_steps.append({
                    "step_index": step_index,
                    "requested_agent": step["target_agent"],
                    "executed_by": selected_agent or step["target_agent"],
                    "task_type": classify_task_type(step["request"]),
                    "result": step_result,
                })
                if len(steps) == 1:
                    step_outputs.append(step_result)
                else:
                    step_outputs.append(f"[{selected_agent}] {step_result}")

            content = "\n\n".join(step_outputs)
            return _with_fallback_receipt(
                ToolResult(ok=True, tool_name=tool_name, content=content)
            )
        except Exception as exc:
            return _with_fallback_receipt(ToolResult(
                ok=False,
                tool_name=tool_name,
                error=str(exc),
            ))

    def _execute_steps_parallel(
        self,
        steps: list[dict],
        delegate_fn: _DelegateFnProto,
        progress_callback: Callable[[str], None] | None,
        resolve_active_agents_fn: Callable[[], set[str]],
        normalize_agent_fn: Callable[[str | None], str],
        cleanup_callback: Callable[[str], None] | None = None,
        cancel_checker: Callable[[], bool] | None = None,
        request_cancel_event: _CancelSignal | None = None,
    ) -> ToolResult:
        """Execução paralela de steps — cada step roda em thread própria."""
        tool_name = "delegate_task"
        n = len(steps)
        timeout_cancelled = threading.Event()

        def is_cancelled() -> bool:
            return timeout_cancelled.is_set() or bool(
                callable(cancel_checker) and cancel_checker()
            )

        # Validate all agents before spawning threads
        active_agents = resolve_active_agents_fn()
        if active_agents:
            for step in steps:
                invalid_targets: list[str] = []
                for target in [step["target_agent"], *step["fallback_agents"]]:
                    normalized = normalize_agent_fn(target)
                    if normalized and normalized not in active_agents:
                        invalid_targets.append(target)
                if invalid_targets:
                    invalid_label = ", ".join(dict.fromkeys(invalid_targets))
                    active_label = ", ".join(sorted(active_agents))
                    return ToolResult(
                        ok=False,
                        tool_name=tool_name,
                        error=(
                            f"Agents not active in current pool: {invalid_label}. "
                            f"Active agents: {active_label}"
                        ),
                    )

        results: list[tuple[str | None, str | None, str | None, list[dict]]] = [
            (None, None, None, [])
        ] * n
        results_lock = threading.Lock()
        timed_out_indexes: set[int] = set()
        cancel_handles = [_DelegateStepCancelHandle() for _ in steps]
        steps_done = threading.Event()
        cancel_watcher = _watch_request_cancellation(
            request_cancel_event,
            cancel_handles,
            steps_done,
        )

        def run_step(idx: int, step: dict) -> None:
            step_result = DelegateTools._execute_single_step(
                step, delegate_fn, progress_callback, normalize_agent_fn,
                cleanup_callback, is_cancelled, cancel_handles[idx],
            )
            with results_lock:
                if idx not in timed_out_indexes:
                    results[idx] = step_result

        threads = [
            threading.Thread(
                target=run_step, args=(i, step), daemon=True,
                name=f"delegate-parallel-{i}",
            )
            for i, step in enumerate(steps)
        ]
        try:
            for t in threads:
                t.start()
            timeout_seconds = max(1, int(self.config.delegate_parallel_timeout_seconds))
            deadline = time.monotonic() + timeout_seconds
            for index, thread in enumerate(threads):
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    thread.join(timeout=remaining)
                if thread.is_alive():
                    with results_lock:
                        timed_out_indexes.add(index)
                        results[index] = (
                            None,
                            None,
                            f"Delegação paralela excedeu o limite de {timeout_seconds}s",
                            [
                                {
                                    "agent": steps[index]["target_agent"],
                                    "error_kind": "timeout",
                                    "message": (
                                        "delegação paralela excedeu o limite de "
                                        f"{timeout_seconds}s"
                                    ),
                                }
                            ],
                        )
                    timeout_cancelled.set()
                    cancel_handles[index].cancel()
                    thread.join(timeout=_DELEGATE_TIMEOUT_CANCEL_JOIN_SECONDS)
        finally:
            steps_done.set()
            if cancel_watcher is not None:
                cancel_watcher.join(timeout=0.1)

        if timed_out_indexes:
            if cleanup_callback:
                for index in timed_out_indexes:
                    targets = (
                        steps[index]["target_agent"],
                        *steps[index]["fallback_agents"],
                    )
                    for target in targets:
                        normalized = normalize_agent_fn(target)
                        if not normalized:
                            continue
                        try:
                            cleanup_callback(normalized)
                        except Exception:
                            logger.warning(
                                "cleanup_callback failed for %s after timeout",
                                normalized,
                                exc_info=True,
                            )

        with results_lock:
            result_snapshot = list(results)

        errors = [
            (i, err)
            for i, (_, _, err, _) in enumerate(result_snapshot)
            if err is not None
        ]
        if errors:
            error_msg = "; ".join(f"step[{i}]: {e}" for i, e in errors)
            completed = [
                f"[{selected or steps[i]['target_agent']}] {result}"
                for i, (selected, result, _, _) in enumerate(result_snapshot)
                if result is not None
            ]
            failed_result = ToolResult(
                ok=False,
                tool_name=tool_name,
                content="\n\n".join(completed),
                error=error_msg,
            )
            receipt = DelegateTools._build_failure_receipt(
                [
                    (i, steps[i], err, attempts)
                    for i, (_, _, err, attempts) in enumerate(result_snapshot)
                    if err is not None
                ]
            )
            if receipt is not None:
                failed_result.data["failure_receipt"] = receipt
            fallback_receipt = DelegateTools._build_fallback_receipt(
                [
                    (i, steps[i], selected, attempts)
                    for i, (selected, step_result, err, attempts) in enumerate(result_snapshot)
                    if err is None and step_result is not None
                ]
            )
            if fallback_receipt is not None:
                failed_result.data["fallback_receipt"] = fallback_receipt
            failed_result.data["execution_receipt"] = [
                {"step_index": i, "requested_agent": steps[i]["target_agent"],
                 "executed_by": selected or steps[i]["target_agent"],
                 "task_type": classify_task_type(steps[i]["request"]), "result": output}
                for i, (selected, output, err, _attempts) in enumerate(result_snapshot)
                if output is not None and err is None
            ]
            return failed_result

        step_outputs: list[str] = []
        successes: list[tuple[int, dict, str | None, list[dict]]] = []
        for i, (selected_agent, step_result, _, attempts) in enumerate(result_snapshot):
            if step_result is None:
                continue
            successes.append((i, steps[i], selected_agent, attempts))
            if n == 1:
                step_outputs.append(step_result)
            else:
                label = selected_agent or steps[i]["target_agent"]
                step_outputs.append(f"[{label}] {step_result}")

        result = ToolResult(ok=True, tool_name=tool_name, content="\n\n".join(step_outputs))
        fallback_receipt = DelegateTools._build_fallback_receipt(successes)
        if fallback_receipt is not None:
            result.data["fallback_receipt"] = fallback_receipt
        result.data["execution_receipt"] = [
            {"step_index": i, "requested_agent": steps[i]["target_agent"],
             "executed_by": selected or steps[i]["target_agent"],
             "task_type": classify_task_type(steps[i]["request"]), "result": output}
            for i, (selected, output, _err, _attempts) in enumerate(result_snapshot)
            if output is not None
        ]
        return result

    def _execute_tracked_sync(
        self,
        call: ToolCall,
        steps: list[dict],
        parallel: bool,
        delegate_fn: _DelegateFnProto,
        cancel_checker: Callable[[], bool] | None = None,
        request_cancel_event: _CancelSignal | None = None,
    ) -> ToolResult:
        """Executa steps bloqueando o chamador, com a delegação registrada como task.

        Mesmo substrato de acompanhamento do caminho assíncrono: task
        in_progress durante a execução e completed/failed ao final, com o
        resultado persistido. O rastreio é best-effort — sem db_path (ou com
        falha no banco) a execução segue sem registro, preservando o
        comportamento síncrono.
        """
        db_path = self._get_db_path()
        tracking: tuple[int, int] | None = None
        entry: ActiveDelegationEntry | None = None
        if db_path:
            try:
                job_id = add_job(
                    self._tracking_job_desc(steps),
                    created_by=self._tracking_created_by(call),
                    db_path=db_path,
                )
                task_id, _snapshot = self._insert_tracking_task(job_id, steps, db_path, call)
                tracking = (job_id, task_id)
                entry = _register_active_delegation(
                    task_id,
                    job_id=job_id,
                    source_agent=self._normalize_agent_identity(
                        steps[0].get("source_agent")
                    ),
                    targets=tuple(step["target_agent"] for step in steps),
                )
            except Exception as exc:
                logger.warning("delegate tracking: failed to create job/task: %s", exc)

        effective_cancel_event = request_cancel_event
        effective_cancel_checker = cancel_checker
        if entry is not None:
            effective_cancel_event = _AnyCancelSignal(
                request_cancel_event, entry.cancel_event,
            )

            def effective_cancel_checker() -> bool:
                return bool(
                    (callable(cancel_checker) and cancel_checker())
                    or entry.cancel_event.is_set()
                )

        try:
            if parallel and len(steps) > 1:
                result = self._execute_steps_parallel(
                    steps,
                    delegate_fn,
                    self._progress_callback_for(call),
                    self._resolve_active_agents,
                    self._normalize_agent_identity,
                    cleanup_callback=self._cleanup_callback,
                    cancel_checker=effective_cancel_checker,
                    request_cancel_event=effective_cancel_event,
                )
            else:
                result = self._execute_steps_inner(
                    steps,
                    delegate_fn,
                    self._progress_callback_for(call),
                    self._resolve_active_agents,
                    self._normalize_agent_identity,
                    cleanup_callback=self._cleanup_callback,
                    cancel_checker=effective_cancel_checker,
                    request_cancel_event=effective_cancel_event,
                )
        finally:
            if tracking is not None:
                _unregister_active_delegation(tracking[1])

        if tracking is not None:
            job_id, task_id = tracking
            self._finalize_tracking(
                job_id, task_id, result, db_path, cancel_entry=entry,
            )
            result.data["job_id"] = job_id
            result.data["task_id"] = task_id
            if entry is not None and entry.cancelled:
                result.data["task_status"] = "cancelled"
            else:
                result.data["task_status"] = "completed" if result.ok else "failed"
            if result.ok:
                footer = (
                    f"[delegação registrada como task {task_id} (job {job_id}); "
                    "resultado persistido — consultável via list_tasks]"
                )
                result.content = f"{result.content}\n\n{footer}" if result.content else footer
        return result

    @staticmethod
    def _truncate_delegate_text(value: str, max_chars: int, label: str) -> tuple[str, str | None]:
        """Trunca texto acima do limite, deixando marcador no payload e devolvendo aviso.

        O marcador é embutido no próprio texto para que o agente alvo saiba que
        recebeu conteúdo incompleto; o aviso retornado é anexado ao resultado da
        tool para que o agente chamador também fique ciente do corte.
        """
        if len(value) <= max_chars:
            return value, None
        original_len = len(value)
        marker = (
            f"\n...[truncado pela tool delegate_task: {label} original tinha "
            f"{original_len} caracteres, limite {max_chars}]"
        )
        truncated = value[: max(0, max_chars - len(marker))] + marker
        warning = (
            f"{label} excedeu o limite de {max_chars} caracteres e foi truncado "
            f"({original_len} → {max_chars}); o excedente não foi enviado ao agente."
        )
        return truncated, warning

    @staticmethod
    def _attach_truncation_warnings(result: ToolResult, warnings: list[str]) -> ToolResult:
        """Anexa avisos de truncamento de entrada ao resultado da delegação."""
        if not warnings:
            return result
        result.data["truncation_warnings"] = list(warnings)
        notice = "\n".join(f"⚠ Aviso de truncamento: {w}" for w in warnings)
        if result.ok:
            result.content = f"{notice}\n\n{result.content}" if result.content else notice
        return result

    def delegate_task(self, call: ToolCall) -> ToolResult:
        """Despacha uma tarefa para outro agente Quimera via MCP tool."""
        if not self.is_delegate_available():
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error="Agent dispatch not available in this context",
            )
        # A checagem acima estabelece o invariante; o callback principal só é
        # instalado por set_delegate_fn, que não aceita None.
        delegate_fn = cast(_DelegateFnProto, self._delegate_fn)
        if callable(self._active_agents_provider) and not self._resolve_active_agents():
            suspended = self._resolve_agent_suspensions()
            retry_values = [
                value["retry_after_s"]
                for value in suspended.values()
                if isinstance(value.get("retry_after_s"), int)
            ]
            detail = (
                f" Primeiro agente suspenso deve voltar em {min(retry_values)} s."
                if retry_values else ""
            )
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error=f"Nenhum agente esta disponivel para delegacao no momento.{detail}",
            )
        arguments = call.arguments if isinstance(call.arguments, dict) else {}
        target_agent_raw = arguments.get("target_agent")
        request_raw = arguments.get("request")
        context_raw = arguments.get("context")
        role_raw = arguments.get("role")
        access_list_raw = arguments.get("access_list")
        fallback_agents_raw = arguments.get("fallback_agents")
        steps_raw = arguments.get("steps")

        calling_agent = self._get_calling_agent(call)
        caller_run_id = TrustedToolExecutionContext.from_trusted_metadata(call.metadata).run_id
        # Id da chamada de tool que originou a delegação: o feed usa para ligar
        # o evento ao preview da própria chamada em vez de adivinhar por agente.
        caller_tool_call_id = str(call.call_id or call.metadata.get("tool_call_id") or "")
        workflow_parent_run_id = caller_run_id if is_workflow_task_run(caller_run_id) else ""

        orchestrator = (
            self._orchestrator_provider()
            if callable(self._orchestrator_provider)
            else None
        )
        is_orchestrator_call = bool(
            calling_agent
            and orchestrator
            and self._normalize_agent_identity(orchestrator) == calling_agent
        )

        if orchestrator and calling_agent and not is_orchestrator_call:
            # Only block re-delegation for agents that were themselves delegated to by the
            # orchestrator. Agents called directly by the human (parent_agent is None or
            # not the orchestrator) must not be silently blocked — that would break explicit
            # prefix routing like `/codex ...` while orchestrator mode is active.
            parent_of_caller = self._get_parent_agent(call)
            is_in_orchestrated_chain = (
                parent_of_caller is not None
                and parent_of_caller == self._normalize_agent_identity(orchestrator)
            )
            if is_in_orchestrated_chain:
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error=(
                        f"Agent '{calling_agent}' cannot re-delegate while orchestrator mode is active. "
                        "Only the orchestrator may delegate."
                    ),
                )

        truncation_warnings: list[str] = []
        target_agent = str(target_agent_raw).strip() if isinstance(target_agent_raw, str) else ""
        request = str(request_raw).strip() if isinstance(request_raw, str) else ""
        request, request_warning = self._truncate_delegate_text(
            request, self._DELEGATE_MAX_REQUEST_CHARS, "request",
        )
        if request_warning:
            truncation_warnings.append(request_warning)

        if calling_agent and self._normalize_agent_identity(target_agent) == calling_agent:
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error=f"Agent '{target_agent}' cannot delegate to itself",
            )

        context = ""
        if context_raw is not None:
            if not isinstance(context_raw, str):
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error="'context' must be a string when provided",
                )
            context = context_raw.strip()
            context, context_warning = self._truncate_delegate_text(
                context, self._DELEGATE_MAX_CONTEXT_CHARS, "context",
            )
            if context_warning:
                truncation_warnings.append(context_warning)

        try:
            role = self._normalize_role(role_raw)
            access_list = self._normalize_access_list(access_list_raw)
        except ValueError as exc:
            return ToolResult(ok=False, tool_name=call.name, error=str(exc))

        fallback_agents: list[str] = []
        fallback_identities = {self._normalize_agent_identity(target_agent)}
        if calling_agent:
            fallback_identities.add(calling_agent)
        if fallback_agents_raw is not None:
            if not isinstance(fallback_agents_raw, list):
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error="'fallback_agents' must be a list of strings when provided",
                )
            for item in fallback_agents_raw:
                if not isinstance(item, str) or not item.strip():
                    return ToolResult(
                        ok=False,
                        tool_name=call.name,
                        error="'fallback_agents' must contain only non-empty strings",
                    )
                normalized_item = self._normalize_agent_identity(item)
                if normalized_item in fallback_identities:
                    continue
                fallback_identities.add(normalized_item)
                fallback_agents.append(item.strip())

        if not target_agent or not request:
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error="Both 'target_agent' and 'request' are required",
            )
        steps: list[dict] = [
            {
                "target_agent": target_agent,
                "request": request,
                "context": context,
                "role": role,
                "access_list": access_list,
                "fallback_agents": fallback_agents,
                "source_agent": calling_agent or "",
                "delegation_id": self._new_delegation_id(),
                "parent_run_id": workflow_parent_run_id,
                "tool_call_id": caller_tool_call_id,
                "source_run_id": caller_run_id or "",
                "step_index": 0,
            }
        ]

        _ORCHESTRATOR_MAX_STEPS = 3

        if steps_raw is not None:
            if not isinstance(steps_raw, list):
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error="'steps' must be a list of objects when provided",
                )
            if is_orchestrator_call and 1 + len(steps_raw) > _ORCHESTRATOR_MAX_STEPS:
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error=(
                        f"Orchestrator mode allows at most {_ORCHESTRATOR_MAX_STEPS} steps "
                        f"(got {1 + len(steps_raw)}). Split into smaller delegations."
                    ),
                )
            for idx, item in enumerate(steps_raw):
                if not isinstance(item, dict):
                    return ToolResult(
                        ok=False,
                        tool_name=call.name,
                        error=f"steps[{idx}] must be an object",
                    )
                extra_agent = item.get("target_agent")
                extra_task = item.get("request")
                extra_context = item.get("context")
                extra_role = item.get("role")
                extra_access_list = item.get("access_list")
                extra_fallback = item.get("fallback_agents", [])

                if not isinstance(extra_agent, str) or not extra_agent.strip():
                    return ToolResult(
                        ok=False,
                        tool_name=call.name,
                        error=f"steps[{idx}].target_agent must be a non-empty string",
                    )
                if calling_agent and self._normalize_agent_identity(extra_agent) == calling_agent:
                    return ToolResult(
                        ok=False,
                        tool_name=call.name,
                        error=f"steps[{idx}]: agent '{extra_agent}' cannot delegate to itself",
                    )
                if not isinstance(extra_task, str) or not extra_task.strip():
                    return ToolResult(
                        ok=False,
                        tool_name=call.name,
                        error=f"steps[{idx}].request must be a non-empty string",
                    )
                if extra_context is not None and not isinstance(extra_context, str):
                    return ToolResult(
                        ok=False,
                        tool_name=call.name,
                        error=f"steps[{idx}].context must be a string when provided",
                    )
                try:
                    normalized_role = self._normalize_role(extra_role, f"steps[{idx}].role")
                    normalized_access_list = self._normalize_access_list(
                        extra_access_list,
                        f"steps[{idx}].access_list",
                    )
                except ValueError as exc:
                    return ToolResult(ok=False, tool_name=call.name, error=str(exc))
                if not isinstance(extra_fallback, list):
                    return ToolResult(
                        ok=False,
                        tool_name=call.name,
                        error=f"steps[{idx}].fallback_agents must be a list",
                    )
                normalized_extra_fallback: list[str] = []
                extra_fallback_identities = {self._normalize_agent_identity(extra_agent)}
                if calling_agent:
                    extra_fallback_identities.add(calling_agent)
                for fb_idx, fb in enumerate(extra_fallback):
                    if not isinstance(fb, str) or not fb.strip():
                        return ToolResult(
                            ok=False,
                            tool_name=call.name,
                            error=(
                                f"steps[{idx}].fallback_agents[{fb_idx}] "
                                "must be a non-empty string"
                            ),
                        )
                    normalized_fb = self._normalize_agent_identity(fb)
                    if normalized_fb in extra_fallback_identities:
                        continue
                    extra_fallback_identities.add(normalized_fb)
                    normalized_extra_fallback.append(fb.strip())

                normalized_context = extra_context.strip() if isinstance(extra_context, str) else ""
                normalized_context, step_context_warning = self._truncate_delegate_text(
                    normalized_context,
                    self._DELEGATE_MAX_CONTEXT_CHARS,
                    f"steps[{idx}].context",
                )
                if step_context_warning:
                    truncation_warnings.append(step_context_warning)
                normalized_task = extra_task.strip()
                normalized_task, step_task_warning = self._truncate_delegate_text(
                    normalized_task,
                    self._DELEGATE_MAX_REQUEST_CHARS,
                    f"steps[{idx}].request",
                )
                if step_task_warning:
                    truncation_warnings.append(step_task_warning)
                steps.append(
                    {
                        "target_agent": extra_agent.strip(),
                        "request": normalized_task,
                        "context": normalized_context,
                        "role": normalized_role,
                        "access_list": normalized_access_list,
                        "fallback_agents": normalized_extra_fallback,
                        "source_agent": calling_agent or "",
                        "delegation_id": self._new_delegation_id(),
                        "parent_run_id": workflow_parent_run_id,
                        "tool_call_id": caller_tool_call_id,
                        "source_run_id": caller_run_id or "",
                        "step_index": len(steps),
                    }
                )

        parallel_raw = arguments.get("parallel")
        if parallel_raw is not None and not isinstance(parallel_raw, bool):
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error="'parallel' must be a boolean when provided",
            )
        parallel = bool(parallel_raw)

        wait_raw = arguments.get("wait")
        if wait_raw is not None and not isinstance(wait_raw, bool):
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error="'wait' must be a boolean when provided",
            )
        wait = True if wait_raw is None else wait_raw

        transport = self._get_transport(call)
        if transport == "http_mcp":
            meta_state = call.metadata.get("_mcp_state") or {}
            if meta_state.get("sse_queue") is None:
                # Streamable HTTP sem SSE não sustenta chamada bloqueante
                # longa: a delegação é sempre assíncrona neste transporte.
                wait = False

        if not wait:
            return self._attach_truncation_warnings(
                self._attach_trajectory_event(
                    self._delegate_async(call, steps, parallel), steps,
                ),
                truncation_warnings,
            )

        raw_cancel_event = call.metadata.get("_mcp_cancel_event")
        request_cancel_event = (
            raw_cancel_event
            if isinstance(raw_cancel_event, threading.Event)
            else None
        )

        def request_cancelled() -> bool:
            return bool(
                (request_cancel_event is not None and request_cancel_event.is_set())
                or (callable(self._cancel_checker) and self._cancel_checker())
            )

        if transport == "http_mcp":
            return self._attach_truncation_warnings(
                self._attach_trajectory_event(
                    self._delegate_http_async(
                        call,
                        steps,
                        parallel,
                        cancel_checker=request_cancelled,
                        request_cancel_event=request_cancel_event,
                    ),
                    steps,
                ),
                truncation_warnings,
            )

        return self._attach_truncation_warnings(
            self._attach_trajectory_event(
                self._execute_tracked_sync(
                    call,
                    steps,
                    parallel,
                    delegate_fn,
                    cancel_checker=request_cancelled,
                    request_cancel_event=request_cancel_event,
                ),
                steps,
            ),
            truncation_warnings,
        )


class DelegateToolsValidator(ValidatableTool):
    """Validação de policy para as ferramentas de delegação."""

    @staticmethod
    def _validate_role(value: object, field_name: str) -> None:
        if value is None:
            return
        if not isinstance(value, str) or value.strip() not in _DELEGATE_ROLES:
            allowed = ", ".join(sorted(_DELEGATE_ROLES))
            raise ToolPolicyError(f"{field_name} deve ser um destes valores: {allowed}")

    @staticmethod
    def _validate_access_list(value: object, field_name: str) -> None:
        if value is None:
            return
        if not isinstance(value, list):
            raise ToolPolicyError(f"{field_name} deve ser uma lista")
        for idx, item in enumerate(value):
            if not isinstance(item, str) or not item.strip():
                raise ToolPolicyError(f"{field_name}[{idx}] deve ser string não vazia")

    def _validate_delegate_task(self, call: ToolCall) -> None:
        """Valida delegate_task: bloqueia campos reservados e exige target_agent/request."""
        reserved = {
            "allowlisted",
            "approval_budget",
            "approval_scope_id",
            "transport",
            "run_id",
            "parent_run_id",
        }
        present_reserved = sorted(reserved.intersection(call.arguments))
        if present_reserved:
            raise ToolPolicyError(
                "delegate_task recebeu campos reservados não confiáveis: "
                + ", ".join(present_reserved)
            )
        target_agent = call.arguments.get("target_agent")
        request = call.arguments.get("request")
        if not isinstance(target_agent, str) or not target_agent.strip():
            raise ToolPolicyError("delegate_task requer 'target_agent' não vazio")
        if not isinstance(request, str) or not request.strip():
            raise ToolPolicyError("delegate_task requer 'request' não vazia")
        context = call.arguments.get("context")
        if context is not None and not isinstance(context, str):
            raise ToolPolicyError("delegate_task.context deve ser string quando fornecido")
        self._validate_role(call.arguments.get("role"), "delegate_task.role")
        self._validate_access_list(call.arguments.get("access_list"), "delegate_task.access_list")
        fallback_agents = call.arguments.get("fallback_agents", [])
        if fallback_agents is not None and not isinstance(fallback_agents, list):
            raise ToolPolicyError("delegate_task.fallback_agents deve ser uma lista")
        wait = call.arguments.get("wait")
        if wait is not None and not isinstance(wait, bool):
            raise ToolPolicyError("delegate_task.wait deve ser booleano quando fornecido")
        steps = call.arguments.get("steps")
        if steps is not None:
            if not isinstance(steps, list):
                raise ToolPolicyError("delegate_task.steps deve ser uma lista")
            for i, step in enumerate(steps):
                if not isinstance(step, dict):
                    raise ToolPolicyError(f"delegate_task.steps[{i}] deve ser um objeto")
                step_target = step.get("target_agent")
                step_request = step.get("request")
                if not isinstance(step_target, str) or not step_target.strip():
                    raise ToolPolicyError(f"delegate_task.steps[{i}].target_agent não pode ser vazio")
                if not isinstance(step_request, str) or not step_request.strip():
                    raise ToolPolicyError(f"delegate_task.steps[{i}].request não pode ser vazio")
                self._validate_role(step.get("role"), f"delegate_task.steps[{i}].role")
                self._validate_access_list(
                    step.get("access_list"),
                    f"delegate_task.steps[{i}].access_list",
                )

    def _validate_rate_delegation(self, call: ToolCall) -> None:
        task_id = call.arguments.get("task_id")
        step_index = call.arguments.get("step_index", 0)
        rating = call.arguments.get("rating")
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
            raise ToolPolicyError("rate_delegation requer 'task_id' inteiro positivo")
        if isinstance(step_index, bool) or not isinstance(step_index, int) or step_index < 0:
            raise ToolPolicyError("rate_delegation.step_index deve ser inteiro não negativo")
        if isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5:
            raise ToolPolicyError("rate_delegation.rating deve ser inteiro entre 1 e 5")

    def _validate_list_agents(self, call: ToolCall) -> None:
        """list_agents não requer argumentos — sempre válida."""


def register(registry, policy, config) -> DelegateTools:
    """Registra as tools de delegação no registry e a validação na policy.

    Retorna a instância de DelegateTools para que o executor possa injetar
    callbacks (set_delegate_fn, set_active_agents_provider, etc.).
    """
    delegate_tools = DelegateTools(config)
    delegate_validator = DelegateToolsValidator(config)
    for name in _DELEGATE_TOOL_NAMES:
        registry.register(name, getattr(delegate_tools, name))
    policy.register_tool_validator(_DELEGATE_TOOL_NAMES, delegate_validator)
    return delegate_tools
