"""Componentes de `quimera.runtime.config`."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from quimera.session_paths import SessionPaths
    from quimera.workspace import Workspace
    from .workspace_policy import WorkspacePolicy


DEFAULT_MCP_TOOL_TIMEOUT_SECONDS = 600
# Workers do pool de tools do servidor MCP, compartilhado por todos os agentes
# conectados à sessão.
DEFAULT_MCP_TOOL_POOL_WORKERS = 4
# Tool calls do mesmo turno que o harness nativo de um agente executa juntas.
DEFAULT_MAX_PARALLEL_TOOL_CALLS = 4
DEFAULT_DELEGATE_MAX_REQUEST_CHARS = 16_000
DEFAULT_DELEGATE_MAX_CONTEXT_CHARS = 32_000
# Delegações rodam trabalho longo (revisões, análises) e têm orçamento próprio,
# muito acima do teto das tools comuns.
DEFAULT_DELEGATE_TIMEOUT_SECONDS = 3600
# O cliente MCP (ex.: Codex) deve expirar sempre DEPOIS do servidor, para que
# o erro estruturado venha do servidor e nunca do cliente abandonando a chamada.
DEFAULT_MCP_CLIENT_TOOL_TIMEOUT_SECONDS = 2 * DEFAULT_DELEGATE_TIMEOUT_SECONDS
# Ambiente que o proxy MCP (``_proxy_stdio_to_socket``) lê para montar o
# prelude autenticado: identidade da execução, escopo de aprovação e tools
# desligadas. CLIs que filtram o ambiente dos servidores MCP (Codex) precisam
# da lista explícita, ou duas execuções do mesmo agente ficam indistinguíveis.
MCP_PROXY_ENV_VARS = (
    "QUIMERA_MCP_RUN_ID",
    "QUIMERA_MCP_AGENT_NAME",
    "QUIMERA_MCP_PARENT_AGENT",
    "QUIMERA_MCP_CLIENT_ID",
    "QUIMERA_MCP_APPROVAL_SCOPE",
    "QUIMERA_MCP_DISABLED_TOOLS",
    "QUIMERA_MCP_TOOL_DEFERRAL",
)
READ_BEFORE_EDIT_MODES = frozenset({"enforce", "warn", "off"})
# Deferral de schemas de tools: "api" ativa nos drivers que montam a própria
# requisição (openai-compat e cloud); "all" estende às conexões MCP, cujos
# clientes precisam honrar notifications/tools/list_changed.
TOOL_DEFERRAL_MODES = frozenset({"off", "api", "all"})


@dataclass(slots=True)
class ToolRuntimeConfig:
    """Configuração do runtime associada ao único ``Workspace`` da aplicação."""
    workspace: Workspace
    session_paths: SessionPaths | None = None
    command_timeout_seconds: int = 20
    command_max_timeout_seconds: int = 300
    mcp_tool_timeout_seconds: int = DEFAULT_MCP_TOOL_TIMEOUT_SECONDS
    mcp_tool_pool_workers: int = DEFAULT_MCP_TOOL_POOL_WORKERS
    max_parallel_tool_calls: int = DEFAULT_MAX_PARALLEL_TOOL_CALLS
    delegate_parallel_timeout_seconds: int = DEFAULT_DELEGATE_TIMEOUT_SECONDS
    interactive_command_default_yield_ms: int = 1000
    max_output_chars: int = 1_000_000
    max_file_read_chars: int = 20_000
    max_search_results: int = 100
    max_list_results: int = 100  # teto de itens por página em list_tasks/list_jobs
    require_approval_for_mutations: bool = True
    require_approval_for_task_creation: bool = True
    allow_ask_user: bool = True
    read_before_edit: str = "enforce"
    tool_deferral: str = "api"
    delegation_budget_per_run: int = 8
    workspace_policy: WorkspacePolicy | None = None
    allowed_read_roots: list[Path] = field(default_factory=list)
    shell_allowlist: set[str] = field(
        default_factory=lambda: {
            "awk",
            "cargo",
            "cat",
            "cmake",
            "cmp",
            "composer",
            "cp",
            "cut",
            "diff",
            "docker",
            "docker-compose",
            "dotnet",
            "echo",
            "file",
            "find",
            "go",
            "gradle",
            "gradlew",
            "git",
            "grep",
            "head",
            "java",
            "javac",
            "jq",
            "ls",
            "make",
            "mkdir",
            "mvn",
            "mvnw",
            "node",
            "npm",
            "npx",
            "pnpm",
            "poetry",
            "pip",
            "pip3",
            "pwd",
            "pytest",
            "python",
            "python3",
            "rg",
            "ruff",
            "sed",
            "sort",
            "stat",
            "tail",
            "tee",
            "tree",
            "tsc",
            "uv",
            "wc",
            "xargs",
            "yarn",
        }
    )
    shell_denylist_patterns: tuple[str, ...] = (
        "rm -rf",
        "rm -r /",
        "rm -rf /",
        "sudo ",
        "systemctl ",
        "shutdown",
        "reboot",
        "poweroff",
        "mkfs",
        " dd ",
        ":(){",
        ":()",
        "chmod -R 777",
        "chown -R",
        "chattr",
        "dd if=",
        "wget ",
        "curl -o",
        "curl --output",
    )

    def __post_init__(self) -> None:
        """Executa post init."""
        if self.workspace is None:
            raise TypeError("ToolRuntimeConfig exige Workspace")
        for name in ("max_parallel_tool_calls", "mcp_tool_pool_workers"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} deve ser um inteiro positivo")
        if self.read_before_edit not in READ_BEFORE_EDIT_MODES:
            allowed = ", ".join(sorted(READ_BEFORE_EDIT_MODES))
            raise ValueError(f"read_before_edit deve ser um de: {allowed}")
        if self.tool_deferral not in TOOL_DEFERRAL_MODES:
            allowed = ", ".join(sorted(TOOL_DEFERRAL_MODES))
            raise ValueError(f"tool_deferral deve ser um de: {allowed}")
        self.allowed_read_roots = [Path(path).resolve() for path in self.allowed_read_roots]

    def read_roots(self) -> tuple[Path, ...]:
        """Roots de leitura efetivos, sempre derivados do Workspace atual."""
        roots = [self.workspace.cwd, *self.allowed_read_roots]
        artifacts_root = self.session_paths.artifacts_dir if self.session_paths is not None else None
        if artifacts_root is not None and not any(artifacts_root.is_relative_to(root) for root in roots):
            roots.append(artifacts_root)
        return tuple(dict.fromkeys(path.resolve() for path in roots))
