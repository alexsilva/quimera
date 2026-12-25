"""Componentes de `quimera.profiles.opencode`."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any

from quimera.agent_events import SpyEvent
from quimera.paths import TMP_BASE_DIR
from quimera.profiles.base import CliConnection, ExecutionProfile, register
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
        state = part.get("state")
        if not isinstance(state, dict):
            state = {}
        inp = (
            part.get("input")
            or part.get("args")
            or state.get("input")
            or state.get("args")
            or event.get("input")
            or event.get("args")
            or {}
        )
        raw_status = str(
            state.get("status") or part.get("status") or event.get("status") or ""
        ).strip().lower()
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
        output = state.get("output")
        if output is None and status == "error":
            output = state.get("error")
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
    r"^\s*at .+\(/?\$?bunfs/",   # stack frame com função: "  at fn (/$bunfs/...)"
    r"^\s*at /?\$?bunfs/",       # frame direto sem função: "  at /$bunfs/..."
    # OpenCode v2 despeja logs timestamps=... level=INFO mesmo com --log-level error.
    # Só WARN/ERROR/FATAL interessam ao diagnóstico do Quimera.
    r"^\s*timestamp=\S+\s+level=(?:ALL|TRACE|DEBUG|INFO)\b",
)


def _split_opencode_model_args(cmd: list[str]) -> tuple[list[str], str | None]:
    """Separa flags de modelo (--model/-m) do restante do comando do OpenCode."""
    remaining: list[str] = []
    model: str | None = None
    idx = 0
    while idx < len(cmd):
        arg = cmd[idx]
        if arg.startswith("--model=") or arg.startswith("-m="):
            value = arg.split("=", 1)[1].strip()
            if value:
                model = value
            idx += 1
            continue
        if arg in {"--model", "-m"}:
            if idx + 1 < len(cmd) and not cmd[idx + 1].startswith("-"):
                value = cmd[idx + 1].strip()
                if value:
                    model = value
                idx += 2
            else:
                idx += 1
            continue
        remaining.append(arg)
        idx += 1
    return remaining, model


def _insert_opencode_model(cmd: list[str], model: str | None) -> list[str]:
    """Insere --model depois do subcomando ``run`` (exigência do OpenCode v2)."""
    if not model:
        return cmd
    if "run" in cmd:
        insert_at = cmd.index("run") + 1
    elif cmd:
        insert_at = 1
    else:
        return ["opencode", "run", "--model", model]
    return [*cmd[:insert_at], "--model", model, *cmd[insert_at:]]


@dataclass
class OpenCodeProfile(ExecutionProfile):
    """Profile do OpenCode v2 com suporte a MCP via OPENCODE_CONFIG_CONTENT."""

    # Canal validado live no OpenCode; demais perfis CLI seguem folded até
    # validação própria. Override explícito por conexão continua prevalecendo.
    system_prompt_channel: str = "config"

    def configure_with_model(self, model_id: str) -> CliConnection:
        """Retorna conexão CLI do OpenCode v2 com ``--model`` depois de ``run``."""
        normalized = (model_id or "").strip()
        if not normalized:
            raise ValueError("model_id não pode ser vazio.")
        connection = self.effective_connection()
        if not isinstance(connection, CliConnection):
            raise ValueError(f"Profile '{self.name}' não usa driver CLI.")
        # Migra cmd persistido do formato v1 (--model= antes de run) para o v2.
        cmd, _ = _split_opencode_model_args(list(connection.cmd))
        cmd = _insert_opencode_model(cmd, normalized)
        return CliConnection(
            cmd=cmd,
            prompt_as_arg=connection.prompt_as_arg,
            output_format=connection.output_format,
            env=connection.env,
            cwd=connection.cwd,
            keep_stdin_open=connection.keep_stdin_open,
        )

    def mcp_server_args(self, socket_path: str) -> list[str]:
        """OpenCode não aceita MCP via CLI args."""
        return []

    def _config_content(self, socket_path: str | None, *, system_prompt_file: str | None = None) -> str:
        """Gera a configuração efêmera do OpenCode para o Quimera.

        O OpenCode trata paths fora do workspace como ``external_directory``.
        Como o socket e outros artefatos de sessão ficam sob ``TMP_BASE_DIR``,
        a permissão precisa viajar junto com a configuração do profile. Injetá-la
        por ``OPENCODE_CONFIG_CONTENT`` evita depender de um ``opencode.json``
        em cada workspace.
        """
        config: dict[str, Any] = {
            "permissions": [
                {
                    "action": "external_directory",
                    "resource": str(TMP_BASE_DIR / "*"),
                    "effect": "allow",
                }
            ]
        }
        normalized_socket = (socket_path or "").strip()
        if normalized_socket:
            proxy_cmd = self._build_mcp_proxy_command(normalized_socket)
            timeout_ms = int(DEFAULT_MCP_CLIENT_TOOL_TIMEOUT_SECONDS) * 1000
            config["mcp"] = {
                "servers": {
                    "quimera": {
                        "type": "local",
                        "command": proxy_cmd,
                        "disabled": False,
                        "codemode": False,
                        # O servidor MCP do Quimera fala 2025-11-25; pular a
                        # sondagem 2026-07-28 evita um processo extra por sessão.
                        "protocol": "legacy",
                        # O OpenCode aplica timeout (ms) às requests MCP,
                        # inclusive tools/call. Sem um valor maior que o
                        # delegate_timeout do servidor, delegate_task com
                        # wait=true devolve "Request timed out" e o servidor
                        # cancela a delegação filha.
                        "timeout": {
                            "catalog": timeout_ms,
                            "execution": timeout_ms,
                        },
                    }
                }
            }
        if system_prompt_file and str(system_prompt_file).strip():
            # ``instructions`` no OpenCode é uma lista de arquivos/globs/URLs
            # (docs v2). O system vai num arquivo temporário; só é injetado
            # quando o canal "config" está ativo (default do OpenCode).
            config["instructions"] = [str(system_prompt_file)]
        return json.dumps(config)

    def env_for_cli(self) -> dict:
        """Injeta permissões de runtime e, quando disponível, o MCP socket."""
        socket_path = (self._mcp_socket_path or "").strip()
        env = {"OPENCODE_CONFIG_CONTENT": self._config_content(socket_path)}
        if socket_path and not (os.environ.get("QUIMERA_MCP_TOOL_DEFERRAL") or "").strip():
            # O catálogo completo (67 tools, ~19k tokens) estoura o limite dos
            # modelos free do OpenCode ("Free usage limit reached"), que recusa
            # a requisição. O deferral expõe só o conjunto essencial mais
            # search_tools, mantendo o MCP utilizável. Um override explícito do
            # usuário (off) continua prevalecendo.
            env["QUIMERA_MCP_TOOL_DEFERRAL"] = "on"
        return env

    def prepare_cli_prompt(self, prompt, *, cmd: list[str], prompt_as_arg: bool, extra_env=None):
        from quimera.profiles.base import CliPromptPlan
        from quimera.runtime.drivers.prompt_adapter import render_cli_prompt

        env = dict(extra_env or {})
        effective_cmd = list(cmd)
        channel = self.resolve_system_prompt_channel()
        if prompt_as_arg or channel not in {"config"}:
            rendered = self.format_stdin_input(prompt)
            return CliPromptPlan(
                stdin_text=rendered,
                prompt_arg=rendered,
                cmd=effective_cmd,
                extra_env=env,
                channel="folded",
                disable_warm_pool=False,
            )

        split = render_cli_prompt(prompt)
        system_text = (split.system or "").strip()
        conversation = split.conversation
        if not system_text:
            rendered = self.format_stdin_input(conversation)
            return CliPromptPlan(
                stdin_text=rendered,
                prompt_arg=rendered,
                cmd=effective_cmd,
                extra_env=env,
                channel="folded",
                disable_warm_pool=False,
            )

        # Regera config preservando permissions/MCP e adicionando instructions
        # apontando para um arquivo temporário com o system do turno.
        import tempfile

        tmp_dir = TMP_BASE_DIR / "opencode-system-prompts"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, sys_path = tempfile.mkstemp(prefix="system-", suffix=".md", dir=str(tmp_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(system_text)
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
            try:
                os.unlink(sys_path)
            except Exception:
                pass
            raise
        socket_path = (self._mcp_socket_path or "").strip()
        baseline_config = json.loads(self._config_content(socket_path))
        existing_raw = env.get("OPENCODE_CONFIG_CONTENT")
        existing_config: dict[str, Any] | None = None
        if isinstance(existing_raw, str) and existing_raw.strip():
            try:
                parsed = json.loads(existing_raw)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                existing_config = parsed
        config: dict[str, Any] = (
            dict(existing_config) if existing_config is not None else dict(baseline_config)
        )
        initial_config = dict(baseline_config)
        # Garante as chaves geradas por env_for_cli (permissions/MCP Quimera)
        # mesmo quando o config existente veio de uma conexão customizada.
        for key in ("permissions", "mcp"):
            if key not in config and key in initial_config:
                config[key] = initial_config[key]
        baseline_mcp = initial_config.get("mcp")
        current_mcp = config.get("mcp")
        if isinstance(baseline_mcp, dict) and isinstance(current_mcp, dict):
            baseline_servers = baseline_mcp.get("servers")
            current_servers = current_mcp.get("servers")
            if isinstance(baseline_servers, dict):
                merged_servers = dict(current_servers or {}) if isinstance(current_servers, dict) else {}
                if "quimera" in baseline_servers:
                    merged_servers.setdefault("quimera", baseline_servers["quimera"])
                config["mcp"] = {
                    **baseline_mcp,
                    **current_mcp,
                    "servers": merged_servers,
                }
        config["instructions"] = [sys_path]
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
        rendered_conversation = self.format_stdin_input(conversation)
        return CliPromptPlan(
            stdin_text=rendered_conversation,
            prompt_arg=str(conversation),
            cmd=effective_cmd,
            extra_env=env,
            channel="config",
            # System muda por turno; OpenCode lê config no boot.
            disable_warm_pool=True,
            cleanup_paths=(sys_path,),
        )

    def effective_cmd(self) -> list[str]:
        """Comando efetivo compatível com OpenCode v2.

        ``--standalone`` sobe um servidor privado para que
        ``OPENCODE_CONFIG_CONTENT`` e as variáveis do proxy MCP cheguem ao
        processo (no modo padrão o OpenCode v2 conversa com o serviço em
        background, que não recebe esse ambiente). ``run`` vem antes de
        ``--model`` e ``--log-level`` usa os valores minúsculos aceitos pelo v2.
        ``--print-logs`` continua trazendo falhas fatais para o stderr; o
        formatter de ruído descarta as linhas INFO do servidor v2.
        """
        raw_cmd = list(super().effective_cmd())
        # Move --model legado (persistido antes de `run`) para a posição v2.
        cmd, model = _split_opencode_model_args(raw_cmd)
        cmd = _insert_opencode_model(cmd, model)
        if "--standalone" not in cmd:
            cmd.append("--standalone")
        if "--print-logs" not in cmd:
            cmd.append("--print-logs")
        log_level_idx = next(
            (
                idx for idx, arg in enumerate(cmd)
                if arg == "--log-level" or arg.startswith("--log-level=")
            ),
            None,
        )
        if log_level_idx is None:
            cmd.extend(["--log-level", "error"])
        else:
            arg = cmd[log_level_idx]
            if arg.startswith("--log-level="):
                cmd[log_level_idx] = "--log-level=" + arg.split("=", 1)[1].lower()
            elif log_level_idx + 1 < len(cmd):
                cmd[log_level_idx + 1] = cmd[log_level_idx + 1].lower()
        return cmd


register(OpenCodeProfile(
    name="opencode",
    prefix="/opencode",
    icon="⚙️",
    style=("blue", "OpenCode"),
    cmd=["opencode", "run", "--format=json", "--thinking"],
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
