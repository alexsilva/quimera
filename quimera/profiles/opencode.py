"""Componentes de `quimera.profiles.opencode`."""
import json
import os
from pathlib import Path
from typing import Any

from quimera.agent_events import SpyEvent
from quimera.paths import TMP_BASE_DIR
from quimera.profiles.base import ExecutionProfile, register
from quimera.domain.tool_line import build_tool_line
from quimera.profiles.spy_utils import format_agent_message_lines
from quimera.runtime.config import DEFAULT_MCP_CLIENT_TOOL_TIMEOUT_SECONDS


def _format_opencode_spy_event(line: str) -> list[SpyEvent]:
    """Resume eventos JSON do OpenCode em mensagens curtas para o modo SUMMARY."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return []

    etype = event.get("type")
    part = event.get("part", {}) or {}
    ptype = part.get("type")

    # O OpenCode pode emitir múltiplos step_start/step_finish durante uma única execução
    # (por subetapas). Exibir isso no spy gera ruído repetitivo de "iniciando/concluída".
    # O início/fim global já é coberto pelo pipeline comum do AgentClient.
    if etype == "step_start" or ptype == "step-start":
        return []
    if etype == "step_finish" or ptype == "step-finish":
        return []

    if etype == "text" or ptype == "text":
        return format_agent_message_lines(part.get("text") or "")

    tool_name = (
        part.get("tool")
        or part.get("tool_name")
        or part.get("name")
        or event.get("tool")
        or event.get("tool_name")
        or event.get("name")
    )
    marker = " ".join(filter(None, [str(etype or ""), str(ptype or "")])).lower()
    if tool_name and any(token in marker for token in {"tool", "call"}):
        inp = part.get("input") or part.get("args") or event.get("input") or event.get("args") or {}
        raw_status = str(part.get("status") or event.get("status") or "").strip().lower()
        is_end = (
            any(token in marker for token in {"result", "finish", "completed", "complete", "end"})
            or raw_status in {"completed", "complete", "ok", "success", "error", "failed", "failure"}
        )
        if raw_status in {"error", "failed", "failure"}:
            status = "error"
        elif is_end:
            status = "ok"
        else:
            status = "running"
        tool_call_id = part.get("callID") or part.get("call_id") or part.get("id")
        state = part.get("state")
        output = state.get("output") if isinstance(state, dict) else None
        tool_line = build_tool_line(
            tool_name,
            inp if isinstance(inp, dict) else None,
            status=status,
            tool_call_id=tool_call_id,
            tail=output if is_end and isinstance(output, str) else None,
        )
        return [
            SpyEvent(
                kind="tool",
                text=tool_line.to_text(),
                transient=True,
                data={
                    "tool": tool_name,
                    "operation": "end" if is_end else "start",
                    "status": status,
                    "input": inp,
                    "tool_call_id": tool_call_id,
                    "line": tool_line.to_payload(),
                },
            )
        ]

    return []


_OPENCODE_RW_PATHS = [
    str(Path.home() / ".local" / "share" / "opencode"),
    str(Path.home() / ".local" / "state" / "opencode")
]

# Padrões de ruído de stderr específicos do runtime bun (linha com número variável).
# O path real é "/$bunfs/..." — o "/" antes de "$bunfs" estava ausente nos padrões originais.
_BUN_STDERR_NOISE_PATTERNS = (
    r"^\s*at .+\(/?bunfs/",   # stack frame com função: "  at fn (/$bunfs/...)"
    r"^\s*at /?bunfs/",       # frame direto sem função: "  at /$bunfs/..."
)

class OpenCodeProfile(ExecutionProfile):
    """Profile do OpenCode com suporte a MCP via OPENCODE_CONFIG_CONTENT."""

    def mcp_server_args(self, socket_path: str) -> list[str]:
        """OpenCode não aceita MCP via CLI args."""
        return []

    def _config_content(self, socket_path: str | None) -> str:
        """Gera a configuração efêmera do OpenCode para o Quimera.

        O OpenCode trata paths fora do workspace como ``external_directory``.
        Como o socket e outros artefatos de sessão ficam sob ``TMP_BASE_DIR``,
        a permissão precisa viajar junto com a configuração do profile. Injetá-la
        por ``OPENCODE_CONFIG_CONTENT`` evita depender de um ``opencode.json``
        em cada workspace.
        """
        config: dict[str, Any] = {
            "permission": {
                "external_directory": {
                    str(TMP_BASE_DIR / "**"): "allow",
                }
            }
        }
        normalized_socket = (socket_path or "").strip()
        if normalized_socket:
            proxy_cmd = self._build_mcp_proxy_command(normalized_socket)
            config["mcp"] = {
                "quimera": {
                    "type": "local",
                    "command": proxy_cmd,
                    "enabled": True,
                    # O OpenCode aplica este timeout (ms, padrão 5000) às requests
                    # MCP, inclusive tools/call: a doc do SDK fala só em "fetching
                    # tools", mas tasks_delegate com wait=true devolvia "MCP error -32001:
                    # Request timed out" em 5 s, e o servidor tratava a desistência
                    # como cancelamento da delegação filha. Mesmo teto que o Codex
                    # recebe via tool_timeout_sec.
                    "timeout": int(DEFAULT_MCP_CLIENT_TOOL_TIMEOUT_SECONDS) * 1000,
                }
            }
        return json.dumps(config)

    def env_for_cli(self) -> dict:
        """Injeta permissões de runtime e, quando disponível, o MCP socket."""
        socket_path = (self._mcp_socket_path or "").strip()
        env = {"OPENCODE_CONFIG_CONTENT": self._config_content(socket_path)}
        if socket_path and not (os.environ.get("QUIMERA_MCP_TOOL_DEFERRAL") or "").strip():
            # O catálogo completo (67 tools, ~19k tokens) estoura o limite dos
            # modelos free do OpenCode ("Free usage limit reached"), que recusa
            # a requisição. O deferral expõe só o conjunto essencial mais
            # tool_search, mantendo o MCP utilizável. Um override explícito do
            # usuário (off) continua prevalecendo.
            env["QUIMERA_MCP_TOOL_DEFERRAL"] = "on"
        return env

    def effective_cmd(self) -> list[str]:
        """Comando efetivo com logs de erro do OpenCode no stderr.

        Sem ``--print-logs`` o OpenCode registra falhas fatais (ex.: cota free
        esgotada) apenas no próprio log e fica sem emitir stdout; o Quimera
        então espera até o timeout e reporta só "tempo limite esgotado".
        ``--log-level ERROR`` limita o stderr a erros, para o watchdog
        reconhecer a recusa do provedor e encerrar cedo com o motivo real.
        """
        cmd = list(super().effective_cmd())
        if "--print-logs" not in cmd:
            cmd.append("--print-logs")
        if not any(arg == "--log-level" or arg.startswith("--log-level=") for arg in cmd):
            cmd.extend(["--log-level", "ERROR"])
        return cmd


register(OpenCodeProfile(
    name="opencode",
    prefix="/opencode",
    icon="⚙️",
    style=("blue", "OpenCode"),
    cmd=["opencode", "--model=", "run", "--format=json", "--thinking"],
    capabilities=["general_coding", "code_review", "code_editing"],
    preferred_task_types=["code_edit", "code_review"],
    runtime_rw_paths=_OPENCODE_RW_PATHS,
    output_format="opencode-json",
    spy_stdout_formatter=_format_opencode_spy_event,
    supports_tools=True,
    has_builtin_tools=True,
    supports_code_editing=True,
    supports_long_context=False,
    supports_warm_pool=False,
    base_tier=2,
    stderr_noise_patterns=_BUN_STDERR_NOISE_PATTERNS,
))
