"""Metadados canônicos das tools nativas do runtime.

Este módulo concentra decisões operacionais que antes ficavam duplicadas entre
policy, approval broker e perfis MCP. O schema público continua em
``drivers/tool_catalog.py``; aqui ficam risco, mutação, paths, serialização,
capabilities e perfis de exposição.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ToolRisk(str, Enum):
    """Classificação de risco usada pela governança de tools."""

    READ = "read"
    NETWORK = "network"
    DELEGATION = "delegation"
    WRITE = "write"
    SHELL = "shell"
    DESTRUCTIVE = "destructive"


class ApprovalMode(str, Enum):
    """Regra de approval aplicada pela policy à tool."""

    NONE = "none"
    MUTATION = "mutation"
    TASK_CREATION = "task_creation"
    HTTP_METHOD = "http_method"


@dataclass(frozen=True, slots=True)
class ToolMetadata:
    """Metadados operacionais de uma tool nativa."""

    risk: ToolRisk
    mutates: bool = False
    approval: ApprovalMode = ApprovalMode.NONE
    path_args: tuple[str, ...] = ()
    requires_path_permission: bool = False
    serialization: str | None = None
    parallel_safe: bool = False
    capabilities: tuple[str, ...] = ()
    http_profiles: frozenset[str] = frozenset()


_READ_LOCAL = frozenset({"read-local", "read", "agent"})
_READ_NETWORK = frozenset({"read", "agent"})
_AGENT = frozenset({"agent"})


def _meta(
    risk: ToolRisk,
    *,
    mutates: bool = False,
    approval: ApprovalMode = ApprovalMode.NONE,
    path_args: tuple[str, ...] = (),
    requires_path_permission: bool = False,
    serialization: str | None = None,
    parallel_safe: bool = False,
    capabilities: tuple[str, ...] = (),
    http_profiles: frozenset[str] = frozenset(),
) -> ToolMetadata:
    return ToolMetadata(
        risk=risk,
        mutates=mutates,
        approval=approval,
        path_args=path_args,
        requires_path_permission=requires_path_permission,
        serialization=serialization,
        parallel_safe=parallel_safe,
        capabilities=capabilities,
        http_profiles=http_profiles,
    )


TOOL_METADATA: dict[str, ToolMetadata] = {
    # Host diagnostics.
    "list_host_processes": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),
    "inspect_host_process": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),
    "sample_host_process": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),
    "get_host_memory": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),

    # Diagnóstico da TUI (só com --debug e interface Textual ativa). O SVG vai
    # para os logs da sessão, nunca para o workspace: não é mutação.
    "capture_tui_screenshot": _meta(
        ToolRisk.READ,
        parallel_safe=True,
        capabilities=("capture_tui_screenshot",),
        http_profiles=_READ_LOCAL,
    ),

    # Descoberta de tools diferidas.
    "search_tools": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),

    # Files/workspace.
    "list_files": _meta(
        ToolRisk.READ,
        path_args=("path",),
        requires_path_permission=True,
        parallel_safe=True,
        http_profiles=_READ_LOCAL,
    ),
    "read_file": _meta(
        ToolRisk.READ,
        path_args=("path",),
        requires_path_permission=True,
        parallel_safe=True,
        http_profiles=_READ_LOCAL,
    ),
    "write_file": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        path_args=("path",),
        serialization="path",
    ),
    "replace_text": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        path_args=("path",),
        serialization="path",
        http_profiles=_AGENT,
    ),
    "apply_patch": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        serialization="patch_paths",
    ),
    "grep_search": _meta(
        ToolRisk.READ,
        path_args=("path",),
        requires_path_permission=True,
        parallel_safe=True,
        http_profiles=_READ_LOCAL,
    ),
    "inspect_symbols": _meta(
        ToolRisk.READ,
        path_args=("path",),
        parallel_safe=True,
        http_profiles=_READ_LOCAL,
    ),
    "remove_file": _meta(
        ToolRisk.DESTRUCTIVE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        path_args=("path",),
        requires_path_permission=True,
        serialization="path",
    ),

    # Shell/process sessions.
    "run_shell": _meta(
        ToolRisk.SHELL,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        serialization="workspace",
    ),
    "exec_command": _meta(
        ToolRisk.SHELL,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        serialization="workspace",
    ),
    "close_command_session": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        serialization="command_session",
    ),
    "write_stdin": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        serialization="command_session",
    ),
    "poll_command_session": _meta(
        ToolRisk.SHELL,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        serialization="command_session",
    ),

    # Tasks/todo.
    "create_task": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.TASK_CREATION,
        capabilities=("task_db", "tasks"),
        http_profiles=_AGENT,
    ),
    "delegate_task": _meta(
        ToolRisk.DELEGATION,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        capabilities=("delegate",),
        http_profiles=_AGENT,
    ),
    "list_tasks": _meta(
        ToolRisk.READ,
        parallel_safe=True,
        capabilities=("task_db",),
        http_profiles=_READ_LOCAL,
    ),
    # Cancelamento não passa por approval: a gate real é a checagem de dono
    # (só quem delegou, ou o humano) feita pela própria tool.
    "cancel_task": _meta(
        ToolRisk.WRITE,
        mutates=True,
        capabilities=("task_db", "delegate"),
        http_profiles=_AGENT,
    ),
    # Workflows: publicar/consultar/pausar/cancelar/concluir não colocam trabalho novo
    # em movimento (a gate é a checagem de dono feita pela própria tool). Iniciar e
    # replanejar disparam execução com auto-aprovação de tasks, então exigem a mesma
    # aprovação de create_task: delegar não amplia permissões.
    "create_workflow": _meta(
        ToolRisk.WRITE,
        mutates=True,
        capabilities=("task_db", "workflows"),
        http_profiles=_AGENT,
    ),
    "start_workflow": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.TASK_CREATION,
        capabilities=("task_db", "workflows"),
        http_profiles=_AGENT,
    ),
    "get_workflow_status": _meta(
        ToolRisk.READ,
        parallel_safe=True,
        capabilities=("task_db", "workflows"),
        http_profiles=_READ_LOCAL,
    ),
    "control_workflow": _meta(
        ToolRisk.WRITE,
        mutates=True,
        capabilities=("task_db", "workflows"),
        http_profiles=_AGENT,
    ),
    "replan_workflow": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.TASK_CREATION,
        capabilities=("task_db", "workflows"),
        http_profiles=_AGENT,
    ),
    "cancel_workflow": _meta(
        ToolRisk.WRITE,
        mutates=True,
        capabilities=("task_db", "workflows"),
        http_profiles=_AGENT,
    ),
    "finish_workflow": _meta(
        ToolRisk.WRITE,
        mutates=True,
        capabilities=("task_db", "workflows"),
        http_profiles=_AGENT,
    ),
    "list_jobs": _meta(
        ToolRisk.READ,
        parallel_safe=True,
        capabilities=("task_db",),
        http_profiles=_READ_LOCAL,
    ),
    "get_job": _meta(
        ToolRisk.READ,
        parallel_safe=True,
        capabilities=("task_db",),
        http_profiles=_READ_LOCAL,
    ),
    "write_todos": _meta(ToolRisk.WRITE, mutates=True),
    "list_todos": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),

    # Network/web.
    "search_web": _meta(
        ToolRisk.NETWORK, parallel_safe=True, http_profiles=_READ_NETWORK,
    ),
    "fetch_webpage": _meta(
        ToolRisk.NETWORK, parallel_safe=True, http_profiles=_READ_NETWORK,
    ),
    # HTTP risk/mutation are method-dependent; NETWORK is the safe GET baseline.
    "send_http_request": _meta(
        ToolRisk.NETWORK,
        mutates=True,
        approval=ApprovalMode.HTTP_METHOD,
        http_profiles=_AGENT,
    ),

    # Memory. save_memory intentionally preserves the current auto-approved
    # workspace-memory behavior; deletion remains destructive.
    "save_memory": _meta(ToolRisk.READ, mutates=True, http_profiles=_AGENT),
    # retrieve poda TTLs expirados e pode reescrever memory.json; portanto é
    # leitura na API, mas não uma operação sem mutação para o scheduler.
    "retrieve_memory": _meta(ToolRisk.READ, http_profiles=_READ_LOCAL),
    "delete_memory": _meta(
        ToolRisk.DESTRUCTIVE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        http_profiles=_AGENT,
    ),
    "list_memory_namespaces": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),

    # Agents/interactions/state.
    "rate_delegation": _meta(
        ToolRisk.WRITE,
        mutates=True,
        capabilities=("delegate", "task_db"),
        http_profiles=_AGENT,
    ),
    "list_agents": _meta(
        ToolRisk.READ,
        parallel_safe=True,
        capabilities=("delegate",),
        http_profiles=_AGENT,
    ),
    "ask_user": _meta(ToolRisk.READ, capabilities=("ask_user",)),
    "update_shared_state": _meta(
        ToolRisk.READ,
        mutates=True,
        capabilities=("update_shared_state",),
    ),

    # Git.
    "get_git_status": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),
    "get_git_log": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),
    "get_git_diff": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),
    "list_git_branches": _meta(
        ToolRisk.READ, parallel_safe=True, http_profiles=_READ_LOCAL,
    ),
    "fetch_git_remote": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        http_profiles=_AGENT,
    ),
    "stage_git_files": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        http_profiles=_AGENT,
    ),
    "create_git_commit": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        http_profiles=_AGENT,
    ),
    "checkout_git_branch": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        http_profiles=_AGENT,
    ),
    "push_git_commits": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
        http_profiles=_AGENT,
    ),

    # Browser. Observational operations are NETWORK; operations that change
    # browser/page/session state are WRITE.
    "start_browser": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
    ),
    "get_browser_status": _meta(ToolRisk.NETWORK),
    "close_browser": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
    ),
    "navigate_browser": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
    ),
    "get_page_snapshot": _meta(ToolRisk.NETWORK),
    "click_element": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
    ),
    "type_text": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
    ),
    "press_key": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
    ),
    "control_mouse": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
    ),
    "wait_for_condition": _meta(ToolRisk.NETWORK),
    "evaluate_javascript": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
    ),
    "capture_page_screenshot": _meta(
        ToolRisk.WRITE,
        mutates=True,
        approval=ApprovalMode.MUTATION,
    ),
    "read_console_logs": _meta(ToolRisk.NETWORK),
    "read_network_requests": _meta(ToolRisk.NETWORK),
}


ORCHESTRATOR_READ_ONLY_TOOLS = frozenset(
    name for name, metadata in TOOL_METADATA.items() if not metadata.mutates
) - frozenset({"retrieve_memory"}) | frozenset(
    {"delegate_task", "list_agents", "rate_delegation"}
)

def get_tool_metadata(tool_name: str) -> ToolMetadata | None:
    """Retorna metadados nativos, ou ``None`` para tool externa/desconhecida."""
    return TOOL_METADATA.get(tool_name)


def tools_for_http_profile(profile: str) -> frozenset[str]:
    """Deriva a allowlist HTTP diretamente dos metadados canônicos."""
    return frozenset(
        name
        for name, metadata in TOOL_METADATA.items()
        if profile in metadata.http_profiles
    )


def mutating_tool_names() -> frozenset[str]:
    """Retorna todas as tools nativas que podem alterar estado observável."""
    return frozenset(
        name for name, metadata in TOOL_METADATA.items() if metadata.mutates
    )
