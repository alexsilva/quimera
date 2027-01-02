"""Componentes de `quimera.runtime.executor`."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, ClassVar

from ..agent_identity import normalize_agent_name
from .approval import ApprovalHandler, ApprovalManager
from .approval_broker import TrustedToolExecutionContext
from .config import ToolRuntimeConfig
from .models import ToolCall, ToolResult
from .policy import ToolPolicy, ToolPolicyError
from .registry import ToolRegistry
from .tool_metadata import ORCHESTRATOR_READ_ONLY_TOOLS, get_tool_metadata
from .tools import browser as browser_tools
from .tools import delegate as delegate_module
from .tools import files as files_tools
from .tools import git
from .tools import host as host_tools
from .tools import interaction as interaction_tools
from .tools import mcp_clients as mcp_clients_tools
from .tools import memory as memory_tools
from .tools import patch as patch_tools
from .tools import search as search_tools
from .tools import shell as shell_tools
from .tools import state as state_tools
from .tools import tasks as tasks_tools
from .tools import todo as todo_tools
from .tools import tui as tui_tools
from .tools import web as web_tools
from .tools import workflows as workflows_tools

_logger = logging.getLogger(__name__)


@dataclass
class ToolExecutorWiring:
    """Guarda as injeções aplicadas a um ToolExecutor para replay em forks.

    Cada campo corresponde a um ponto de injeção nomeado e público do executor.
    Registrar as dependências explicitamente permite reconstruir a fiação de um
    executor isolado sem copiar estado mutável interno (registry, tools,
    callbacks de spinner, escopos de aprovação), que é justamente o que torna o
    compartilhamento entre execuções concorrentes inseguro.
    """

    _SETTERS: ClassVar[tuple[tuple[str, str], ...]] = (
        ("delegate_fn", "set_delegate_fn"),
        ("background_delegate_fn", "set_background_delegate_fn"),
        ("task_create_fn", "set_task_create_fn"),
        ("workflow_service", "set_workflow_service"),
        ("delegation_run_lookup", "set_delegation_run_lookup"),
        ("active_agents_provider", "set_active_agents_provider"),
        ("agent_suspensions_provider", "set_agent_suspensions_provider"),
        ("agent_stats_provider", "set_agent_stats_provider"),
        ("orchestrator_provider", "set_orchestrator_provider"),
        ("cancel_checker", "set_cancel_checker"),
        ("agent_cleanup_callback", "set_agent_cleanup_callback"),
        ("ask_user_fn", "set_ask_user_fn"),
        ("update_state_fn", "set_update_state_fn"),
        ("tool_preview_callback", "set_tool_preview_callback"),
        ("tool_progress_callback", "set_tool_progress_callback"),
        ("capture_tui_screenshot_provider", "set_capture_tui_screenshot_provider"),
    )

    delegate_fn: Callable | None = None
    background_delegate_fn: Callable | None = None
    task_create_fn: Callable | None = None
    workflow_service: object | None = None
    delegation_run_lookup: Callable | None = None
    active_agents_provider: Callable | None = None
    agent_suspensions_provider: Callable | None = None
    agent_stats_provider: Callable | None = None
    orchestrator_provider: Callable | None = None
    cancel_checker: Callable | None = None
    agent_cleanup_callback: Callable | None = None
    ask_user_fn: Callable | None = None
    update_state_fn: Callable | None = None
    tool_preview_callback: Callable | None = None
    tool_progress_callback: Callable | None = None
    capture_tui_screenshot_provider: object | None = None

    def apply_to(self, executor: "ToolExecutor") -> None:
        """Reaplica as injeções registradas em outro executor."""
        for attribute, setter_name in self._SETTERS:
            value = getattr(self, attribute)
            if value is not None:
                getattr(executor, setter_name)(value)

    # Subconjunto que torna delegate_task/create_task/list_agents operáveis. Fica fora
    # tudo que é escopo do chat (cancel_checker, ask_user, preview/progress),
    # que não pode vazar para um executor isolado. A captura de tela da TUI
    # entra: é diagnóstico global da sessão (só existe com --debug), não
    # pertence a um turno, e um revisor delegado por API precisa enxergar a
    # mesma tela que o agente do chat.
    _DELEGATION_SETTERS: ClassVar[tuple[tuple[str, str], ...]] = (
        ("delegate_fn", "set_delegate_fn"),
        ("background_delegate_fn", "set_background_delegate_fn"),
        ("task_create_fn", "set_task_create_fn"),
        ("workflow_service", "set_workflow_service"),
        ("delegation_run_lookup", "set_delegation_run_lookup"),
        ("active_agents_provider", "set_active_agents_provider"),
        ("agent_suspensions_provider", "set_agent_suspensions_provider"),
        ("agent_stats_provider", "set_agent_stats_provider"),
        ("orchestrator_provider", "set_orchestrator_provider"),
        ("capture_tui_screenshot_provider", "set_capture_tui_screenshot_provider"),
    )

    def apply_delegation_to(self, executor: "ToolExecutor") -> None:
        """Reaplica só a fiação de delegação em um executor isolado.

        Drivers de API (claudecloud, codexcloud) executam tools no executor
        do próprio AgentClient. Um delegado criado com executor nu não enxerga
        ``delegate_task``/``create_task`` — ao contrário dos CLIs, que chegam ao executor
        primário pelo servidor MCP compartilhado — e não consegue subdelegar.
        """
        for attribute, setter_name in self._DELEGATION_SETTERS:
            value = getattr(self, attribute)
            if value is not None:
                getattr(executor, setter_name)(value)


class ToolExecutor:
    """Executa chamadas estruturadas de ferramentas com validação e aprovação."""

    _ALIASES: ClassVar[dict[str, str]] = {
        "run": "run_shell",
        "execute_command": "exec_command",
    }

    # Atribuídos só por ``_register_builtin_tools``, que o ``__init__`` chama
    # antes de devolver a instância (forks incluídos): nunca são None em uso.
    _shell_tools: shell_tools.ShellTool
    _browser_tools: browser_tools.BrowserTool
    _task_tools: tasks_tools.TaskTools
    _workflow_tools: workflows_tools.WorkflowTools
    _delegate_tools: delegate_module.DelegateTools
    _interaction_tools: interaction_tools.InteractionTools
    _state_tools: state_tools.StateTools
    _host_tools: host_tools.HostTools
    _tui_tools: tui_tools.TuiTools
    _search_tools: search_tools.ToolSearchTools

    def __init__(
            self,
            config: ToolRuntimeConfig,
            approval_handler: ApprovalManager | ApprovalHandler | None,
            registry: ToolRegistry | None = None,
            policy: ToolPolicy | None = None,
    ) -> None:
        """Inicializa uma instância de ToolExecutor."""
        self.config = config
        self.approval_manager = self._coerce_approval_manager(config, approval_handler)
        self._approval_handler = approval_handler or self.approval_manager
        # Alias público mantido para compatibilidade. O runtime interno usa o
        # manager; quem precisa da engine canônica pode acessar
        # ``approval_manager.governance`` explicitamente.
        self.approval_broker = self.approval_manager
        self.approval_governance = self.approval_manager.governance
        self.registry = registry or ToolRegistry()
        self.policy = policy or ToolPolicy(config)
        self._wiring = ToolExecutorWiring()
        self._tool_preview_callback = None
        self._tool_progress_callback = None
        self._register_builtin_tools()

    @staticmethod
    def _coerce_approval_manager(
        config: ToolRuntimeConfig,
        approval_handler: ApprovalManager | ApprovalHandler | None,
    ) -> ApprovalManager:
        if isinstance(approval_handler, ApprovalManager):
            return approval_handler
        return ApprovalManager(config, base_handler=approval_handler)

    def set_tool_progress_callback(self, fn) -> None:
        """Registra um callback para reporte de progresso durante a execução de tools.
        Assinatura esperada: fn(message: str) -> None
        """
        self._wiring.tool_progress_callback = fn
        self._tool_progress_callback = fn
        self._delegate_tools.set_progress_callback(fn)
        self._host_tools._set_progress_callback(fn)

    def _register_builtin_tools(self) -> None:
        """Registra todas as ferramentas builtin usando os módulos register()."""
        files_tools.register(self.registry, self.policy, self.config)
        patch_tools.register(self.registry, self.policy, self.config)
        self._shell_tools = shell_tools.register(self.registry, self.policy, self.config)
        web_tools.register(self.registry, self.policy, self.config)
        self._browser_tools = browser_tools.register(self.registry, self.policy, self.config)
        self._task_tools = tasks_tools.register(self.registry, self.policy, self.config)
        self._workflow_tools = workflows_tools.register(self.registry, self.policy, self.config)
        todo_tools.register(self.registry, self.policy, self.config)
        memory_tools.register(self.registry, self.policy, self.config)
        self._delegate_tools = delegate_module.register(self.registry, self.policy, self.config)
        self._interaction_tools = interaction_tools.register(self.registry, self.policy, self.config)
        self._state_tools = state_tools.register(self.registry, self.policy, self.config)
        git.register(self.registry, self.policy, self.config)
        self._host_tools = host_tools.register(self.registry, self.policy, self.config)
        self._tui_tools = tui_tools.register(self.registry, self.policy, self.config)
        mcp_clients_tools.register(self.registry, self.policy, self.config)
        # A tool de descoberta resolve o catálogo real deste executor (forks
        # incluídos: _register_builtin_tools roda por instância).
        self._search_tools = search_tools.register(self.registry, self.policy, self.config)
        self._search_tools.set_executor(self)

    def close_command_sessions_for_run(self, run_id: str) -> list[int]:
        """Encerra comandos persistentes deixados pelo run informado."""
        if self._shell_tools is None:
            return []
        return self._shell_tools.close_command_sessions_for_run(run_id)

    def fork_for_concurrent_run(self) -> "ToolExecutor":
        """Cria um executor isolado para uma execução concorrente.

        Um executor aceita chamadas paralelas do mesmo ciclo, mas não deve ser
        compartilhado entre ciclos concorrentes de agentes: callbacks de
        spinner, ciclo de approve-all e serviços stateful pertencem à execução.
        Compartilhar a mesma instância entre runs faz o término de uma desligar
        aprovação e spinner das outras.

        O fork reconstrói registry, policy e tools do zero (sem cópia rasa de
        estado mutável) e reaplica apenas as injeções nomeadas guardadas em
        ``ToolExecutorWiring``, preservando delegate, cancelamento, ask_user e
        demais integrações. As listas de ferramentas bloqueadas e permitidas
        são copiadas por valor para manter o modo de execução vigente no fork.
        """
        forked = ToolExecutor(
            config=self.config,
            approval_handler=self.approval_manager.fork_for_concurrent_run(),
        )
        forked.policy.blocked_tools = list(self.policy.blocked_tools)
        forked.policy.allowed_tools = (
            None
            if self.policy.allowed_tools is None
            else list(self.policy.allowed_tools)
        )
        self._wiring.apply_to(forked)
        return forked

    @property
    def approval_handler(self):
        """Acesso ao handler de aprovação (para pré-aprovação externa)."""
        return self._approval_handler

    def set_spinner_callbacks(self, suspend_spinner_fn, resume_spinner_fn):
        """Define callbacks para pausar/retomar o spinner durante input de aprovação."""
        self.approval_manager.set_spinner_callbacks(suspend_spinner_fn, resume_spinner_fn)

    def set_approval_cancel_event(self, cancel_event) -> None:
        """Define evento de cancelamento para interromper prompts de aprovação."""
        self.approval_manager.set_cancel_event(cancel_event)

    def bind_approval_cancel_event(self, cancel_event) -> object | None:
        """Associa um cancel_event de aprovação à thread atual com restauração segura.

        Retorna o valor anterior vinculado à thread (ou None). Permite que
        clients concorrentes compartilhando este executor usem cancel_events
        próprios sem sobrescrever o cancel_event uns dos outros.
        """
        binder = getattr(self.approval_manager, "bind_cancel_event", None)
        if callable(binder):
            return binder(cancel_event)
        return None

    def get_thread_approval_cancel_event(self) -> object | None:
        """Lê o cancel_event de aprovação vinculado à thread atual."""
        getter = getattr(self.approval_manager, "get_thread_cancel_event", None)
        if callable(getter):
            return getter()
        return None

    def process_pending_input_once(self) -> bool:
        """Processa uma pergunta pendente do InputBroker na thread atual."""
        process = getattr(self.approval_manager, "process_pending_input_once", None)
        if callable(process):
            return bool(process())
        return False

    def reset_approval_cycle(self) -> None:
        """Reseta estado de approve-all não-permanente ao fim do ciclo de tool hops."""
        self.approval_manager.reset_approve_all_after_cycle()

    def get_thread_approval_scope(self) -> str | None:
        """Lê o escopo de aprovação propagável da thread atual."""
        return self.approval_manager.get_thread_approval_scope()

    def bind_thread_approval_scope(self, scope_key: str | None) -> str | None:
        """Associa temporariamente um escopo de aprovação à thread atual."""
        return self.approval_manager.bind_thread_approval_scope(scope_key)

    def would_require_approval(self, call: ToolCall) -> bool:
        """Retorna True se a chamada passaria pelo fluxo de aprovação.

        Consolida a lógica de permissão sem duplicar as regras de política.
        Usado externamente (ex: preview de tools) para saber se o executor
        vai pedir aprovação antes de executar.
        """
        normalized_call = self._normalize_call(call)
        try:
            if self.policy.requires_validation(normalized_call):
                self.policy.validate(normalized_call)
            permission_error = None
            if self.policy.requires_path_permission(normalized_call):
                permission_error = self.policy.check_path_permission(normalized_call)
            needs_approval = self.policy.requires_approval(normalized_call)
            return self.approval_manager.would_prompt_for_call(
                normalized_call,
                needs_policy_approval=bool(needs_approval),
                permission_error=permission_error,
            )
        except Exception as exc:
            # Se validation falha, consideramos que precisa de aprovação
            # (seguro: mostra approval mesmo que não precise, nunca o contrário)
            _logger.warning(
                "would_require_approval: validação de %s falhou, assumindo aprovação: %s", call.name, exc
            )
            return True

    def is_parallel_safe(self, call: ToolCall) -> bool:
        """Indica se uma tool pode integrar um lote concorrente do modelo.

        A decisão é explícita e fail-closed: tools externas, interativas,
        mutantes ou novas sem metadata ficam seriais. Validação e autorização
        continuam ocorrendo normalmente dentro de :meth:`execute`.
        """
        normalized_call = self._normalize_call(call)
        metadata = get_tool_metadata(normalized_call.name)
        return bool(
            metadata
            and metadata.parallel_safe
            and not metadata.mutates
        )

    def set_tool_preview_callback(self, fn) -> None:
        """Registra um callback chamado antes de executar tools que NÃO passam por approval.
        Assinatura esperada: fn(tool_name: str, arguments: dict) -> None
        """
        self._wiring.tool_preview_callback = fn
        self._tool_preview_callback = fn

    def set_delegate_fn(self, fn) -> None:
        """Injeta callable para despachar tarefas a outro agente.

        Assinatura esperada: fn(agent_name: str, **options) -> str | None
        """
        self._wiring.delegate_fn = fn
        self._delegate_tools.set_delegate_fn(fn)

    def set_task_create_fn(self, fn) -> None:
        """Injeta o serviço de criação usado pela tool create_task."""
        self._wiring.task_create_fn = fn
        self._task_tools.set_create_task_fn(fn)

    def set_workflow_service(self, service) -> None:
        """Injeta o serviço de workflows usado pelas tools de workflow."""
        self._wiring.workflow_service = service
        self._workflow_tools.set_workflow_service(service)

    def is_workflows_available(self) -> bool:
        """Indica se as tools de workflow estão ligadas ao serviço da aplicação."""
        return self._workflow_tools.is_workflows_available()

    def is_tasks_available(self) -> bool:
        """Indica se a tool create_task está ligada ao serviço da aplicação."""
        return self._task_tools.is_tasks_available()

    def set_delegation_run_lookup(self, fn) -> None:
        """Injeta lookup do run ao vivo de delegações para o list_tasks.

        Assinatura esperada: fn(delegation_id: str) -> dict | None
        """
        self._wiring.delegation_run_lookup = fn
        self._task_tools.set_delegation_run_lookup(fn)

    def set_background_delegate_fn(self, fn) -> None:
        """Injeta callable isolado para delegação assíncrona via HTTP MCP.

        Deve usar dispatch services com AgentClient próprio para isolar
        cancelamentos do fluxo do chat das execuções assíncronas.
        """
        self._wiring.background_delegate_fn = fn
        self._delegate_tools.set_background_delegate_fn(fn)

    def set_active_agents_provider(self, fn) -> None:
        """Injeta provider que retorna agentes ativos no momento da delegação."""
        self._wiring.active_agents_provider = fn
        self._delegate_tools.set_active_agents_provider(fn)

    def set_agent_suspensions_provider(self, fn) -> None:
        """Injects provider for temporarily suspended agents."""
        self._wiring.agent_suspensions_provider = fn
        self._delegate_tools.set_agent_suspensions_provider(fn)

    def set_agent_stats_provider(self, fn) -> None:
        """Injeta provider de métricas observadas usado por list_agents."""
        self._wiring.agent_stats_provider = fn
        self._delegate_tools.set_agent_stats_provider(fn)

    def set_orchestrator_provider(self, fn) -> None:
        """Injeta provider que retorna o agente orquestrador ativo (ou None)."""
        self._wiring.orchestrator_provider = fn
        self._delegate_tools.set_orchestrator_provider(fn)
        self._workflow_tools.set_orchestrator_provider(fn)

    def set_cancel_checker(self, fn) -> None:
        """Injeta checker de cancelamento para tools longas."""
        self._wiring.cancel_checker = fn
        self._delegate_tools.set_cancel_checker(fn)
        self._host_tools._set_cancel_checker(fn)

    def set_agent_cleanup_callback(self, fn) -> None:
        """Injeta callback para limpeza do estado de render após delegate_task.

        Assinatura esperada: fn(agent_name: str) -> None
        Chamado após cada step de delegate_task para limpar streams transitórios.
        """
        self._wiring.agent_cleanup_callback = fn
        self._delegate_tools.set_cleanup_callback(fn)

    def is_delegate_available(self) -> bool:
        """Indica se a tool delegate_task está operável no contexto atual."""
        return self._delegate_tools.is_delegate_available()

    def set_ask_user_fn(self, fn) -> None:
        """Injeta callable que exibe pergunta com opções e lê a resposta do terminal.

        Assinatura esperada: fn(question: str, options: list[str]) -> (index: int, value: str)
        """
        self._wiring.ask_user_fn = fn
        self._interaction_tools.set_ask_user_fn(fn)

    def is_ask_user_available(self) -> bool:
        """Indica se ask_user está operável no contexto atual."""
        return self._interaction_tools.is_ask_user_available()

    def set_update_state_fn(self, fn) -> None:
        """Injeta callable que aplica um payload de atualização ao shared_state.

        Assinatura esperada: fn(payload: dict) -> bool
        """
        self._wiring.update_state_fn = fn
        self._state_tools.set_update_state_fn(fn)

    def is_update_state_available(self) -> bool:
        """Indica se update_shared_state está operável no contexto atual."""
        return self._state_tools.is_update_state_available()

    def set_capture_tui_screenshot_provider(self, provider) -> None:
        """Injeta a captura de tela da TUI (``TuiScreenshotProvider``).

        Só o wiring da aplicação injeta, e só com ``--debug`` e a interface
        Textual ativa; sem provider a tool ``capture_tui_screenshot`` sai do catálogo.
        """
        self._wiring.capture_tui_screenshot_provider = provider
        self._tui_tools.set_screenshot_provider(provider)

    def is_capture_tui_screenshot_available(self) -> bool:
        """Indica se capture_tui_screenshot está operável no contexto atual."""
        return self._tui_tools.is_capture_tui_screenshot_available()

    def execute(self, call: ToolCall, progress_callback: Callable[[str], None] | None = None) -> ToolResult:
        """Executa um ToolCall com política de aprovação.

        Se aprovação for necessária, bloqueia no approval_handler
        até obter decisão do humano (ApprovalManager).
        """
        normalized_call = self._with_tool_call_id(self._normalize_call(call))
        try:
            self._validate_orchestrator_tool_profile(normalized_call)
            # O callback por chamada viaja na metadata até a tool. Não grave o
            # valor nos helpers compartilhados: tools/call MCP e lotes nativos
            # podem executar em threads diferentes com callbacks distintos.
            effective_progress_callback = progress_callback or self._tool_progress_callback
            if effective_progress_callback:
                normalized_call = ToolCall(
                    name=normalized_call.name,
                    arguments=normalized_call.arguments,
                    call_id=normalized_call.call_id,
                    metadata={
                        **normalized_call.metadata,
                        "_tool_progress_callback": effective_progress_callback,
                    },
                )
            if self.policy.requires_validation(normalized_call):
                self.policy.validate(normalized_call)

            # Verifica se precisa de aprovação (mutação ou permissão)
            permission_error = None
            if self.policy.requires_path_permission(normalized_call):
                permission_error = self.policy.check_path_permission(normalized_call)
            needs_approval = self.policy.requires_approval(normalized_call)

            # Emite preview operacional antes do approval para que o usuário
            # veja qual ferramenta está prestes a ser executada,
            # independentemente de approval ser necessário ou não.
            if self._tool_preview_callback is not None:
                try:
                    self._tool_preview_callback(
                        normalized_call.name,
                        normalized_call.arguments,
                        normalized_call.metadata,
                    )
                except TypeError:
                    self._tool_preview_callback(
                        normalized_call.name,
                        normalized_call.arguments,
                    )

            with self._approval_scope_from_metadata(normalized_call):
                approved = self.approval_manager.authorize_call(
                    normalized_call,
                    needs_policy_approval=bool(needs_approval),
                    permission_error=permission_error,
                )
            if not approved:
                return ToolResult(
                    ok=False,
                    tool_name=normalized_call.name,
                    # O manager só devolve o veredito: a negativa pode ter
                    # vindo do humano, do prazo ou da política de uma
                    # execução sem humano. O texto não atribui a ninguém.
                    error=(
                        "Execução não aprovada: o pedido de aprovação foi negado "
                        "ou ficou sem resposta"
                    ),
                )

            handler = self.registry.get(normalized_call.name)
            with self.approval_manager.guard_execution(normalized_call):
                return handler(normalized_call)
        except ToolPolicyError as exc:
            return ToolResult(ok=False, tool_name=normalized_call.name, error=str(exc))
        except Exception as exc:  # noqa: BLE001
            return ToolResult(ok=False, tool_name=normalized_call.name, error=f"Falha inesperada: {exc}")

    def _validate_orchestrator_tool_profile(self, call: ToolCall) -> None:
        context = TrustedToolExecutionContext.from_trusted_metadata(call.metadata)
        caller = normalize_agent_name(context.agent_name)
        provider = self._wiring.orchestrator_provider
        orchestrator = provider() if callable(provider) else None
        expected = normalize_agent_name(orchestrator)
        if caller and expected and caller == expected:
            if call.name not in ORCHESTRATOR_READ_ONLY_TOOLS and call.name != "search_tools":
                raise ToolPolicyError(
                    f"Tool '{call.name}' is not allowed by the orchestrator read-only profile."
                )

    def _normalize_call(self, call: ToolCall) -> ToolCall:
        """Canoniza aliases conhecidos de tools para aumentar robustez com modelos menos estritos."""
        canonical_name = self._ALIASES.get(call.name, call.name)
        arguments = dict(call.arguments)

        if canonical_name == "run_shell" and "command" not in arguments:
            commands = arguments.get("commands")
            if isinstance(commands, list) and len(commands) == 1 and isinstance(commands[0], str):
                arguments["command"] = commands[0]

        if canonical_name == "exec_command" and "cmd" not in arguments and "command" in arguments:
            arguments["cmd"] = arguments["command"]

        return ToolCall(
            name=canonical_name,
            arguments=arguments,
            call_id=call.call_id,
            metadata=call.metadata,
        )

    @staticmethod
    def _with_tool_call_id(call: ToolCall) -> ToolCall:
        """Garante ``metadata["tool_call_id"]`` para preview, feed e tools.

        Drivers de API trazem ``call_id`` do provedor. CLIs e MCPs externos
        chegam pelo servidor MCP sem ``call_id``, só com ``mcp_msg_id``, que é
        único apenas por conexão: o prefixo run/sessão evita colisão entre
        agentes. Sem nenhum dos dois o id fica vazio e o feed cai no fallback.
        """
        tool_call_id = call.call_id or ""
        mcp_msg_id = call.metadata.get("mcp_msg_id")
        if not tool_call_id and mcp_msg_id is not None:
            context = TrustedToolExecutionContext.from_trusted_metadata(call.metadata)
            scope = context.run_id or context.session_id or ""
            tool_call_id = f"mcp:{scope}:{mcp_msg_id}"
        if not tool_call_id:
            return call
        return ToolCall(
            name=call.name,
            arguments=call.arguments,
            call_id=call.call_id,
            metadata={**call.metadata, "tool_call_id": tool_call_id},
        )

    def _approval_scope_from_metadata(self, call: ToolCall):
        """Propaga o escopo de aprovação MCP para a thread da tool call."""
        from contextlib import contextmanager

        @contextmanager
        def _ctx():
            metadata = call.metadata if isinstance(call.metadata, dict) else {}
            state = metadata.get("_mcp_state") if isinstance(metadata, dict) else None
            scope_key = state.get("quimera_approval_scope") if isinstance(state, dict) else None
            bind_scope = getattr(self.approval_manager, "bind_thread_approval_scope", None)
            if not scope_key or not callable(bind_scope):
                yield
                return

            previous_scope = bind_scope(str(scope_key))
            try:
                yield
            finally:
                bind_scope(previous_scope)

        return _ctx()
