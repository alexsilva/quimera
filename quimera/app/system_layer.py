"""Componentes de `quimera.app.system_layer`."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, ClassVar

from .display_service import DisplayService
from .interfaces import IAgentPool

from ..ui.commands import (
    CMD_AGENTS,
    CMD_ALIASES,
    CMD_APPROVE,
    CMD_APPROVE_ALL,
    CMD_BUGS,
    CMD_CLEAR,
    CMD_CONNECT,
    CMD_CONTEXT_BRANCH,
    CMD_CONTEXT_EDIT,
    CMD_DISCONNECT,
    CMD_CONTEXT,
    CMD_HELP,
    CMD_POLICY,
    CMD_SANDBOX,
    CMD_PROMPT,
    CMD_RULES,
    CMD_RELOAD,
    CMD_RESET,
    CMD_STATS,
    CMD_STOP,
    CMD_TASK,
    CMD_DEBATE,
    CMD_WORKFLOW,
    CMD_CONFIG,
    DEFAULT_FIRST_AGENT,
    ROUTING_PREFIX_FREEZE,
    ROUTING_PREFIX_ORCHESTRATOR,
    ROUTING_PREFIX_ROTATION,
    build_agents_help,
    build_help,
    format_cooldown,
    parse_routing_command,
)
from ..connection_configurator import ConnectionConfigurator
from ..profiles import remove_connection
from .. import profiles as _profiles
from ..profiles.base import (
    format_connection_label,
    get_connections,
    is_valid_agent_name,
    register_connection_profile,
    reload_profiles,
    set_connection,
)

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SystemLayerDependencies:
    """Dependências de composição do ``AppSystemLayer``.

    O construtor histórico permanece disponível. Este contrato existe para
    tornar o wiring principal explícito e revisável sem forçar migração de
    plugins, testes ou integrações externas.
    """

    agent_pool: IAgentPool
    renderer: Any = None
    profile_resolver: Any = None
    prompt_builder: Any = None
    history_getter: Callable | None = None
    shared_state_getter: Callable | None = None
    execution_mode_getter: Callable | None = None
    get_selected_agents: Callable | None = None
    set_selected_agents: Callable | None = None
    clear_screen: Callable | None = None
    input_status_getter: Callable | None = None
    redisplay_prompt: Callable | None = None
    output_lock: Any = None
    prompt_owner_thread_id_getter: Callable | None = None
    read_user_input: Callable | None = None
    task_command_handler: Callable | None = None
    debate_command_handler: Callable | None = None
    workflow_command_handler: Callable | None = None
    bugs_command_handler: Callable | None = None
    stats_command_handler: Callable | None = None
    session_state_manager: Any = None
    approval_handler_getter: Callable | None = None
    context_manager: Any = None
    profile_registry: Any = None
    deferred_messages_getter: Callable | None = None
    max_deferred_messages_getter: Callable | None = None
    workspace_policy_getter: Callable | None = None
    workspace_policy_setter: Callable | None = None
    sandbox_enabled_getter: Callable | None = None
    sandbox_enabled_setter: Callable | None = None
    sandbox_available_checker: Callable | None = None
    resumer_agent_getter: Callable | None = None
    resumer_agent_setter: Callable | None = None
    display_service: DisplayService | None = None


class _NullProfileResolver:
    def get(self, name: str):
        return None

    @property
    def profiles(self) -> list:
        return []


class AppSystemLayer:
    """Encapsula comandos de sistema e delega display para ``DisplayService``."""

    # Nomes de métodos, não callbacks capturados: a resolução continua dinâmica.
    _EXACT_COMMAND_HANDLERS: ClassVar[dict[str, str]] = {
        CMD_HELP: "_handle_help_command",
        CMD_AGENTS: "_handle_agents_command",
        CMD_CLEAR: "_handle_clear_command",
        CMD_RELOAD: "_handle_reload_command",
        CMD_APPROVE_ALL: "_handle_approve_all_command",
        CMD_APPROVE: "_handle_approve_command",
    }
    _ARGUMENT_COMMAND_HANDLERS: ClassVar[dict[str, str]] = {
        CMD_BUGS: "_handle_bugs_command",
        CMD_STATS: "_handle_stats_command",
        CMD_STOP: "_handle_stop_command",
        CMD_CONNECT: "_handle_connect_command",
        CMD_DISCONNECT: "_handle_disconnect_command",
        CMD_PROMPT: "_handle_prompt_command",
        CMD_RULES: "_handle_rules_command",
        CMD_DEBATE: "_handle_debate_command",
        CMD_WORKFLOW: "_handle_workflow_command",
        CMD_RESET: "_handle_reset_command",
        CMD_POLICY: "_handle_policy_command",
        CMD_SANDBOX: "_handle_sandbox_command",
        CMD_CONTEXT_EDIT: "_handle_context_edit_command",
        CMD_CONTEXT_BRANCH: "_handle_context_branch_command",
        CMD_CONTEXT: "_handle_context_command",
    }
    # Prefixo, tamanho mínimo da entrada, método. /task aceita até /taskfoo;
    # s/ e o/ exigem um alvo, enquanto r/ sozinho já retoma a rotação.
    _PREFIX_COMMAND_HANDLERS: ClassVar[tuple[tuple[str, int, str], ...]] = (
        (CMD_TASK, len(CMD_TASK), "_handle_task_command"),
        (ROUTING_PREFIX_FREEZE, 3, "_handle_freeze_command"),
        (ROUTING_PREFIX_ORCHESTRATOR, 3, "_handle_orchestrator_command"),
        (ROUTING_PREFIX_ROTATION, 2, "_handle_rotation_command"),
    )

    @classmethod
    def from_dependencies(
        cls,
        dependencies: SystemLayerDependencies,
    ) -> "AppSystemLayer":
        """Constrói a camada a partir de um contrato único de dependências."""
        if not isinstance(dependencies, SystemLayerDependencies):
            raise TypeError("dependencies deve ser uma instância de SystemLayerDependencies")
        return cls(**{
            field_name: getattr(dependencies, field_name)
            for field_name in dependencies.__dataclass_fields__
        })

    def __init__(
        self,
        agent_pool: IAgentPool,
        renderer=None,
        profile_resolver=None,
        prompt_builder=None,
        history_getter=None,
        shared_state_getter=None,
        execution_mode_getter=None,
        get_selected_agents=None,
        set_selected_agents=None,
        clear_screen=None,
        input_status_getter=None,
        redisplay_prompt=None,
        output_lock=None,
        prompt_owner_thread_id_getter=None,
        read_user_input=None,
        task_command_handler=None,
        debate_command_handler=None,
        workflow_command_handler=None,
        bugs_command_handler=None,
        stats_command_handler=None,
        session_state_manager=None,
        approval_handler_getter=None,
        context_manager=None,
        profile_registry=None,
        deferred_messages_getter=None,
        max_deferred_messages_getter=None,
        workspace_policy_getter=None,
        workspace_policy_setter=None,
        sandbox_enabled_getter=None,
        sandbox_enabled_setter=None,
        sandbox_available_checker=None,
        resumer_agent_getter=None,
        resumer_agent_setter=None,
        display_service=None,
    ):
        """Inicializa uma instância de AppSystemLayer."""
        if display_service is not None:
            self._display = display_service
        else:
            self._display = DisplayService(
                renderer=renderer,
                input_status_getter=input_status_getter,
                redisplay_prompt=redisplay_prompt,
                output_lock=output_lock,
                prompt_owner_thread_id_getter=prompt_owner_thread_id_getter,
                deferred_messages_getter=deferred_messages_getter,
                max_deferred_messages_getter=max_deferred_messages_getter,
            )

        self.profile_resolver = profile_resolver or _NullProfileResolver()
        self._prompt_builder = prompt_builder
        self._history_getter: Callable[[], Any] = history_getter or (lambda: [])
        self._shared_state_getter = shared_state_getter or (lambda: None)
        self._execution_mode_getter = execution_mode_getter or (lambda: None)
        self.agent_pool = agent_pool
        self.get_selected_agents: Callable[[], Any] = get_selected_agents or (lambda: [])
        self.set_selected_agents = set_selected_agents or (lambda _agents: None)
        self.clear_screen = clear_screen or (lambda: None)
        self.prompt_owner_thread_id_getter = (
            prompt_owner_thread_id_getter or (lambda: None)
        )
        self.read_user_input = read_user_input
        self.task_command_handler = task_command_handler
        self.debate_command_handler = debate_command_handler
        self.workflow_command_handler = workflow_command_handler
        self.bugs_command_handler = bugs_command_handler
        self.stats_command_handler = stats_command_handler
        self.chat_execution_stopper: Callable[[str], Any] | None = None
        self.session_state_manager = session_state_manager
        self.approval_handler_getter = approval_handler_getter or (lambda: None)
        self.context_manager = context_manager
        self.profile_registry = profile_registry
        self._deferred_system_messages: list[tuple[str, str]] = []
        self._deferred_messages_getter = deferred_messages_getter
        self._max_deferred_messages_getter = max_deferred_messages_getter
        self.workspace_policy_getter = workspace_policy_getter
        self.workspace_policy_setter = workspace_policy_setter
        self.sandbox_enabled_getter = sandbox_enabled_getter
        self.sandbox_enabled_setter = sandbox_enabled_setter
        self.sandbox_available_checker = sandbox_available_checker
        self.resumer_agent_getter = resumer_agent_getter
        self.resumer_agent_setter = resumer_agent_setter

    @property
    def _display(self):
        try:
            return self.__display
        except AttributeError:
            raise RuntimeError("DisplayService não inicializado") from None

    @_display.setter
    def _display(self, value):
        self.__display = value

    def _get_renderer(self):
        return self._display._get_renderer()

    def _get_active_agents(self) -> list[str]:
        return self.agent_pool.agents

    def _current_workspace_policy_name(self) -> str:
        """Retorna o preset de policy atual para exibição."""
        if callable(self.workspace_policy_getter):
            try:
                name = str(self.workspace_policy_getter() or "").strip().lower()
            except Exception as exc:
                _logger.debug("workspace_policy_getter falhou: %s", exc)
                name = ""
            if name in {"strict", "developer", "autonomous"}:
                return name
        return "strict"

    def _current_sandbox_enabled(self) -> bool:
        """Retorna o estado atual do sandbox para exibição."""
        if callable(self.sandbox_enabled_getter):
            try:
                return bool(self.sandbox_enabled_getter())
            except Exception as exc:
                _logger.debug("sandbox_enabled_getter falhou: %s", exc)
        return False

    def _sandbox_available(self) -> bool:
        """Retorna se o mecanismo de isolamento passou no self-test."""
        if callable(self.sandbox_available_checker):
            try:
                return bool(self.sandbox_available_checker())
            except Exception as exc:
                _logger.debug("sandbox_available_checker falhou: %s", exc)
        return False

    def _read_command_input(self, prompt: str) -> str | None:
        """Lê input síncrono para comandos interativos do chat."""
        if callable(self.read_user_input):
            return self.read_user_input(prompt, timeout=-1)
        return input(prompt)

    def _prompt_text(self, label: str, default: str | None = None) -> str:
        """Solicita texto com default opcional."""
        suffix = f" [{default}]" if default not in {None, ""} else ""
        value = self._read_command_input(f"{label}{suffix}: ")
        value = (value or "").strip()
        if value:
            return value
        return default or ""

    def _prompt_bool(self, label: str, default: bool = False) -> bool:
        """Solicita um booleano interativamente."""
        default_label = "s" if default else "n"
        while True:
            raw = self._read_command_input(f"{label} [s/n] [{default_label}]: ")
            raw = (raw or "").strip().lower()
            if not raw:
                return default
            if raw in {"s", "sim", "y", "yes"}:
                return True
            if raw in {"n", "nao", "não", "no"}:
                return False
            self._display.show_warning_message("Valor inválido. Use 's' ou 'n'.")

    # ------------------------------------------------------------------
    # Delegados estáticos para compatibilidade com testes (lógica em DisplayService)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_terminal_task_message(message: str) -> bool:
        return DisplayService._is_terminal_task_message(message)

    @staticmethod
    def _extract_task_id(message: str) -> int | None:
        return DisplayService._extract_task_id(message)

    @staticmethod
    def _format_task_summary(task_id: int, message: str, retry_count: int = 0) -> str:
        return DisplayService._format_task_summary(task_id, message, retry_count)

    @staticmethod
    def _compact_deferred(deferred: list) -> list:
        return DisplayService._compact_deferred(deferred)

    @staticmethod
    def _dedup_without_terminal(deferred: list) -> list:
        return DisplayService._dedup_without_terminal(deferred)

    def _build_prompt_preview_message(self, agent: str, is_first_speaker: bool = True) -> str:
        """Monta a saída textual do comando /prompt."""
        history = list(self._history_getter() or [])
        shared_state = self._shared_state_getter()
        prompt_builder = self._prompt_builder
        if prompt_builder is None:
            raise RuntimeError("prompt_builder indisponível")

        profile = self.profile_resolver.get(agent)
        driver = profile.effective_driver() if profile else "cli"
        prompt, metrics = prompt_builder.build(
            agent,
            history,
            is_first_speaker=is_first_speaker,
            debug=True,
            primary=True,
            shared_state=shared_state,
            skip_tool_prompt=True,
            execution_mode=self._execution_mode_getter(),
        )

        mode_label = "primeiro-falante" if is_first_speaker else "follower/reviewer"
        persistent_chars = metrics.get("persistent_chars", 0)
        persistent_notice = (
            f"AVISO: histórico parcialmente sumarizado ({persistent_chars} chars em persistent_context)"
            if persistent_chars else ""
        )
        analysis_lines = [
            f"PROMPT PREVIEW: {agent}",
            f"MODO: {mode_label}",
            f"DRIVER: {driver}",
            "TOOLS NO TEXTO: não",
        ]
        if persistent_notice:
            analysis_lines.append(persistent_notice)
        block_lines = ["ANÁLISE DOS BLOCOS:"]
        for block in prompt.blocks:
            label = f'"{block.title}"' if block.title else f"<{block.name}>"
            block_lines.append(f"- {block.name} {label}: {block.size} chars")
        block_lines += [
            f"- history_messages: {metrics['history_messages']}",
            f"- total_chars: {metrics['total_chars']}",
        ]
        analysis_lines += block_lines + [
            "",
            "PROMPT FINAL:",
            prompt,
        ]
        return "\n".join(analysis_lines)

    def _configure_connection_interactively(self, profile, *, advanced: bool = True):
        """Coleta configuração de conexão de forma interativa no chat.

        Retorna (connection, profile_name | None).
        """
        configurator = ConnectionConfigurator(
            self._prompt_text,
            self._prompt_bool,
            self._display.show_warning_message,
            get_profile=_profiles.get,
        )
        return configurator.configure_with_profile(profile, advanced=advanced)

    def apply_connection_configuration(
        self,
        target: str,
        connection,
        *,
        profile_name: str | None = None,
    ) -> None:
        """Persiste uma conexão configurada e ativa o agente na sessão."""
        profile_registry = self.profile_registry
        if profile_name:
            register_connection_profile(
                target,
                metadata={"profile": profile_name},
                registry=profile_registry,
            )
        set_connection(target, connection, persist=True, registry=profile_registry)
        selected_agents = list(self.get_selected_agents() or [])
        if target not in self.agent_pool:
            self.agent_pool.add(target)
        if target not in selected_agents:
            self.set_selected_agents(selected_agents + [target])
        self.show_system_message(
            f"Conexão ativa para {target}: {format_connection_label(connection)}"
        )

    def _resolve_prompt_target(self, command: str) -> str | None:
        """Resolve o agente alvo para preview de prompt."""
        raw_target = command[len(CMD_PROMPT):].strip()

        # Aceita prefixo 'show ' para robustez e compatibilidade com confusão comum
        if raw_target.lower().startswith("show "):
            raw_target = raw_target[len("show "):].strip()
        elif raw_target.lower() == "show":
            raw_target = ""

        active_agents = self._get_active_agents()

        if not raw_target:
            if not active_agents:
                return None
            if len(active_agents) > 1:
                # Solicita o agente interativamente como solicitado pelo usuário
                choices = ", ".join(active_agents)
                agent_name = self._prompt_text(f"Escolha o agente para o preview ({choices})", active_agents[0])
                if not agent_name:
                    return None
                raw_target = agent_name.strip()
            else:
                if DEFAULT_FIRST_AGENT in active_agents:
                    return DEFAULT_FIRST_AGENT
                return active_agents[0]

        normalized = raw_target.lower()
        if normalized.startswith("/"):
            normalized = normalized[1:]

        for agent_name in active_agents:
            if normalized == agent_name.lower():
                return agent_name
            profile = self.profile_resolver.get(agent_name)
            if profile is None:
                continue
            candidates = {profile.prefix.lower().lstrip("/")}
            candidates.update(alias.lower().lstrip("/") for alias in (getattr(profile, "aliases", None) or []))
            if normalized in candidates:
                return agent_name
        return None

    def _match_known_agent(self, normalized: str) -> str | None:
        """Casa um nome normalizado contra nome, prefixo ou alias de profiles conhecidos."""
        for profile in getattr(self.profile_resolver, "profiles", []):
            if normalized == profile.name.lower():
                return profile.name
            candidates = {profile.prefix.lower().lstrip("/")}
            candidates.update(alias.lower().lstrip("/") for alias in (getattr(profile, "aliases", None) or []))
            if normalized in candidates:
                return profile.name
        return None

    def _resolve_agent_name(self, raw: str) -> str | None:
        """Resolve o nome canônico de um agente a partir de nome, prefixo ou alias."""
        raw_target = raw.strip().lower()
        if not raw_target:
            return None
        normalized = raw_target[1:] if raw_target.startswith("/") else raw_target
        matched = self._match_known_agent(normalized)
        if matched:
            return matched
        return normalized if is_valid_agent_name(normalized) else None

    def _resolve_connect_target(self, command: str) -> str | None:
        """Resolve o agente alvo para configuração de conexão."""
        return self._resolve_agent_name(command[len(CMD_CONNECT):])

    def _handle_context_resumer(self, args: list[str]) -> None:
        """Processa /context resumer [<agente>|clear]: configura o agente resumidor.

        A ausência ou falha do agente configurado é resolvida no momento do
        resumo (ver ``build_chain_summarizer``), que já cai automaticamente
        para outro agente da sessão atual.
        """
        if not args:
            current = self.resumer_agent_getter() if callable(self.resumer_agent_getter) else None
            if current:
                self._display.show_system(f"[resumer] agente configurado: {current}")
            else:
                self._display.show_system(
                    "[resumer] nenhum agente configurado; fallback automático entre os agentes da sessão."
                )
            return

        target = args[0].strip().lower()
        if target in {"clear", "none", "auto"}:
            if not callable(self.resumer_agent_setter):
                self._display.show_warning_message("[resumer] configuração indisponível.")
                return
            self.resumer_agent_setter(None)
            self._display.show_system("[resumer] preferência removida; volta ao fallback automático.")
            return

        resolved = self._resolve_agent_name(target)
        if resolved is None:
            self._display.show_warning_message(f"Agente '{target}' desconhecido.")
            return

        if not callable(self.resumer_agent_setter):
            self._display.show_warning_message("[resumer] configuração indisponível.")
            return
        self.resumer_agent_setter(resolved)
        self._display.show_system(
            f"[resumer] agente configurado: {resolved}. "
            "Se ausente ou falhar, o resumo usa automaticamente outro agente da sessão."
        )

    def list_connected_agents(self) -> list[str]:
        """Retorna nomes dos agentes com conexão persistida."""
        return sorted(get_connections().keys())

    # ------------------------------------------------------------------
    # Delegação para DisplayService
    # ------------------------------------------------------------------

    def show_system_message(self, message: str) -> None:
        self._display.show_system_message(message)

    def show_muted_message(self, message: str) -> None:
        self._display.show_muted_message(message)

    def show_warning_message(self, message: str) -> None:
        self._display.show_warning_message(message)

    def show_error_message(self, message: str) -> None:
        self._display.show_error_message(message)

    def notify_agent_retry(
        self,
        agent: str,
        reason: str,
        attempt: int,
        limit: int,
        detail: str = "",
    ) -> None:
        """Encaminha nova tentativa estruturada de agente para o display."""
        self._display.notify_agent_retry(agent, reason, attempt, limit, detail)

    def notify_agent_failover(
        self, agent: str, target: str, *, failure_reason: str | None = None
    ) -> None:
        """Encaminha failover estruturado entre agentes para o display."""
        self._display.notify_agent_failover(
            agent, target, failure_reason=failure_reason
        )

    def show_task_response(self, task_id: int, agent: str, response: str) -> None:
        """Exibe task response."""
        text = response.strip()
        if text:
            self._display.show_muted_message(f"[task {task_id}] {agent}:\n{text}")

    def flush_deferred_messages(self) -> None:
        self._display.flush_deferred_messages()

    def _enqueue_deferred_message(self, message: str, level: str = "system") -> bool:
        return self._display._enqueue_deferred_message(message, level=level)

    def handle_command(self, user_input: str) -> bool | str:
        """Despacha comandos; s/ e o/ podem devolver a mensagem após o alvo."""
        command = user_input.strip()
        command = CMD_ALIASES.get(command, command)

        # CMD_CONFIG é tratado antes do guard de renderer para garantir que
        # nunca seja repassado como mensagem ao agente (o renderer pode ser None
        # momentaneamente durante a inicialização do Textual).
        if command == CMD_CONFIG:
            renderer = self._display._get_renderer()
            if renderer is not None and hasattr(renderer, "open_config"):
                renderer.open_config()
            return True

        renderer = self._display._get_renderer()
        if renderer is None:
            return False

        handler_name = self._EXACT_COMMAND_HANDLERS.get(command)
        if handler_name is None:
            # Só espaço literal separava os argumentos; split() aceitaria tabs
            # e quebras de linha que antes não eram comandos de sistema.
            command_name = command.partition(" ")[0]
            handler_name = self._ARGUMENT_COMMAND_HANDLERS.get(command_name)
        if handler_name is not None:
            return getattr(self, handler_name)(command, renderer)

        for prefix, min_length, prefix_handler in self._PREFIX_COMMAND_HANDLERS:
            if len(command) >= min_length and command.startswith(prefix):
                return getattr(self, prefix_handler)(command, renderer)

        return False

    def _handle_help_command(self, command: str, renderer: Any) -> bool:
        renderer.show_system(build_help(self._get_active_agents()))
        return True

    def _handle_agents_command(self, command: str, renderer: Any) -> bool:
        unavailable = {
            suspended.name: f"{suspended.reason}, volta em {format_cooldown(suspended.remaining_seconds)}"
            for suspended in self.agent_pool.suspensions()
        }
        renderer.show_system(build_agents_help(self._get_active_agents(), unavailable))
        return True

    def _handle_bugs_command(self, command: str, renderer: Any) -> bool:
        if callable(self.bugs_command_handler):
            return bool(self.bugs_command_handler(command))
        self._display.show_warning_message("Comando /bugs indisponível nesta sessão.")
        return True

    def _handle_stats_command(self, command: str, renderer: Any) -> bool:
        if callable(self.stats_command_handler):
            return bool(self.stats_command_handler(command))
        self._display.show_warning_message("Comando /stats indisponível nesta sessão.")
        return True

    def bind_chat_execution_stopper(self, stopper: Callable[[str], Any]) -> None:
        """Liga ``/stop`` ao lifecycle depois que o chat termina de ser composto."""
        self.chat_execution_stopper = stopper

    def _handle_stop_command(self, command: str, renderer: Any) -> bool:
        del renderer
        stopper = self.chat_execution_stopper
        if not callable(stopper):
            self._display.show_warning_message("Comando /stop indisponível nesta sessão.")
            return True
        selector = command[len(CMD_STOP):].strip()
        result = stopper(selector)
        message = str(getattr(result, "message", result) or "").strip()
        if message:
            self._display.show_system(message)
        return True

    def _handle_connect_command(self, command: str, renderer: Any) -> bool:
        advanced = " --advanced" in f" {command}" or " --full" in f" {command}"
        command_for_target = command.replace(" --advanced", "").replace(" --full", "")
        target = self._resolve_connect_target(command_for_target)
        if target is None:
            self._display.show_warning_message("Uso: /connect <agente> [--advanced]")
            return True
        profile_registry = self.profile_registry
        profile = self.profile_resolver.get(target)
        if profile is None:
            profile = register_connection_profile(target, registry=profile_registry)
            self.show_system_message(f"Conexão registrada: {target}")
        open_connection_config = getattr(renderer, "open_connection_config", None)
        if callable(open_connection_config) and open_connection_config(
            target,
            advanced=advanced,
        ):
            return True
        self.show_system_message(f"Configurando conexão para {target}")
        self.show_system_message(f"Atual: {format_connection_label(profile.effective_connection())}")
        try:
            connection, profile_name = self._configure_connection_interactively(profile, advanced=advanced)
        except ValueError as exc:
            self._display.show_warning_message(str(exc))
            return True
        self.apply_connection_configuration(
            target,
            connection,
            profile_name=profile_name,
        )
        return True

    def _handle_disconnect_command(self, command: str, renderer: Any) -> bool:
        target = command[len(CMD_DISCONNECT):].strip().lower()
        if not target:
            self._display.show_warning_message("Uso: /disconnect <agente>")
            return True
        profile_registry = self.profile_registry
        if remove_connection(target, registry=profile_registry):
            self._display.show_system(f"Conexão removida para {target}.")
        else:
            self._display.show_warning_message(f"Nenhuma conexão persistida encontrada para {target}.")
        return True

    def _handle_clear_command(self, command: str, renderer: Any) -> bool:
        self.clear_screen()
        return True

    def _handle_reload_command(self, command: str, renderer: Any) -> bool:
        current_agents = list(self.agent_pool.agents)
        current_selected_agents = list(self.get_selected_agents() or [])
        all_names = reload_profiles(registry=self.profile_registry)
        surviving = [a for a in current_agents if a in all_names]
        surviving_selected = [a for a in current_selected_agents if a in surviving]
        self.agent_pool.set(surviving)
        self.set_selected_agents(surviving_selected)
        self._display.show_system(f"Profiles recarregados: {len(all_names)} profile(s)")
        return True

    def _handle_prompt_command(self, command: str, renderer: Any) -> bool:
        raw_args = command[len(CMD_PROMPT):].strip()
        is_follower = raw_args.endswith(" follower") or raw_args == "follower"
        if is_follower:
            raw_args = raw_args[: -len("follower")].rstrip()
        lookup_cmd = f"{CMD_PROMPT} {raw_args}".rstrip() if raw_args else CMD_PROMPT
        target = self._resolve_prompt_target(lookup_cmd)
        if target is None:
            self._display.show_warning_message("Uso: /prompt [agente] [follower]")
            return True
        preview = self._build_prompt_preview_message(target, is_first_speaker=not is_follower)
        self._display.show_prompt_preview(target, preview)
        return True

    def _handle_rules_command(self, command: str, renderer: Any) -> bool:
        parts = command[len(CMD_RULES):].strip().split()
        sub = parts[0].lower() if parts else "show"
        workspace = getattr(self.context_manager, "workspace", None)
        if workspace is None:
            workspace = getattr(self._prompt_builder, "workspace", None)
        if workspace is None:
            self._display.show_warning_message("Comando /rules indisponível nesta sessão.")
            return True
        if sub not in {"show", "edit"}:
            self._display.show_warning_message("Uso: /rules [show|edit]")
            return True
        from ..rules import RulesManager
        manager = RulesManager(workspace, renderer)
        if sub == "edit":
            manager.edit()
        else:
            manager.show()
        return True

    def _handle_task_command(self, command: str, renderer: Any) -> bool:
        if callable(self.task_command_handler):
            self.task_command_handler(command)
        return True

    def _handle_debate_command(self, command: str, renderer: Any) -> bool:
        if callable(self.debate_command_handler):
            self.debate_command_handler(command)
        else:
            self._display.show_warning_message("Comando /debate indisponivel nesta sessao.")
        return True

    def _handle_workflow_command(self, command: str, renderer: Any) -> bool:
        if callable(self.workflow_command_handler):
            self.workflow_command_handler(command)
        else:
            self._display.show_warning_message("Comando /workflow indisponivel nesta sessao.")
        return True

    def _handle_reset_command(self, command: str, renderer: Any) -> bool:
        target = command[len(CMD_RESET):].strip() or "state"
        session_state_manager = self.session_state_manager
        if session_state_manager is not None and hasattr(session_state_manager, "reset"):
            msg = session_state_manager.reset(target)
        else:
            msg = "reset não disponível."
        self._display.show_system(msg)
        return True

    def _handle_approve_all_command(self, command: str, renderer: Any) -> bool:
        approval_handler = self.approval_handler_getter()
        if approval_handler is not None and hasattr(approval_handler, "set_approve_all"):
            approval_handler.set_approve_all(True)
            self._display.show_system("[aprovação] modo approve-all ativado — todas as ferramentas serão aprovadas automaticamente.")
        else:
            self._display.show_warning_message("[aprovação] mecanismo de aprovação não disponível.")
        return True

    def _handle_approve_command(self, command: str, renderer: Any) -> bool:
        approval_handler = self.approval_handler_getter()
        if approval_handler is not None and hasattr(approval_handler, "pre_approve"):
            approval_handler.pre_approve()
            self._display.show_system("[aprovação] próxima ferramenta será pré-aprovada.")
        else:
            self._display.show_warning_message("[aprovação] mecanismo de aprovação não disponível.")
        return True

    def _handle_policy_command(self, command: str, renderer: Any) -> bool:
        raw_target = command[len(CMD_POLICY):].strip().lower()
        if raw_target in {"", "status", "show"}:
            current = self._current_workspace_policy_name()
            self._display.show_system(
                f"[policy] atual: {current}. Opções: strict, developer, autonomous."
            )
            return True
        if raw_target not in {"strict", "developer", "autonomous"}:
            self._display.show_warning_message(
                "Uso: /policy [status|strict|developer|autonomous]"
            )
            return True
        if callable(self.workspace_policy_setter):
            self.workspace_policy_setter(raw_target)
            self._display.show_system(f"[policy] workspace_policy={raw_target}")
        else:
            self._display.show_warning_message("[policy] configuração indisponível.")
        return True

    def _handle_sandbox_command(self, command: str, renderer: Any) -> bool:
        raw_target = command[len(CMD_SANDBOX):].strip().lower()
        if raw_target in {"", "status", "show"}:
            current = "on" if self._current_sandbox_enabled() else "off"
            available = "disponível" if self._sandbox_available() else "indisponível"
            self._display.show_system(
                f"[sandbox] atual: {current}; bubblewrap: {available}. "
                "Escrita permitida no workspace, /tmp e runtimes configurados dos agentes."
            )
            return True
        if raw_target not in {"on", "off"}:
            self._display.show_warning_message("Uso: /sandbox [status|on|off]")
            return True
        if not callable(self.sandbox_enabled_setter):
            self._display.show_warning_message("[sandbox] configuração indisponível.")
            return True
        try:
            enabled = raw_target == "on"
            self.sandbox_enabled_setter(enabled)
        except Exception as exc:
            self._display.show_warning_message(
                f"[sandbox] não foi possível ativar: {exc}"
                if raw_target == "on"
                else f"[sandbox] não foi possível desativar: {exc}"
            )
            return True
        self._display.show_system(f"[sandbox] workspace_sandbox={raw_target}")
        return True

    def _handle_context_edit_command(self, command: str, renderer: Any) -> bool:
        if self.context_manager is not None:
            self.context_manager.edit()
        return True

    def _handle_context_branch_command(self, command: str, renderer: Any) -> bool:
        if self.context_manager is not None:
            self.context_manager.handle_context_branch(command)
        return True

    def _handle_context_command(self, command: str, renderer: Any) -> bool:
        parts = command[len(CMD_CONTEXT):].strip().split()
        sub = parts[0] if parts else None
        if sub == "resumer":
            self._handle_context_resumer(parts[1:])
        elif self.context_manager is None:
            return True
        elif sub is None or sub == "show":
            self.context_manager.show()
        elif sub == "edit":
            self.context_manager.edit()
        elif sub == "branch":
            self.context_manager.handle_context_branch(command)
        else:
            self._display.show_warning_message(
                "Uso: /context [show|edit|branch [nome]|resumer [<agente>|clear]]"
            )
        return True

    def _handle_freeze_command(self, command: str, renderer: Any) -> bool | str:
        routing = parse_routing_command(command)
        if routing is None:
            return False
        agent, trailing = routing.agent, routing.message
        try:
            self.agent_pool.freeze(agent)
        except ValueError:
            self._display.show_warning_message(
                f"Agente '{agent}' não está no pool ativo."
            )
            return True
        self._display.show_system(
            f"[rotação] congelada para {agent} — "
            "todo input não-prefixado irá para este agente."
        )
        if trailing:
            return trailing
        return True

    def _handle_orchestrator_command(self, command: str, renderer: Any) -> bool | str:
        routing = parse_routing_command(command)
        if routing is None:
            return False
        agent, trailing = routing.agent, routing.message
        others = [a for a in self.agent_pool.agents if a != agent]
        if not others:
            self._display.show_warning_message(
                f"Modo orquestrador requer pelo menos um outro agente ativo além de '{agent}'."
            )
            return True
        try:
            self.agent_pool.set_orchestrator(agent)
        except ValueError:
            self._display.show_warning_message(
                f"Agente '{agent}' não está no pool ativo."
            )
            return True
        available_count = len(others)
        available_label = (
            "agente disponível" if available_count == 1 else "agentes disponíveis"
        )
        self._display.show_system(
            f"[orquestrador] {agent} ativado — todo input passa por ele antes de delegar."
            f" {available_count} {available_label} para delegação."
        )
        if trailing:
            return trailing
        return True

    def _handle_rotation_command(self, command: str, renderer: Any) -> bool:
        was_orchestrator = getattr(self.agent_pool, "orchestrator_agent", None)
        self.agent_pool.unfreeze()
        if was_orchestrator:
            self._display.show_system(
                f"[orquestrador] {was_orchestrator} desativado — agentes voltam a rotacionar."
            )
        else:
            self._display.show_system(
                "[rotação] descongelada — agentes voltam a rotacionar."
            )
        return True
