"""Orquestra uma rodada de chat multiagente."""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any

from ..agents.capabilities import is_user_cancelled
from ..ui.commands import MSG_EMPTY_INPUT, USER_ROLE
from ..domain.session_state import SessionRuntimeState
from ..ui.messages import format_failover_message
from .command_router import RoutingDecision
from .config import logger
from .render_event import RenderEvent


class NoAgentResponseError(RuntimeError):
    """Indica que a rodada terminou sem resposta válida de qualquer agente."""

    user_message = "Nenhum agente disponível conseguiu concluir a resposta."


@dataclass(frozen=True)
class ChatRoundContext:
    """Contexto explícito de dependências injetáveis na rodada de chat."""

    session_services: Any | None = None
    task_services: Any | None = None
    renderer: Any | None = None
    session_state: SessionRuntimeState | None = None
    parse_routing: Any | None = None
    parse_response: Any | None = None
    dispatch_services: Any | None = None
    show_system_message: Any | None = None
    ui_queue: Any | None = None
    is_cancelled: Any | None = None
    bind_agent_run: Any | None = None


class ChatRoundOrchestrator:
    """Executa o fluxo completo de uma rodada de chat."""

    def __init__(
        self,
        dispatch_services=None,
        parse_routing=None,
        agent_pool=None,
        session_services=None,
        parse_response=None,
        *,
        agent_client=None,
        turn_manager=None,
        task_services=None,
        get_agent_profile=None,
        behavior_metrics=None,
        threads=1,
        session_state=None,
        show_system_message=None,
        renderer=None,
        ui_queue=None,
        merge_staging_to_workspace=None,
        set_parallel_toolbar_state=None,
    ):
        self._dispatch_services = dispatch_services
        self._parse_routing = parse_routing
        self._agent_pool = agent_pool
        self._session_services = session_services
        self._parse_response = parse_response
        self._agent_client = agent_client
        self._turn_manager = turn_manager
        self._task_services = task_services
        self._get_agent_profile = get_agent_profile
        self._behavior_metrics = behavior_metrics
        self._threads = threads
        self._session_state = session_state
        self._set_parallel_toolbar_state_fn = set_parallel_toolbar_state
        self._show_system_message = show_system_message
        self._renderer = renderer
        self._ui_queue = ui_queue
        self._merge_staging_to_workspace_fn = merge_staging_to_workspace
        self._cancel_notice_tls = threading.local()

    # ------------------------------------------------------------------
    # Accessors de estado — SessionRuntimeState único
    # ------------------------------------------------------------------

    def _get_round_index(self) -> int:
        if self._session_state is not None:
            return self._session_state.round_index
        return 0

    def _set_round_index(self, value: int) -> None:
        if self._session_state is not None:
            self._session_state.round_index = value

    def _set_summary_agent_preference(self, value: str | None) -> None:
        if self._session_state is not None:
            self._session_state.summary_agent_preference = value

    def _snapshot_history(self) -> list:
        if self._session_state is not None:
            return list(self._session_state.history)
        return []

    def _persist_user_message(self, message: str) -> list:
        history_snapshot = self._session_services.persist_message(
            USER_ROLE,
            message,
            return_history_snapshot=True,
        )
        if isinstance(history_snapshot, list):
            return history_snapshot
        return self._snapshot_history()

    def _delegate(self, agent: str, **kwargs):
        # Toda execução iniciada pelo chat usa um runtime isolado. Isso evita
        # que o primeiro prompt concorrente siga pelo AgentClient principal
        # enquanto os seguintes usam clients forkados, produzindo dois fluxos
        # operacionais diferentes para a mesma rodada de chat.
        kwargs.setdefault("isolated_run", True)
        bind_agent_run = getattr(self._cancel_notice_tls, "bind_agent_run", None)
        if callable(bind_agent_run):
            kwargs["_chat_run_registration"] = bind_agent_run
        if self._threads > 1 and "max_retries" not in kwargs:
            # Em modo threaded cada prompt deve executar uma vez por agente;
            # retries automáticos causam efeito de loop/cascata no chat.
            kwargs["max_retries"] = 1
        return self._dispatch_services.delegate(agent, **kwargs)

    def _set_parallel_toolbar_state(
        self,
        *,
        active: int | None = None,
        queued: int | None = None,
        capacity: int | None = None,
        active_agents: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        if self._set_parallel_toolbar_state_fn is None:
            return
        try:
            self._set_parallel_toolbar_state_fn(
                active=active,
                queued=queued,
                capacity=capacity,
                active_agents=active_agents,
            )
        except AttributeError:
            return

    def _emit_event(
        self,
        event_type: str,
        payload,
        *,
        agent: str | None = None,
        metadata: dict | None = None,
    ) -> bool:
        if self._ui_queue is None:
            return False
        self._ui_queue.put(RenderEvent(event_type, payload, agent=agent, metadata=metadata))
        return True

    def _show_system(self, message: str) -> None:
        """Exibe mensagem de sistema via camada que preserva prompt quando disponível."""
        if self._emit_event(RenderEvent.SYSTEM, message):
            return
        show_system_message = self._show_system_message
        if callable(show_system_message):
            try:
                show_system_message(message)
                return
            except AttributeError:
                pass
        if self._renderer is not None:
            self._renderer.show_system(message)

    @staticmethod
    def _consume_failure_reason(dispatch_services) -> str | None:
        consume = getattr(dispatch_services, "consume_last_run_failure", None)
        if not callable(consume):
            return None
        receipt = consume()
        if not isinstance(receipt, dict) or not receipt:
            return None
        message = str(receipt.get("message") or "").strip()
        if not message:
            kind = str(receipt.get("error_kind") or "").strip().lower()
            labels = {
                "rate_limited": "Limite de requisições atingido",
                "wall_timeout": "Tempo limite de execução excedido",
                "spawn_failed": "Não foi possível iniciar o agente",
                "process_died": "O processo do agente encerrou com erro",
                "api_fatal": "Falha fatal reportada pelo provedor",
                "api_error": "Falha de comunicação com o provedor",
                "agent_comm": "Falha de comunicação com o agente",
                "invalid_output": "O agente retornou uma saída inválida",
                "empty_response": "O agente não retornou resposta",
                "client_busy": "O agente já estava ocupado",
                "cancelled": "Execução cancelada",
            }
            message = labels.get(kind, "O agente não conseguiu responder")
        message = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", message)
        message = re.sub(r"[\x00-\x1f\x7f]+", " ", message)
        message = " ".join(message.split())
        if not message:
            return None
        return message[:180] + ("…" if len(message) > 180 else "")

    def _notify_failover(
        self, agent: str, target: str, *, failure_reason: str | None = None
    ) -> None:
        """Sinaliza failover de agente como atividade estruturada.

        Transporta os campos separados (agente que falhou, alvo) em vez de uma
        frase reparseável. Cai em texto de sistema quando não há renderer com
        canal estruturado.
        """
        if self._emit_event(
            RenderEvent.AGENT_ACTIVITY,
            None,
            agent=agent,
            metadata={
                "activity": "failover",
                "target": target,
                "failure_reason": failure_reason,
            },
        ):
            return
        if self._renderer is not None:
            self._renderer.notify_agent_failover(
                agent, target=target, failure_reason=failure_reason
            )
            return
        self._show_system(format_failover_message(agent, target))

    def _show_warning(self, message: str) -> None:
        if self._emit_event(RenderEvent.WARNING, message):
            return
        if self._renderer is not None:
            self._renderer.show_warning(message)

    def _is_cancelled(self) -> bool:
        checker = getattr(self._cancel_notice_tls, "is_cancelled", None)
        if callable(checker):
            try:
                if bool(checker()):
                    return True
            except Exception:
                logger.debug("submission cancel checker falhou", exc_info=True)
        return is_user_cancelled(self._agent_client)

    def _handle_cancelled(self) -> None:
        if bool(getattr(self._cancel_notice_tls, "shown", False)):
            return
        self._cancel_notice_tls.shown = True
        if self._turn_manager is not None:
            self._turn_manager.reset()

    def _apply_runtime_context(self, ctx: ChatRoundContext) -> None:
        if ctx.session_services is not None:
            self._session_services = ctx.session_services
        if ctx.task_services is not None:
            self._task_services = ctx.task_services
        if ctx.renderer is not None:
            self._renderer = ctx.renderer
        if ctx.session_state is not None:
            self._session_state = ctx.session_state
        if ctx.parse_routing is not None:
            self._parse_routing = ctx.parse_routing
        if ctx.parse_response is not None:
            self._parse_response = ctx.parse_response
        if ctx.dispatch_services is not None:
            self._dispatch_services = ctx.dispatch_services
        if ctx.show_system_message is not None:
            self._show_system_message = ctx.show_system_message
        self._ui_queue = ctx.ui_queue

    def process(self, user, *, ctx: ChatRoundContext | None = None):
        """Implementação real do processamento de mensagens do chat."""
        if ctx is not None:
            self._apply_runtime_context(ctx)
        self._cancel_notice_tls.shown = False
        self._cancel_notice_tls.is_cancelled = ctx.is_cancelled if ctx is not None else None
        self._cancel_notice_tls.bind_agent_run = (
            ctx.bind_agent_run if ctx is not None else None
        )
        try:
            self._set_parallel_toolbar_state(
                active=0,
                queued=0,
                capacity=max(0, self._threads),
                active_agents=(),
            )
            route = RoutingDecision.coerce(self._parse_routing(user))
            first_agent = route.agent
            message = route.message
            if first_agent is None:
                return
            if not message or not message.strip():
                self._show_warning(MSG_EMPTY_INPUT.format(first_agent))
                return

            if not route.explicit and self._agent_pool is not None:
                reserved_agent = self._agent_pool.take_primary()
                if reserved_agent is not None:
                    first_agent = reserved_agent

            self._set_round_index(self._get_round_index() + 1)
            self._set_summary_agent_preference(first_agent)
            history_snapshot = self._persist_user_message(message)
            prompt_binding: dict[str, Any] = {"request_override": message}
            if history_snapshot:
                prompt_binding["history_snapshot"] = history_snapshot

            response = self._delegate(
                first_agent,
                is_first_speaker=True,
                protocol_mode="standard",
                **prompt_binding,
            )
            response, _, _, _ = self._parse_response(response)
            failure_reason = (
                self._consume_failure_reason(self._dispatch_services)
                if response is None else None
            )

            if self._is_cancelled():
                self._handle_cancelled()
                return

            if response is None:
                if self._is_cancelled():
                    self._handle_cancelled()
                    return

                fallback_candidates = [
                    agent for agent in self._agent_pool.available_agents() if agent != first_agent
                ]
                failed_agent = first_agent
                for fallback_agent in fallback_candidates:
                    if self._is_cancelled():
                        self._handle_cancelled()
                        return
                    logger.debug(
                        "no response from %s; failover to %s",
                        failed_agent, fallback_agent,
                    )
                    if self._is_cancelled():
                        self._handle_cancelled()
                        return
                    self._notify_failover(
                        failed_agent,
                        fallback_agent,
                        failure_reason=failure_reason,
                    )
                    fallback_response = self._delegate(
                        fallback_agent,
                        is_first_speaker=True,
                        primary=False,
                        protocol_mode="standard",
                        **prompt_binding,
                    )
                    fallback_response, _, _, _ = self._parse_response(
                        fallback_response
                    )
                    failure_reason = (
                        self._consume_failure_reason(self._dispatch_services)
                        if fallback_response is None else None
                    )
                    if self._is_cancelled():
                        self._handle_cancelled()
                        return
                    if fallback_response is None:
                        failed_agent = fallback_agent
                        continue
                    first_agent = fallback_agent
                    self._set_summary_agent_preference(first_agent)
                    response = fallback_response
                    break

                if response is None:
                    if self._is_cancelled():
                        self._handle_cancelled()
                        return
                    raise NoAgentResponseError(
                        "todos os agentes retornaram sem resposta válida"
                    )

            self._dispatch_services.print_response(first_agent, response)
            if response is not None:
                self._session_services.persist_message(first_agent, response)

            self._session_services.maybe_auto_summarize(preferred_agent=first_agent)
        finally:
            self._cancel_notice_tls.is_cancelled = None
            self._cancel_notice_tls.bind_agent_run = None
