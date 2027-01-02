"""Componentes de `quimera.modes`."""

from __future__ import annotations

from dataclasses import dataclass, field

from .runtime.tool_metadata import mutating_tool_names

_INTERACTIVE_SHELL_TOOLS = frozenset({
    "run_shell",
    "exec_command",
    "write_stdin",
    "poll_command_session",
    "close_command_session",
})
_READ_ONLY_BLOCKED_TOOLS = sorted(
    mutating_tool_names() - _INTERACTIVE_SHELL_TOOLS
)
_NO_EXECUTION_BLOCKED_TOOLS = sorted(mutating_tool_names())


@dataclass
class ExecutionMode:
    """Define restrições de execução ativas durante uma rodada."""

    name: str
    read_only_fs: bool = False
    allow_network: bool = True
    blocked_tools: list[str] = field(default_factory=list)
    allowed_tools: list[str] | None = None
    prompt_addon: str = ""


MODES: dict[str, ExecutionMode] = {
    "/planning": ExecutionMode(
        name="planning",
        read_only_fs=True,
        allow_network=True,
        blocked_tools=list(_READ_ONLY_BLOCKED_TOOLS),
        prompt_addon=(
            "[MODO: PLANEJAMENTO] Planejamento com workspace somente leitura. "
            "Não edite arquivos."
        ),
    ),
    "/analysis": ExecutionMode(
        name="analysis",
        read_only_fs=True,
        allow_network=True,
        blocked_tools=list(_READ_ONLY_BLOCKED_TOOLS),
        prompt_addon=("[MODO: ANÁLISE] Apenas leitura e análise. Não edite arquivos."),
    ),
    "/design": ExecutionMode(
        name="design",
        read_only_fs=True,
        allow_network=True,
        blocked_tools=list(_NO_EXECUTION_BLOCKED_TOOLS),
        prompt_addon=(
            "[MODO: DESIGN] Apenas design e arquitetura. Não execute código."
        ),
    ),
    "/review": ExecutionMode(
        name="review",
        read_only_fs=True,
        allow_network=True,
        blocked_tools=list(_NO_EXECUTION_BLOCKED_TOOLS),
        prompt_addon=("[MODO: REVISÃO] Apenas revisão de código. Não edite arquivos."),
    ),
    "/execute": ExecutionMode(
        name="execute",
        read_only_fs=False,
        allow_network=True,
        blocked_tools=[],
        prompt_addon=(
            "[MODO: EXECUÇÃO] Ferramentas de escrita e execução estão liberadas. "
            "Isso amplia permissões, mas não muda a intenção do pedido do humano. "
            "Se o humano pedir análise, analise; só implemente ou execute mudanças "
            "quando isso for solicitado explicitamente."
        ),
    ),
}


def read_only_mode(mode: ExecutionMode | None) -> ExecutionMode:
    """Restringe ``mode`` a workspace somente leitura, sem afrouxar nenhuma restrição dele."""
    if mode is not None and mode.read_only_fs:
        return mode
    blocked = set(_READ_ONLY_BLOCKED_TOOLS) | set(mode.blocked_tools if mode else ())
    return ExecutionMode(
        name="read_only_task",
        read_only_fs=True,
        allow_network=mode.allow_network if mode else True,
        blocked_tools=sorted(blocked),
        allowed_tools=None if mode is None or mode.allowed_tools is None else list(mode.allowed_tools),
        prompt_addon="[MODO: LEITURA] Tarefa de leitura/investigação: não edite arquivos.",
    )


DEBATE_MODE = ExecutionMode(
    name="debate",
    read_only_fs=True,
    allow_network=True,
    blocked_tools=[
        "write_file",
        "replace_text",
        "apply_patch",
        "remove_file",
        "run_shell",
        "exec_command",
        "poll_command_session",
        "write_stdin",
        "close_command_session",
        "create_task",
        "delegate_task",
        "rate_delegation",
        "cancel_task",
        "create_workflow",
        "start_workflow",
        "control_workflow",
        "replan_workflow",
        "cancel_workflow",
        "finish_workflow",
        "ask_user",
        "update_shared_state",
        "write_todos",
        "save_memory",
        "fetch_git_remote",
        "stage_git_files",
        "create_git_commit",
        "checkout_git_branch",
        "push_git_commits",
        "start_browser",
        "close_browser",
        "navigate_browser",
        "click_element",
        "type_text",
        "press_key",
        "control_mouse",
        "wait_for_condition",
        "evaluate_javascript",
        "capture_page_screenshot",
    ],
    allowed_tools=[
        "list_files",
        "read_file",
        "grep_search",
        "get_git_status",
        "get_git_diff",
        "get_git_log",
        "search_web",
        "fetch_webpage",
    ],
    prompt_addon=(
        "[MODO: DEBATE] Investigue antes de opinar e fundamente afirmacoes com "
        "evidencias verificaveis: arquivos reais do workspace ou paginas web "
        "que voce mesmo buscou. Nunca aceite a afirmacao de outro participante "
        "sem verificar por conta propria. Use somente ferramentas de leitura "
        "autorizadas. Nao edite arquivos, nao crie tasks, nao delegue e nao "
        "solicite entrada humana."
    ),
)


def get_mode(command: str | None) -> ExecutionMode | None:
    """Retorna o ExecutionMode para o comando /modo, ou None se não reconhecido."""
    if not isinstance(command, str) or not command.strip():
        return None
    return MODES.get(command.lower())
