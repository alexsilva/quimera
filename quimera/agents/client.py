"""AgentClient: orquestra chamadas a agentes externos (CLI e API)."""
import json
import hashlib
import logging
import math
import os
import queue
import signal
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from typing import Any

import quimera.profiles as profiles
from quimera.constants import MAX_STDERR_LINES
from quimera.domain.agent_run_scope import (
    SILENT_RUN_ID_PREFIX,
    is_silent_run,
    run_in_current_context,
    silent_run,
)
from quimera.domain.task_states import Visibility
from quimera.profiles.base import (
    CliConnection,
    CliPromptPlan,
    OpenAIConnection,
    mcp_proxy_pythonpath,
    mcp_proxy_runtime_ro_paths,
)
from quimera import process_factory as subprocess
from quimera.environment import RuntimeSecrets, build_env_vars
from quimera.sandbox.bwrap import (
    SandboxError,
    build_bwrap_cmd,
    build_secret_mask_cmd,
    build_workspace_sandbox_cmd,
)
from quimera.sandbox.state import agent_runtime_rw_paths, is_sandbox_enabled
from quimera.spy_output_presenter import SpyOutputPresenter
from quimera.domain.tool_line import (
    CATEGORY_GLYPHS,
    STATUS_MARKS,
    TRANSPORT_MCP_HTTP,
    ToolLine,
    build_tool_line,
)
from quimera.prompt_templates import PromptText

from quimera.agents.cancel_signal import ForkCancelEvent
from quimera.agents.parsers import (
    parse_codex_json,
    parse_opencode_json,
    parse_stream_json,
    stream_rate_limit,
)
from quimera.agents.process_runner import ProcessRunner, MAX_WALL_CLOCK_SECONDS
from quimera.agents.signal_guard import EscMonitor, terminate_process_group
from quimera.agents.warm_pool import WarmPool
from quimera.runtime.process_supervisor import ProcessSupervisor
from quimera.domain.execution import (
    ExecutionControlEvent,
    ExecutionControlSource,
    ExecutionControlStatus,
)
from quimera.agents.text_filters import (
    _strip_spinner,
    _should_ignore_stderr_line,
    _filter_stderr_lines,
    _is_rate_limit_signal,
    _reports_rate_limit_in_stream,
)
from quimera.runtime.drivers.openai_compat import (
    APIExecutionError as _APIExecutionError,
    FatalAPIError as _FatalAPIError,
    TransientAPIError as _TransientAPIError,
    _accepts_keyword,
)

_logger = logging.getLogger(__name__)

OpenAICompatDriver = None
DEFAULT_API_CANCEL_GRACE_SECONDS = 2.0


_GUI_VARS = frozenset({
    "DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
    "DBUS_SYSTEM_BUS_ADDRESS", "XAUTHORITY", "XDG_RUNTIME_DIR",
})


def _extract_cli_text_chunks(line: str, output_format: str | None) -> list[str]:
    """Extrai pensamento/resposta legíveis de uma linha emitida pelo CLI."""
    raw = str(line or "").strip()
    if not raw:
        return []
    if output_format not in {"stream-json", "codex-json", "opencode-json"}:
        return [raw]
    try:
        event = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(event, dict):
        return []

    chunks: list[str] = []

    def _append(value, *, thinking: bool = False) -> None:
        text = str(value or "").strip()
        if not text:
            return
        chunks.append(f"<think>{text}</think>" if thinking else text)

    if output_format == "stream-json":
        etype = event.get("type")
        if etype == "assistant":
            content = (event.get("message") or {}).get("content") or []
        elif etype == "message" and event.get("role") == "assistant":
            content = event.get("content") or []
        else:
            content = []
        if isinstance(content, str):
            _append(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type in {"thinking", "reasoning"}:
                    _append(
                        block.get("thinking") or block.get("reasoning") or block.get("text"),
                        thinking=True,
                    )
                elif block_type == "text":
                    _append(block.get("text"))
        return chunks

    if output_format == "codex-json":
        if event.get("type") not in {"item.started", "item.completed"}:
            return []
        item = event.get("item") or {}
        if not isinstance(item, dict):
            return []
        if item.get("type") == "reasoning":
            _append(item.get("text") or item.get("summary"), thinking=True)
        elif item.get("type") == "agent_message":
            _append(item.get("text"))
        return chunks

    part = event.get("part") or {}
    if not isinstance(part, dict):
        return []
    part_type = part.get("type")
    event_type = event.get("type")
    if part_type in {"reasoning", "thinking"} or event_type in {"reasoning", "thinking"}:
        _append(
            part.get("text") or part.get("reasoning") or part.get("thinking")
            or event.get("text") or event.get("reasoning") or event.get("thinking"),
            thinking=True,
        )
    elif part_type == "text" or event_type == "text":
        _append(part.get("text") or event.get("text"))
    return chunks


@dataclass
class _ApiRun:
    """Estado de uma execução via driver de API, compartilhado com a thread do driver.

    O contador de tools em curso decide se um run cancelado pode ser
    abandonado em background (nenhuma tool cruzou a fronteira de execução).
    """

    agent: Any
    prompt: PromptText
    driver: Any
    tool_executor: Any
    approval_scope: Any
    quiet: bool
    silent: bool
    from_agent: Any
    run_id: str | None
    on_text_chunk: Any
    progress_callback: Any
    run_activity_callback: Any
    cancel_event: threading.Event = field(default_factory=threading.Event)
    token: object = field(default_factory=object)
    result: Any = None
    error: BaseException | None = None
    abandoned: bool = False
    _tool_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _active_tools: int = 0
    _activity_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _last_activity: float = field(default_factory=time.monotonic, repr=False)

    def begin_tool_execution(self) -> bool:
        with self._tool_lock:
            if self.cancel_event.is_set() or self.is_abandoned():
                return False
            self._active_tools += 1
            self.touch_activity()
            return True

    def end_tool_execution(self) -> None:
        with self._tool_lock:
            self._active_tools = max(0, self._active_tools - 1)
            self.touch_activity()

    def has_active_tool_execution(self) -> bool:
        with self._tool_lock:
            return self._active_tools > 0

    def touch_activity(self) -> None:
        with self._activity_lock:
            if not self.abandoned:
                self._last_activity = time.monotonic()

    def last_activity(self) -> float:
        with self._activity_lock:
            return self._last_activity

    def mark_abandoned(self) -> bool:
        """Marca o run como órfão apenas se nenhuma tool estiver em execução.

        A checagem e a marcação ocorrem na mesma fronteira de
        ``begin_tool_execution`` (``_tool_lock``), impedindo que uma tool
        comece depois do abandono ou que a rodada seja liberada com uma tool
        recém-iniciada. Retorna False sem marcar quando há tool ativa.
        """
        with self._tool_lock:
            if self._active_tools > 0:
                return False
            with self._activity_lock:
                if self.abandoned:
                    return False
                self.abandoned = True
                return True

    def is_abandoned(self) -> bool:
        with self._activity_lock:
            return self.abandoned

    def set_result(self, result: Any) -> None:
        with self._activity_lock:
            if not self.abandoned:
                self.result = result

    def set_error(self, error: BaseException) -> None:
        with self._activity_lock:
            if not self.abandoned:
                self.error = error


class AgentClient:
    """Executa os agentes externos no diretório de trabalho do projeto."""

    _MAX_STDOUT_CHARS = 128_000
    _MAX_LOG_QUEUE_ITEMS = 512

    def __init__(self, renderer, metrics_file=None, idle_timeout=None, visibility=Visibility.SUMMARY,
                 tool_executor=None, error_reporter=None,
                 muted_reporter=None, session_id=None,
                 process_supervisor=None, pause_idle_if=None, workspace=None,
                 max_execution_seconds=None, mcp_pending_probe=None,
                 api_cancel_grace_seconds=None):
        """Inicializa uma instância de AgentClient."""
        self.renderer = renderer
        self.error_reporter = error_reporter
        self.muted_reporter = muted_reporter
        self.metrics_file = metrics_file
        self._metrics_lock = threading.Lock()
        self.idle_timeout = idle_timeout
        self.max_execution_seconds = max_execution_seconds
        self.api_cancel_grace_seconds = self._normalize_api_cancel_grace_seconds(
            api_cancel_grace_seconds
        )
        self._pause_idle_if = pause_idle_if
        self._mcp_pending_probe = mcp_pending_probe
        self._mcp_client_id = f"agent-client:{uuid.uuid4().hex}"
        self._pause_idle_callback = self._build_pause_idle_callback()
        self.visibility = Visibility(visibility)
        self.workspace = workspace
        self.runtime_secrets = RuntimeSecrets(workspace)
        # Injetado de app.py após criação do ToolExecutor; usado pelos drivers de API.
        self.tool_executor = tool_executor
        # Cache de instâncias de driver por nome de agente.
        self._api_drivers: dict = {}
        self._api_driver_signatures: dict = {}
        # Runs de API vivos. ``_active_api_runs`` é compartilhado com os forks
        # (o dono da rodada enxerga e cancela todos, inclusive os abandonados);
        # ``_own_api_runs`` é só deste client, para a parada seletiva de um fork.
        self._active_api_runs: dict[object, threading.Event] = {}
        self._own_api_runs: dict[object, threading.Event] = {}
        self._active_api_runs_lock = threading.Lock()
        self._can_abandon_cancelled_api_run = False
        self.tool_event_callback = None
        # Modo de execução ativo; quando definido, subprocessos são envolvidos com bwrap.
        self.execution_mode = None
        self._cancel_event = threading.Event()
        self._owns_cancel_event = True
        self._esc_monitor = EscMonitor(self._cancel_event)
        self._user_cancelled = False
        self._cancel_notice_lock = threading.Lock()
        self._cancel_notice_state = {"shown": False}
        self._call_lock = threading.RLock()
        self._run_activity_callback = None
        self._run_activity_run_id: str | None = None
        self._agent_running = False
        self._running_agent = None
        self._current_proc = None
        self._process_scope_id = f"agent-client:{uuid.uuid4().hex}"
        self._cancel_listeners: list = []
        self.session_id = session_id
        self._spy_output_presenter = SpyOutputPresenter(
            self.renderer,
            self.visibility,
            session_id=self.session_id,
        )
        self.last_spy_turn_detail: dict | None = None
        self._pending_summary_render: tuple | None = None
        # Diagnóstico estruturado da última execução que falhou (run/_call_api):
        # consumido pela camada de delegate para compor o recibo de falha.
        self.last_run_failure: dict | None = None
        self.rate_limit_detected = False
        self.rate_limit_detected_at: float | None = None
        self.rate_limit_retry_after: float | None = None
        self._warm_pool = WarmPool()
        self.process_supervisor: ProcessSupervisor | None = process_supervisor

    @property
    def working_dir(self) -> str | None:
        """Diretório do projeto resolvido pela instância de Workspace."""
        return str(self.workspace.cwd) if self.workspace is not None else None

    def _effective_max_execution_seconds(self) -> float:
        """Resolve o limite total da execução preservando o default legado."""
        configured = self.max_execution_seconds
        if (
            isinstance(configured, (int, float))
            and not isinstance(configured, bool)
            and configured > 0
        ):
            return float(configured)
        return float(MAX_WALL_CLOCK_SECONDS)

    @staticmethod
    def _normalize_api_cancel_grace_seconds(value) -> float:
        """Valida o prazo de drain de thread API cancelada, com default seguro."""
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
            and value >= 0
        ):
            return float(value)
        return DEFAULT_API_CANCEL_GRACE_SECONDS

    def _show_error(
        self,
        message: str,
        *,
        agent: str | None = None,
        command_name: str | None = None,
        error_kind: str | None = None,
        return_code: int | None = None,
    ) -> None:
        has_structured = not all(v is None for v in (agent, command_name, error_kind, return_code))
        if has_structured:
            try:
                self.renderer.show_error(
                    message,
                    agent=agent,
                    command_name=command_name,
                    error_kind=error_kind,
                    return_code=return_code,
                )
            except TypeError:
                rendered_message = self._format_error_for_reporter(
                    message,
                    agent=agent,
                    command_name=command_name,
                    error_kind=error_kind,
                    return_code=return_code,
                )
                self.renderer.show_error(rendered_message)
            return

        reporter = self.error_reporter
        if callable(reporter):
            rendered_message = self._format_error_for_reporter(
                message,
                agent=agent,
                command_name=command_name,
                error_kind=error_kind,
                return_code=return_code,
            )
            reporter(rendered_message)
            return
        self.renderer.show_error(message)

    @staticmethod
    def _agent_subject(agent: str | None, command_name: str) -> str:
        return (agent or "").strip() or command_name

    @classmethod
    def _format_error_for_reporter(
        cls,
        message: str,
        *,
        agent: str | None = None,
        command_name: str | None = None,
        error_kind: str | None = None,
        return_code: int | None = None,
    ) -> str:
        subject = cls._agent_subject(agent, command_name or "unknown")
        if error_kind == "agent_exit" and return_code is not None:
            return f"[erro] agente {subject} retornou código {return_code}"
        if error_kind == "agent_comm":
            return f"[erro] falha ao comunicar com {subject}: {message}"
        if error_kind == "agent_invalid_output":
            return f"[erro] agente {subject} não retornou saída válida"
        return message

    _RUN_FAILURE_STDERR_TAIL_CHARS = 1500

    def _record_run_failure(
        self,
        kind: str,
        message: str = "",
        *,
        agent: str | None = None,
        command: str | None = None,
        exit_code: int | None = None,
        signal_name: str | None = None,
        stderr_tail: str = "",
        stdout_tail: str = "",
        started_at: float | None = None,
        retry_after: float | None = None,
    ) -> None:
        """Registra o diagnóstico estruturado da falha corrente da execução.

        Mantém apenas a última falha: o consumidor (delegate) lê e limpa o slot
        logo após cada tentativa, antes de qualquer fallback reutilizar o client.

        ``stdout_tail`` só entra no diagnóstico quando o stderr filtrado veio
        vazio: CLIs como o opencode morrem com exit != 0 reportando o erro
        fatal como evento JSON no stdout, sem escrever nada no stderr.
        """
        failure: dict = {"error_kind": kind}
        if message:
            failure["message"] = str(message)
        if agent:
            failure["agent"] = str(agent)
        if command:
            failure["command"] = str(command)
        if exit_code is not None:
            failure["exit_code"] = int(exit_code)
        if signal_name:
            failure["signal"] = str(signal_name)
        tail = str(stderr_tail or "").strip()
        if tail:
            failure["stderr_tail"] = tail[-self._RUN_FAILURE_STDERR_TAIL_CHARS:]
        else:
            out_tail = str(stdout_tail or "").strip()
            if out_tail:
                failure["stdout_tail"] = out_tail[-self._RUN_FAILURE_STDERR_TAIL_CHARS:]
        if started_at is not None:
            failure["duration_s"] = round(time.monotonic() - started_at, 1)
        if retry_after is not None:
            failure["retry_after"] = retry_after
        self.last_run_failure = failure
        _logger.warning("Agent run failure diagnostic: %s", failure)

    def consume_last_run_failure(self) -> dict | None:
        """Retorna e limpa o diagnóstico da última falha de execução."""
        failure = self.last_run_failure
        self.last_run_failure = None
        return failure

    def _record_watch_termination(
        self, termination, *, agent, command, started_at, result_holder,
    ) -> None:
        """Registra desfechos anormais do watchdog do subprocess, se houver."""
        kinds = {
            ProcessRunner.CANCELLED: ("cancelled", "execução cancelada"),
            ProcessRunner.RATE_LIMIT: ("rate_limited", "rate limit do provedor"),
            ProcessRunner.TIMEOUT: (
                "idle_timeout", f"sem stdout por {self.idle_timeout}s",
            ),
            ProcessRunner.WALL_TIMEOUT: (
                "wall_timeout", "limite total de execução excedido",
            ),
        }
        entry = kinds.get(termination)
        if entry is None:
            return
        kind, message = entry
        stderr_tail = "".join(
            _filter_stderr_lines(agent, list(result_holder["stderr"]))
        )
        self._record_run_failure(
            kind,
            message,
            agent=agent,
            command=command,
            stderr_tail=stderr_tail,
            started_at=started_at,
            retry_after=self.rate_limit_retry_after if kind == "rate_limited" else None,
        )

    def _show_muted(self, message: str) -> None:
        reporter = self.muted_reporter
        if callable(reporter):
            reporter(message)
            return
        self.renderer.show_system_neutral(message)

    @staticmethod
    def _notify_run_activity(callback, activity) -> None:
        """Publica observabilidade best-effort sem afetar a execução do agente."""
        if callback is None or activity is None:
            return
        try:
            callback(activity)
        except Exception:
            _logger.warning("run activity callback failed", exc_info=True)

    def _notify_cli_run_activities(self, agent, line: str, callback) -> None:
        """Extrai atividade CLI sem permitir que telemetria afete a execução."""
        if callback is None:
            return
        try:
            events = self._spy_output_presenter.format_stdout(agent, line)
        except Exception:
            _logger.debug("run activity parsing failed agent=%s", agent, exc_info=True)
            return
        for event in events:
            activity = self._spy_output_presenter.tool_activity(event)
            self._notify_run_activity(callback, activity)

    def _show_tool_preview(self, line: ToolLine | str, *, agent: str | None = None, metadata=None) -> None:
        """Exibe preview operacional de tool no feed quando possível."""
        trusted_context = metadata.get("trusted_context") if isinstance(metadata, dict) else None
        transport = str(getattr(trusted_context, "transport", "") or "").strip().lower()
        if self.visibility == Visibility.QUIET and transport in {"openai_compat", "cloud"}:
            # Drivers de API já emitem chamada e conclusão pelo presenter comum.
            # Suprimir o preview do ToolExecutor evita duplicar a chamada em quiet;
            # MCP interno/HTTP continua usando este canal normalmente.
            return
        context = self._tool_preview_context(metadata)
        message = line.to_text() if isinstance(line, ToolLine) else line
        payload: dict[str, Any] | str = message
        if isinstance(line, ToolLine):
            payload = {"content": message, "tool_line": line.to_payload(), **context}
        elif context:
            payload = {"content": message, **context}
        if self.renderer.supports_agent_feed is True:
            show_tool_preview = getattr(self.renderer, "show_tool_preview", None)
            if callable(show_tool_preview):
                show_tool_preview(payload, agent=agent, metadata=metadata)
            else:
                self.renderer.show_feed(message, agent=agent, muted=True)
            return
        self._show_muted(message)

    def bind_tool_preview_callback(self, tool_executor, *, agent: str | None = None) -> None:
        """Registra o preview operacional compartilhado para tools sem approval."""
        set_tool_preview = getattr(tool_executor, "set_tool_preview_callback", None)
        if callable(set_tool_preview):
            def _preview(name, args, metadata=None) -> None:
                if is_silent_run(self._tool_run_id(metadata)):
                    # O fim de uma tool de execução silenciosa não vai ao feed;
                    # mostrar só o início deixaria uma linha órfã.
                    return
                context = self._tool_preview_context(metadata)
                line = build_tool_line(
                    name,
                    args,
                    tool_call_id=context.get("tool_call_id"),
                    transport=TRANSPORT_MCP_HTTP if context.get("transport") == TRANSPORT_MCP_HTTP else "",
                )
                self._show_tool_preview(
                    line,
                    agent=self._agent_from_tool_metadata(metadata) or agent,
                    metadata=metadata,
                )

            set_tool_preview(_preview)

    @staticmethod
    def _tool_run_id(metadata) -> str:
        """Id da execução dona da chamada, vindo de metadata confiável."""
        if not isinstance(metadata, dict):
            return ""
        run_id = getattr(metadata.get("trusted_context"), "run_id", None)
        if not run_id:
            state = metadata.get("_mcp_state")
            run_id = state.get("trusted_run_id") if isinstance(state, dict) else None
        return str(run_id or "")

    @staticmethod
    def _agent_from_tool_metadata(metadata) -> str | None:
        """Extrai o agente chamador de metadata MCP confiável."""
        if not isinstance(metadata, dict):
            return None
        context = metadata.get("trusted_context")
        agent_name = getattr(context, "agent_name", None)
        if agent_name:
            return str(agent_name)
        state = metadata.get("_mcp_state")
        if isinstance(state, dict) and state.get("agent_name"):
            return str(state["agent_name"])
        server_origin = str(getattr(context, "server_origin", "") or "").strip()
        transport = str(getattr(context, "transport", "") or "").strip()
        if server_origin == "mcp_http" or transport == "http_mcp":
            return "mcp-http"
        if isinstance(state, dict) and state.get("transport") == "http_mcp":
            return "mcp-http"
        return None

    @staticmethod
    def _tool_preview_context(metadata) -> dict[str, str]:
        """Extrai metadados visuais confiáveis de uma chamada de tool."""
        if not isinstance(metadata, dict):
            return {}
        # O id da chamada vale em todos os transportes: o feed pareia preview,
        # resultado e delegação por ele, não só para MCP HTTP.
        tool_call_id = str(metadata.get("tool_call_id") or "").strip()
        context = metadata.get("trusted_context")
        state = metadata.get("_mcp_state")
        server_origin = str(getattr(context, "server_origin", "") or "").strip()
        transport = str(getattr(context, "transport", "") or "").strip()
        state_transport = str(state.get("transport") or "").strip() if isinstance(state, dict) else ""
        is_http_mcp = (
            server_origin == "mcp_http"
            or transport == "http_mcp"
            or state_transport == "http_mcp"
        )
        if not is_http_mcp:
            return {"tool_call_id": tool_call_id} if tool_call_id else {}
        payload: dict[str, str] = {}
        if tool_call_id:
            payload["tool_call_id"] = tool_call_id
        for attr, key in (
            ("run_id", "run_id"),
            ("parent_run_id", "parent_run_id"),
            ("transport", "transport"),
            ("server_origin", "server_origin"),
            ("session_id", "session_id"),
            ("client_name", "client_name"),
            ("client_version", "client_version"),
            ("http_profile", "http_profile"),
        ):
            value = getattr(context, attr, None)
            if value:
                payload[key] = str(value)
        if payload.get("transport") == "http_mcp":
            payload["transport"] = "mcp_http"
        if isinstance(state, dict):
            client_info = state.get("client_info") or {}
            if isinstance(client_info, dict):
                if client_info.get("name") and not payload.get("client_name"):
                    payload["client_name"] = str(client_info["name"])
                if client_info.get("version") and not payload.get("client_version"):
                    payload["client_version"] = str(client_info["version"])
            if state.get("trace_id"):
                payload["trace_id"] = str(state["trace_id"])
            if state.get("trusted_run_id") and not payload.get("run_id"):
                payload["run_id"] = str(state["trusted_run_id"])
            if state.get("parent_run_id") and not payload.get("parent_run_id"):
                payload["parent_run_id"] = str(state["parent_run_id"])
        if metadata.get("mcp_msg_id") is not None:
            payload["mcp_msg_id"] = str(metadata["mcp_msg_id"])
        return {key: value for key, value in payload.items() if value}

    # Prefixos canônicos de ``ToolLine.to_text``: status e glifo de categoria
    # (``$`` é o de execução), além do ``tool:`` dos CLIs.
    _TOOL_CALL_TEXT_PREFIXES = (
        "tool:",
        *(f"{mark} " for mark in (*STATUS_MARKS.values(), *CATEGORY_GLYPHS.values())),
    )

    @classmethod
    def _is_tool_call_text(cls, text: str) -> bool:
        return text.strip().startswith(cls._TOOL_CALL_TEXT_PREFIXES)

    def reset_cancel_notices(self) -> None:
        """Permite exibir novamente avisos de cancelamento em um novo ciclo."""
        with self._cancel_notice_lock:
            self._cancel_notice_state["shown"] = False
            self._cancel_notice_state.pop("source", None)

    def reset_cancel_state(self) -> None:
        """Limpa cancelamento somente quando este client é dono da rodada.

        Clients que receberam um evento externo por ``share_cancel_event`` são
        consumidores: limpar esse evento permitiria que um fork ou delegate
        revivesse trabalho cancelado por outro fluxo. O dono da rodada continua
        responsável por limpar o evento antes de aceitar uma nova mensagem.
        """
        if not self._owns_cancel_event:
            self._user_cancelled = self._cancel_event.is_set()
            return
        self._user_cancelled = False
        self._cancel_event.clear()
        self.reset_cancel_notices()

    @property
    def user_cancelled(self) -> bool:
        """Indica cancelamento explícito solicitado pelo usuário."""
        return self._user_cancelled

    @user_cancelled.setter
    def user_cancelled(self, value: bool) -> None:
        self._user_cancelled = bool(value)

    @property
    def cancel_event(self) -> threading.Event:
        """Evento cooperativo compartilhado com runners e drivers."""
        return self._cancel_event

    @property
    def agent_running(self) -> bool:
        """Indica se há processo ou driver marcado como em execução."""
        return self._agent_running

    @property
    def mcp_client_id(self) -> str:
        """Identificador desta execução no servidor MCP da sessão."""
        return self._mcp_client_id

    @property
    def mcp_pending_probe(self):
        """Probe opcional que consulta chamadas MCP pendentes por client."""
        return self._mcp_pending_probe

    def _build_pause_idle_callback(self):
        """Constrói o callback estável de suspensão do idle timeout.

        Consulta, em ordem: o probe escopado por ``mcp_client_id`` (MCP desta
        execução) e o callback injetado explicitamente. O objeto é criado uma
        única vez para preservar a identidade observada em ``pause_idle_if``.
        """
        injected = self._pause_idle_if
        probe = self._mcp_pending_probe
        client_id = self._mcp_client_id

        def _pause_idle_if() -> bool:
            if callable(probe) and probe(client_id):
                return True
            if callable(injected):
                return bool(injected())
            return False

        return _pause_idle_if

    @property
    def pause_idle_if(self):
        """Callback que suspende idle timeout durante operações externas."""
        return self._pause_idle_callback

    def set_visibility(self, visibility) -> None:
        """Atualiza o nível de visibilidade em runtime, incluindo o spy presenter."""
        self.visibility = Visibility(visibility)
        presenter = getattr(self, "_spy_output_presenter", None)
        if presenter is not None:
            presenter.visibility = self.visibility

    def share_cancel_event(self, cancel_event: threading.Event) -> None:
        """Compartilha um evento de cancelamento com outro fluxo de execução."""
        if not all(callable(getattr(cancel_event, name, None)) for name in ("set", "clear", "is_set")):
            raise TypeError("cancel_event deve implementar set(), clear() e is_set()")
        self._cancel_event = cancel_event
        self._owns_cancel_event = False
        self._esc_monitor = EscMonitor(self._cancel_event)

    def _fork_tool_executor(self):
        """Cria o ToolExecutor isolado do fork, ou None se não for possível.

        Compartilhar o executor do chat com uma execução concorrente é inseguro:
        cancelamento de approval, spinner e callbacks de tool são reescritos por
        execução. Quando o executor injetado não sabe se isolar, devolvemos None
        em vez de reintroduzir o compartilhamento — o chamador então serializa
        no client primário, que continua correto.
        """
        tool_executor = self.tool_executor
        if tool_executor is None:
            return None
        fork_executor = getattr(tool_executor, "fork_for_concurrent_run", None)
        if not callable(fork_executor):
            return None
        return fork_executor()

    def fork_for_concurrent_run(self) -> "AgentClient | None":
        """Cria um client isolado para uma execução concorrente.

        ``AgentClient.run`` deliberadamente não é reentrante porque mantém estado
        mutável por processo (``_current_proc``, ``_agent_running``, warm pool e
        drivers de API). O fork preserva a configuração operacional do client do
        chat, mas recebe estado de execução próprio — inclusive um
        ``ToolExecutor`` isolado. O evento de cancelamento do fork observa o da
        rodada, para que Ctrl+C continue cancelando todas as execuções, mas é
        próprio: ``cancel_own_work`` para só este fork (``/stop``, menu de
        agentes em execução) sem tocar nos demais.

        Retorna ``None`` quando há um ``tool_executor`` injetado que não sabe se
        isolar: sem executor próprio o fork não é seguro, e o chamador deve
        serializar no client primário.
        """
        forked_tool_executor = self._fork_tool_executor()
        if self.tool_executor is not None and forked_tool_executor is None:
            return None
        forked = AgentClient(
            self.renderer,
            metrics_file=self.metrics_file,
            idle_timeout=self.idle_timeout,
            max_execution_seconds=self.max_execution_seconds,
            visibility=self.visibility,
            tool_executor=forked_tool_executor,
            error_reporter=self.error_reporter,
            muted_reporter=self.muted_reporter,
            session_id=self.session_id,
            process_supervisor=self.process_supervisor,
            pause_idle_if=self._pause_idle_if,
            workspace=self.workspace,
            mcp_pending_probe=self._mcp_pending_probe,
            api_cancel_grace_seconds=self.api_cancel_grace_seconds,
        )
        forked.execution_mode = self.execution_mode
        forked.tool_event_callback = self.tool_event_callback
        forked.share_cancel_event(ForkCancelEvent(self._cancel_event))
        forked._cancel_notice_lock = self._cancel_notice_lock
        forked._cancel_notice_state = self._cancel_notice_state
        forked._active_api_runs = self._active_api_runs
        forked._active_api_runs_lock = self._active_api_runs_lock
        forked._can_abandon_cancelled_api_run = True
        return forked

    def has_active_work(self) -> bool:
        """Indica trabalho ainda vivo, inclusive chamadas API abandonadas pelo chamador."""
        if self._agent_running:
            return True
        with self._active_api_runs_lock:
            return bool(self._active_api_runs)

    def _register_api_run(self, token: object, cancel_event: threading.Event) -> None:
        with self._active_api_runs_lock:
            self._active_api_runs[token] = cancel_event
            self._own_api_runs[token] = cancel_event

    def _unregister_api_run(self, token: object) -> None:
        with self._active_api_runs_lock:
            self._active_api_runs.pop(token, None)
            self._own_api_runs.pop(token, None)

    def _cancel_active_api_runs(self) -> None:
        """Cancela os runs de API ao alcance deste client.

        O dono do evento da rodada alcança todos os runs registrados, inclusive
        os abandonados por forks; um fork alcança só os próprios, para que
        parar um prompt não derrube os demais.
        """
        with self._active_api_runs_lock:
            runs = self._active_api_runs if self._owns_cancel_event else self._own_api_runs
            cancel_events = list(runs.values())
        for cancel_event in cancel_events:
            cancel_event.set()

    def _is_expected_termination_return_code(self, return_code) -> bool:
        """Retorna True para SIGTERM decorrente de cancelamento controlado."""
        if return_code not in {-15, 143}:
            return False
        return self._cancel_event.is_set() or self._user_cancelled

    def _show_cancelled_once(self) -> None:
        """Publica uma única confirmação estruturada de cancelamento."""
        should_show = False
        with self._cancel_notice_lock:
            if not self._cancel_notice_state["shown"]:
                self._cancel_notice_state["shown"] = True
                should_show = True
            source = self._cancel_notice_state.get("source") or ExecutionControlSource.USER
        if should_show:
            self.renderer.show_execution_control(
                ExecutionControlEvent(
                    status=ExecutionControlStatus.CANCELLED,
                    source=source,
                    agent=self._running_agent,
                )
            )

    # ------------------------------------------------------------------
    # Helpers de sinal (delegam para EscMonitor para retrocompatibilidade)
    # ------------------------------------------------------------------

    def _start_esc_monitor(self) -> None:
        self._esc_monitor.start()

    def _stop_esc_monitor(self) -> None:
        self._agent_running = False
        self._esc_monitor.stop()

    def _terminate_process_group(self, proc) -> None:
        terminate_process_group(proc)

    def is_cancelled(self) -> bool:
        """Retorna True se o trabalho ativo foi cancelado."""
        return self._cancel_event.is_set() or self._user_cancelled

    def add_cancel_listener(self, listener) -> None:
        """Registra callback disparado quando o trabalho ativo é cancelado.

        Usado para propagar o cancelamento do usuário a AgentClients de
        background (delegações), que possuem cancel_event próprio.
        """
        self._cancel_listeners.append(listener)

    def _notify_cancel_listeners(self) -> None:
        for listener in list(self._cancel_listeners):
            try:
                listener()
            except Exception:
                _logger.debug("cancel listener falhou", exc_info=True)

    def cancel_active_work(
        self, source: ExecutionControlSource = ExecutionControlSource.USER
    ) -> None:
        """Cancela o trabalho atual e encerra subprocessos ainda vivos.

        `source` distingue cancelamento do usuário (Esc, /debate cancel) de
        cancelamento do sistema (timeout de debate) na notificação exibida.
        """
        self._user_cancelled = True
        with self._cancel_notice_lock:
            self._cancel_notice_state.setdefault("source", source)
        self._cancel_event.set()
        self._cancel_active_api_runs()
        # Listeners primeiro: clients de background precisam do cancel_event
        # setado antes do SIGTERM chegar, para tratar -15 como término esperado.
        self._notify_cancel_listeners()
        self._terminate_own_processes()

    def cancel_own_work(
        self, source: ExecutionControlSource = ExecutionControlSource.USER
    ) -> None:
        """Para só o trabalho deste client, sem cancelar a rodada.

        É o caminho do ``/stop`` e do menu de agentes em execução: aciona o
        evento próprio do fork, os runs de API próprios e os processos do seu
        escopo. O evento da rodada, os listeners e o aviso único de
        cancelamento seguem reservados ao dono (Ctrl+C); este client passa a
        emitir o próprio aviso, atribuído ao agente parado. No dono da rodada
        equivale a ``cancel_active_work``.

        O aviso é emitido aqui, e não só pelo laço do ``run``: como o Ctrl+C
        (``ChatLifecycle.handle_local_interrupt``), a parada precisa aparecer
        no feed mesmo quando o processo morre antes de o runner observar o
        evento e o ``run`` termina pelo código de saída, em silêncio.
        """
        if self._owns_cancel_event:
            self.cancel_active_work(source)
            return
        self._user_cancelled = True
        self._cancel_notice_lock = threading.Lock()
        self._cancel_notice_state = {"shown": False, "source": source}
        self._cancel_event.set()
        self._cancel_active_api_runs()
        self._terminate_own_processes()
        self._show_cancelled_once()

    def _terminate_own_processes(self) -> None:
        current_proc = self._current_proc
        if current_proc is not None:
            try:
                self._terminate_process_group(current_proc)
            except Exception:
                _logger.debug("cancel_active_work: falha ao terminar current_proc", exc_info=True)
        if self.process_supervisor is not None:
            try:
                self.process_supervisor.terminate_scope(self._process_scope_id)
            except Exception:
                _logger.debug("cancel_active_work: falha ao terminar processos supervisionados", exc_info=True)

    # ------------------------------------------------------------------
    # Formatação de stdout ao vivo
    # ------------------------------------------------------------------

    def _show_formatted_stdout(self, agent: str | None, line: str) -> bool:
        """Exibe mensagens resumidas de stdout quando o profile oferece formatter."""
        return self._spy_output_presenter.consume_stdout(agent, line)

    def _render_agent_transient(self, message: str, *, agent: str | None, muted: bool = False) -> None:
        """Renderiza linha ao vivo do agente priorizando a janela transient rolante."""
        if agent and (muted or self.renderer.supports_agent_feed is True):
            self.renderer.update_agent_transient(agent, message)
            return
        if muted:
            self.renderer.show_plain(message, agent=agent, muted=True)
        else:
            self.renderer.show_plain(message, agent=agent)

    @classmethod
    def _append_capped_stdout(cls, result_holder: dict, chunk: str) -> None:
        """Mantém apenas a cauda recente de stdout para evitar retenção ilimitada.

        Tolera holders legados sem ``stdout_activity`` (ou outras chaves):
        nesse caso a atividade monotônica parte do total já acumulado.
        """
        chunks = result_holder.setdefault("stdout_chunks", deque())
        previous_total = int(result_holder.get("stdout_total", 0) or 0)
        activity = result_holder.get("stdout_activity")
        if activity is None:
            activity = previous_total
        chunks.append(chunk)
        result_holder["stdout_total"] = previous_total + len(chunk)
        result_holder["stdout_activity"] = int(activity) + len(chunk)  # monotônico: nunca decresce
        result_holder.setdefault("stdout_truncated", False)

        while chunks and result_holder["stdout_total"] > cls._MAX_STDOUT_CHARS:
            removed = chunks.popleft()
            result_holder["stdout_total"] -= len(removed)
            result_holder["stdout_truncated"] = True

    @staticmethod
    def _get_capped_stdout(result_holder: dict) -> str:
        """Retorna stdout concatenado com marcador quando houve descarte de prefixo."""
        output = "".join(result_holder["stdout_chunks"])
        if result_holder["stdout_truncated"]:
            return "[...stdout truncado...]\n" + output
        return output

    @classmethod
    def _enqueue_log_item(cls, log_queue, item) -> None:
        """Enfileira saída ao vivo com descarte do item mais antigo sob pressão."""
        if log_queue is None:
            return
        try:
            log_queue.put_nowait(item)
            return
        except queue.Full:
            pass

        try:
            log_queue.get_nowait()
        except queue.Empty:
            return

        try:
            log_queue.put_nowait(item)
        except queue.Full:
            return

    # ------------------------------------------------------------------
    # Helpers de ambiente e comando
    # ------------------------------------------------------------------

    def _build_run_env(self, extra_env=None) -> dict:
        """Constrói ambiente do agente sem expor segredos privados globais."""
        env = build_env_vars(
            os.environ,
            workspace=self.workspace,
            runtime_secrets=self.runtime_secrets,
        )
        env = {k: v for k, v in env.items() if k not in _GUI_VARS}
        env.update({"NO_COLOR": "1", "TERM": "dumb", "COLORTERM": ""})
        if extra_env:
            env.update(extra_env)
        return env

    def _build_effective_cmd(
        self,
        cmd: list,
        agent: str | None,
        cwd: str | None,
        *,
        die_with_parent: bool = True,
    ) -> tuple[list, str | None]:
        """Resolve o comando efetivo, aplicando bwrap se necessário."""
        effective_cwd = cwd or self.working_dir
        protected_files = (
            self.workspace.protected_files
            if self.workspace is not None
            else self.runtime_secrets.existing_files()
        )
        profile = profiles.get(agent) if agent else None
        profile_socket_path = getattr(profile, "mcp_socket_path", None)
        if not isinstance(profile_socket_path, str):
            profile_socket_path = getattr(profile, "_mcp_socket_path", None)
        proxy_ro_paths = (
            mcp_proxy_runtime_ro_paths()
            if isinstance(profile_socket_path, str) and profile_socket_path.strip()
            else []
        )
        sandbox_enabled = is_sandbox_enabled(self.workspace)
        if sandbox_enabled and effective_cwd:
            # Um agente conhecido recebe somente os próprios diretórios de
            # runtime. Lista vazia é uma decisão explícita do profile e não
            # pode abrir credenciais/estado de outros agentes por fallback.
            rw_paths = (
                list(getattr(profile, "runtime_rw_paths", []) or [])
                if profile is not None
                else agent_runtime_rw_paths()
            )
            workspace_root = (
                str(self.workspace.cwd)
                if self.workspace is not None
                else effective_cwd
            )
            mode = self.execution_mode
            return build_workspace_sandbox_cmd(
                workspace_root,
                effective_cwd,
                list(cmd),
                [str(path) for path in protected_files],
                ro_paths=proxy_ro_paths,
                rw_paths=rw_paths,
                die_with_parent=die_with_parent,
                read_only_workspace=bool(mode and mode.read_only_fs),
                allow_network=bool(mode.allow_network) if mode else True,
            ), effective_cwd
        if self.execution_mode is not None and effective_cwd:
            effective_cmd = build_bwrap_cmd(
                self.execution_mode,
                effective_cwd,
                cmd,
                profile=profile,
                hidden_paths=[str(path) for path in protected_files],
                ro_paths=proxy_ro_paths,
                die_with_parent=die_with_parent,
            )
            return effective_cmd, effective_cwd
        if effective_cwd:
            return build_secret_mask_cmd(
                effective_cwd,
                list(cmd),
                [str(path) for path in protected_files],
                die_with_parent=die_with_parent,
            ), effective_cwd
        return list(cmd), effective_cwd

    # ------------------------------------------------------------------
    # run() — execução de subprocess
    # ------------------------------------------------------------------

    def run(
        self,
        cmd,
        input_text=None,
        silent=False,
        agent=None,
        show_status=True,
        extra_env=None,
        cwd=None,
        _primed_proc=None,
        progress_callback=None,
        on_text_chunk=None,
    ):
        """Executa um comando (agente CLI) e retorna o stdout completo."""
        if self._agent_running:
            # run() não é reentrante: um segundo run sobre o mesmo client
            # limpa cancel_event/_user_cancelled do run ativo, sobrescreve
            # _current_proc e para o EscMonitor ao terminar. Delegações
            # concorrentes devem usar um AgentClient isolado (background
            # dispatch). O log alto garante que a regressão nunca seja muda.
            _logger.error(
                "AgentClient.run() reentrante: '%s' iniciado enquanto '%s' ainda executa "
                "neste client; use o dispatch de background isolado para delegações",
                agent or (cmd[0] if cmd else "?"),
                self._running_agent or "?",
            )
            self._record_run_failure(
                "client_busy",
                f"client ocupado com '{self._running_agent or '?'}'",
                agent=agent, command=cmd[0] if cmd else None,
            )
            return None
        run_started = time.monotonic()
        self.last_run_failure = None
        if self._cancel_event.is_set():
            self._user_cancelled = True
            self._show_cancelled_once()
            self._record_run_failure(
                "cancelled", "cancelado antes de iniciar",
                agent=agent, command=cmd[0] if cmd else None,
            )
            return None
        self._user_cancelled = False
        self.rate_limit_detected = False
        self.rate_limit_detected_at = None
        self.rate_limit_retry_after = None
        self._agent_running = True
        self._running_agent = agent or (cmd[0] if cmd else None)
        self._start_esc_monitor()
        proc = self._spawn_cli_process(
            cmd, agent=agent, cwd=cwd, extra_env=extra_env,
            primed_proc=_primed_proc, run_started=run_started,
        )
        if proc is None:
            return None

        result_holder = {
            "stdout_chunks": deque(),
            "stdout_total": 0,
            "stdout_activity": 0,
            "stdout_truncated": False,
            "stderr": deque(maxlen=MAX_STDERR_LINES * 2),
            "error": None,
        }
        log_queue = queue.Queue(maxsize=self._MAX_LOG_QUEUE_ITEMS) if not silent else None
        self._spy_output_presenter.reset()
        stdout_thread, stderr_thread = self._start_cli_readers(
            proc, result_holder, log_queue, on_text_chunk
        )
        if not self._send_cli_input(proc, input_text, cmd=cmd, agent=agent, run_started=run_started):
            return None

        runner = ProcessRunner(
            proc, stdout_thread, stderr_thread, result_holder,
            self._cancel_event, self.idle_timeout,
            max_wall_clock=self._effective_max_execution_seconds(),
            pause_idle_if=self.pause_idle_if,
            watch_stderr_rate_limit=not _reports_rate_limit_in_stream(agent),
        )

        try:
            if silent:
                termination = self._watch_cli_silent(
                    runner, cmd=cmd, agent=agent, progress_callback=progress_callback
                )
            else:
                assert log_queue is not None
                termination = self._watch_cli_verbose(
                    runner, log_queue, cmd=cmd, agent=agent,
                    show_status=show_status, progress_callback=progress_callback,
                )
            self.rate_limit_detected = runner.rate_limit_detected
            self.rate_limit_detected_at = runner.rate_limit_detected_at
            self._record_watch_termination(
                termination, agent=agent, command=cmd[0] if cmd else None,
                started_at=run_started, result_holder=result_holder,
            )
            if self._abort_cli_run_on_termination(
                termination, cmd=cmd, agent=agent, runner=runner, silent=silent
            ):
                return None
            if silent:
                self._log_silent_cli_output(agent, result_holder)
            collected = self._collect_cli_output(
                proc, cmd=cmd, agent=agent, silent=silent,
                result_holder=result_holder, run_started=run_started,
            )
            if collected is None:
                return None
            output, error = collected
        finally:
            # Se estamos desenrolando por exceção (ex.: callback de progresso
            # falhou), o subprocesso não pode ficar órfão nem o transient
            # "processando" preso na tela.
            if sys.exc_info()[0] is not None:
                if proc.poll() is None:
                    try:
                        terminate_process_group(proc)
                    except Exception as term_exc:
                        _logger.warning("falha ao encerrar o grupo de processos de %s: %s", cmd[0], term_exc)
                try:
                    self.renderer.clear_agent_transient(agent or cmd[0])
                except Exception as render_exc:
                    _logger.warning("falha ao limpar o transient de %s: %s", agent or cmd[0], render_exc)
            if self.process_supervisor is not None:
                self.process_supervisor.unregister(proc)
            should_render_turn_summary = not silent and self.visibility in {Visibility.SUMMARY, Visibility.FULL}
            self.last_spy_turn_detail = self._spy_output_presenter.finalize_turn(
                agent,
                render_summary=False,
            )
            self._pending_summary_render = (agent, self.last_spy_turn_detail, should_render_turn_summary)
            self._agent_running = False
            self._running_agent = None
            self._stop_esc_monitor()
            self._spy_output_presenter.reset()

        return self._report_cli_exit(
            proc, cmd=cmd, agent=agent, silent=silent,
            output=output, error=error, run_started=run_started,
        )

    def _spawn_cli_process(self, cmd, *, agent, cwd, extra_env, primed_proc, run_started):
        """Sobe o subprocesso do agente (ou reaproveita o pré-aquecido).

        Em falha de sandbox ou de spawn o erro já foi mostrado e registrado;
        devolve None e deixa o client liberado.
        """
        env = self._build_run_env(extra_env)
        try:
            effective_cmd, effective_cwd = self._build_effective_cmd(cmd, agent, cwd)
        except SandboxError as exc:
            self._agent_running = False
            self._running_agent = None
            self._stop_esc_monitor()
            self._show_error(f"[sandbox] {exc}")
            self._record_run_failure(
                "spawn_failed", f"sandbox: {exc}",
                agent=agent, command=cmd[0] if cmd else None, started_at=run_started,
            )
            return None
        if primed_proc is not None and primed_proc.poll() is None:
            proc = primed_proc
            _logger.debug("[warm-pool] reutilizando processo pré-aquecido: %s", cmd[0])
        else:
            if primed_proc is not None:
                _logger.debug("[warm-pool] processo pré-aquecido expirou: %s", cmd[0])
            try:
                proc = subprocess.popen_text(
                    effective_cmd,
                    env=env,
                    cwd=effective_cwd,
                    start_new_session=True,
                )
            except OSError as exc:
                self._agent_running = False
                self._running_agent = None
                self._stop_esc_monitor()
                self._show_error(f"[erro] não foi possível iniciar {cmd[0]}: {exc}")
                self._record_run_failure(
                    "spawn_failed", str(exc),
                    agent=agent, command=cmd[0] if cmd else None, started_at=run_started,
                )
                return None
        self._current_proc = proc
        if self.process_supervisor is not None:
            self.process_supervisor.register(
                proc,
                owner=agent or "cli",
                label=cmd[0] if cmd else None,
                scope_id=self._process_scope_id,
            )
        return proc

    def _start_cli_readers(self, proc, result_holder, log_queue, on_text_chunk):
        """Inicia as threads que drenam stdout e stderr do agente.

        stdout vai ao holder (com teto), ao callback de streaming e, fora do
        modo silencioso, à fila de log que o watchdog consome.
        """
        text_chunk_callback_failed = False

        def _relay_text_chunks(line: str) -> None:
            """Entrega cada linha de stdout sem interferir no renderer."""
            nonlocal text_chunk_callback_failed
            if text_chunk_callback_failed or not callable(on_text_chunk):
                return
            try:
                on_text_chunk(line)
            except Exception:
                # Streaming ao vivo é observabilidade best-effort: uma falha
                # no consumidor não pode derrubar o processo do agente.
                text_chunk_callback_failed = True
                _logger.warning("CLI on_text_chunk callback failed", exc_info=True)

        def _read_stdout():
            try:
                if proc.stdout:
                    for line in proc.stdout:
                        self._append_capped_stdout(result_holder, line)
                        _relay_text_chunks(line)
                        # Toda saída não silenciosa passa pelo presenter. Ele é
                        # quem aplica a política de visibilidade por evento; em
                        # quiet ainda precisamos interpretar stdout para manter
                        # chamadas e conclusões de tools visíveis.
                        if log_queue is not None:
                            self._enqueue_log_item(log_queue, ("stdout", line))
            except Exception as exc:
                result_holder["error"] = exc

        def _read_stderr():
            try:
                if proc.stderr:
                    for line in proc.stderr:
                        result_holder["stderr"].append(line)
                        if log_queue is not None:
                            self._enqueue_log_item(log_queue, ("stderr", line))
            except Exception as exc:
                result_holder["error"] = exc

        stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
        stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
        stdout_thread.start()
        stderr_thread.start()
        return stdout_thread, stderr_thread

    def _send_cli_input(self, proc, input_text, *, cmd, agent, run_started) -> bool:
        """Escreve o prompt no stdin do agente e o fecha; False se a escrita falhou."""
        try:
            if input_text and proc.stdin:
                proc.stdin.write(input_text)
                proc.stdin.flush()
            if proc.stdin:
                proc.stdin.close()
        except Exception as exc:
            self._agent_running = False
            self._running_agent = None
            self._stop_esc_monitor()
            self._show_error(f"[erro] falha ao enviar input para {cmd[0]}: {exc}")
            self._record_run_failure(
                "agent_comm", f"falha ao enviar input: {exc}",
                agent=agent, command=cmd[0] if cmd else None, started_at=run_started,
            )
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                # O fallback é deliberadamente no PID, nunca no grupo do processo.
                try:
                    proc.kill()
                except OSError:
                    pass
            except OSError as wait_exc:
                _logger.debug("falha ao aguardar %s após erro de input: %s", cmd[0], wait_exc)
            return False
        return True

    def _pump_tool_input_once(self) -> bool:
        """Processa aprovação/ask_user pendente enquanto aguardamos CLI.

        Agentes CLI com MCP podem bloquear esperando a resposta de uma
        tool. Se essa tool pede aprovação humana, o pedido fica na fila do
        InputBroker e precisa ser processado pela thread principal que está
        justamente dentro deste watchdog.
        """
        executor = self.tool_executor
        process_input = getattr(executor, "process_pending_input_once", None)
        if not callable(process_input):
            return False
        try:
            return bool(process_input())
        except Exception:
            _logger.debug("CLI input pump failed", exc_info=True)
            return False

    def _watch_cli_silent(self, runner, *, cmd, agent, progress_callback):
        """Acompanha o agente sem renderizar saída; só bombeia input de tools e progresso."""
        def _on_tick_silent(elapsed):
            self._pump_tool_input_once()
            if progress_callback:
                progress_callback(f"aguardando resposta de {agent or cmd[0]}... {elapsed}s")

        return runner.watch(on_tick=_on_tick_silent)

    def _log_silent_cli_output(self, agent, result_holder) -> None:
        """No modo silencioso, stdout vai ao log em debug e stderr filtrado em warning."""
        debug_output = self._get_capped_stdout(result_holder)
        if debug_output:
            _logger.debug(debug_output)
        filtered_stderr = _filter_stderr_lines(agent, list(result_holder["stderr"]))
        if filtered_stderr:
            _logger.warning("".join(filtered_stderr))

    def _watch_cli_verbose(self, runner, log_queue, *, cmd, agent, show_status, progress_callback):
        """Acompanha o agente renderizando stdout pelo presenter e stderr como transient."""
        stderr_lines_shown = 0
        _first_stdout_seen = [False]

        def _on_item(stream_type, line):
            nonlocal stderr_lines_shown
            if (
                stream_type == "stderr"
                and runner.watch_stderr_rate_limit
                and _is_rate_limit_signal(line)
            ):
                runner.notify_rate_limit()
            cleaned = _strip_spinner(line.rstrip("\n"))
            if not cleaned.strip():
                if show_status:
                    _lbl = self._spy_output_presenter.compose_status_label(cmd[0])
                    self.renderer.update_agent_transient(agent or cmd[0], _lbl)
                return
            if stream_type == "stdout":
                _first_stdout_seen[0] = True
                self._show_formatted_stdout(agent, cleaned)
                return
            if stream_type == "stderr" and _should_ignore_stderr_line(agent, line):
                return
            self._spy_output_presenter.flush(agent)
            if show_status:
                _lbl = self._spy_output_presenter.compose_status_label(cmd[0])
                self.renderer.update_agent_transient(agent or cmd[0], _lbl)
            _stderr_limit = MAX_STDERR_LINES * 5
            if stderr_lines_shown < _stderr_limit:
                if self._is_tool_call_text(cleaned):
                    self._render_agent_transient(cleaned, agent=agent, muted=True)
                else:
                    self._render_agent_transient(cleaned, agent=agent)
            elif stderr_lines_shown == _stderr_limit:
                self._render_agent_transient(
                    f"... (stderr truncado, máximo {_stderr_limit} linhas)", agent=agent)
            stderr_lines_shown += 1

        def _on_tick(elapsed):
            self._pump_tool_input_once()
            if progress_callback:
                progress_callback(f"aguardando resposta de {agent or cmd[0]}...")

        self._spy_output_presenter.notify_agent_started(agent)
        termination = runner.watch(log_queue=log_queue, on_item=_on_item, on_tick=_on_tick)
        self.renderer.clear_agent_transient(agent or cmd[0])
        return termination

    def _abort_cli_run_on_termination(self, termination, *, cmd, agent, runner, silent) -> bool:
        """Encerra o run quando o watchdog parou por cancelamento, rate limit ou timeout.

        Devolve True quando o run deve terminar sem resultado. Em modo
        silencioso o motivo vai só ao log; com renderer, à tela.
        """
        if termination == ProcessRunner.CANCELLED:
            self.cancel_active_work()
            self._agent_running = False
            self._current_proc = None
            self._stop_esc_monitor()
            self._show_cancelled_once()
            return True
        if termination not in (ProcessRunner.RATE_LIMIT, ProcessRunner.TIMEOUT, ProcessRunner.WALL_TIMEOUT):
            return False
        self._agent_running = False
        self._current_proc = None
        self._stop_esc_monitor()
        if termination == ProcessRunner.RATE_LIMIT:
            if silent:
                _logger.warning("[rate limit] %s em espera; cedendo para outros agentes", cmd[0])
            else:
                self._show_error(
                    f"[rate limit] {cmd[0]} em espera; cedendo para outros agentes")
        elif termination == ProcessRunner.TIMEOUT:
            if silent:
                _logger.warning(
                    "[erro] idle timeout after %ds without stdout for %s",
                    self.idle_timeout,
                    cmd[0],
                )
            else:
                self._show_error(
                    f"[erro] idle timeout after {self.idle_timeout}s without stdout for {cmd[0]}")
        else:
            if silent:
                _logger.warning(
                    "[erro] wall-clock timeout for %s (limit %ds)",
                    cmd[0], runner._max_wall_clock,
                )
            else:
                self._show_error(
                    f"[erro] wall-clock timeout for {cmd[0]} (limit {runner._max_wall_clock}s)")
        return True

    def _collect_cli_output(self, proc, *, cmd, agent, silent, result_holder, run_started):
        """Aguarda o processo e devolve ``(stdout, stderr filtrado)``.

        None quando uma thread leitora falhou: o erro já foi mostrado e registrado.
        """
        self._spy_output_presenter.flush(agent)
        proc.wait()
        if not silent and self.visibility == Visibility.SUMMARY and proc.returncode == 0 and not self._cancel_event.is_set():
            if agent:
                self.renderer.show_plain("execução concluída", agent=agent, muted=True)
            else:
                self._show_muted(f"← {cmd[0]} concluído")
        if result_holder["error"]:
            self._show_error(
                str(result_holder["error"]),
                agent=agent,
                command_name=cmd[0],
                error_kind="agent_comm",
            )
            self._record_run_failure(
                "agent_comm", str(result_holder["error"]),
                agent=agent, command=cmd[0] if cmd else None,
                started_at=run_started,
            )
            return None

        output = self._get_capped_stdout(result_holder).strip()
        error = "".join(_filter_stderr_lines(agent, list(result_holder["stderr"]))).strip()
        return output, error

    def _report_cli_exit(self, proc, *, cmd, agent, silent, output, error, run_started):
        """Traduz código de saída e stdout vazio em erro e recibo; devolve o stdout útil."""
        provider_limit = stream_rate_limit(output) if _reports_rate_limit_in_stream(agent) else None
        if provider_limit is not None:
            # Cota ou rate limit relatados no stream do CLI (o processo sai com
            # erro comum): o dispatch trata como rate limit, não como falha.
            self.rate_limit_detected = True
            self.rate_limit_retry_after = provider_limit.retry_after
            if self.rate_limit_detected_at is None:
                self.rate_limit_detected_at = time.time()
            self._show_error(f"[erro] {agent or cmd[0]}: {provider_limit.message}")
            self._record_run_failure(
                "rate_limited", provider_limit.message,
                agent=agent, command=cmd[0] if cmd else None,
                exit_code=proc.returncode, started_at=run_started,
                retry_after=provider_limit.retry_after,
            )
            return None
        if proc.returncode != 0:
            if self._is_expected_termination_return_code(proc.returncode):
                self._record_run_failure(
                    "cancelled", "processo terminado por cancelamento",
                    agent=agent, command=cmd[0] if cmd else None,
                    exit_code=proc.returncode, started_at=run_started,
                )
                return None
            signal_name = None
            if proc.returncode < 0:
                signal_number = -proc.returncode
                try:
                    signal_name = signal.Signals(signal_number).name
                except (ValueError, AttributeError):
                    signal_name = f"SIG{signal_number}"
                _logger.warning(
                    "agent subprocess terminou por sinal inesperado: "
                    "agent=%s command=%s pid=%s scope=%s signal=%s "
                    "cancel_event=%s user_cancelled=%s",
                    agent,
                    cmd[0] if cmd else None,
                    getattr(proc, "pid", None),
                    self._process_scope_id,
                    signal_name,
                    self._cancel_event.is_set(),
                    self._user_cancelled,
                )
            self._show_error(
                f"[erro] retornou código {proc.returncode}",
                agent=agent,
                command_name=cmd[0],
                error_kind="agent_exit",
                return_code=proc.returncode,
            )
            self._record_run_failure(
                "process_died",
                f"processo retornou código {proc.returncode}",
                agent=agent, command=cmd[0] if cmd else None,
                exit_code=proc.returncode, signal_name=signal_name,
                stderr_tail=error, stdout_tail=output,
                started_at=run_started,
            )
            if error and (silent or agent):
                tail = "\n".join(error.splitlines()[-5:])
                if self._is_tool_call_text(tail):
                    self.renderer.show_plain(tail, agent=agent, muted=True)
                else:
                    self.renderer.show_plain(tail, agent=agent)
            return None

        if not output:
            self._record_run_failure(
                "invalid_output" if error else "empty_response",
                "saída vazia com stderr" if error else "saída vazia",
                agent=agent, command=cmd[0] if cmd else None,
                exit_code=proc.returncode, stderr_tail=error,
                started_at=run_started,
            )
            if error:
                self._show_error(
                    "",
                    agent=agent,
                    command_name=cmd[0],
                    error_kind="agent_invalid_output",
                )
                if silent or agent:
                    tail = "\n".join(error.splitlines()[-5:])
                    if self._is_tool_call_text(tail):
                        self.renderer.show_plain(tail, agent=agent, muted=True)
                    else:
                        self.renderer.show_plain(tail, agent=agent)
            return None

        return output

    # ------------------------------------------------------------------
    # Parser wrappers (mantidos para retrocompatibilidade e testes)
    # ------------------------------------------------------------------

    def _parse_stream_json(self, raw: str, agent: str) -> str | None:
        return parse_stream_json(raw, agent, self.tool_event_callback)

    def _parse_codex_json(self, raw: str, agent: str) -> str | None:
        return parse_codex_json(raw, agent, self.tool_event_callback)

    def _parse_opencode_json(self, raw: str, agent: str) -> str | None:
        return parse_opencode_json(raw, agent, self.tool_event_callback)

    # ------------------------------------------------------------------
    # Profile resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_profile_connection(profile):
        """Resolve a conexão efetiva com fallback para objetos profile simplificados."""
        resolver = AgentClient._profile_callable(profile, "effective_connection")
        if callable(resolver):
            connection = resolver()
            if isinstance(connection, (OpenAIConnection, CliConnection)):
                return connection
        driver = getattr(profile, "driver", "cli")
        if isinstance(driver, str) and driver != "cli":
            return OpenAIConnection(
                model=getattr(profile, "model", None) or "gpt-4o",
                base_url=getattr(profile, "base_url", None) or "https://api.openai.com/v1",
                api_key_env=getattr(profile, "api_key_env", None),
                provider=driver,
                supports_native_tools=getattr(profile, "supports_tools", True),
            )
        return CliConnection(
            cmd=list(getattr(profile, "cmd", None) or []),
            prompt_as_arg=getattr(profile, "prompt_as_arg", False),
            output_format=getattr(profile, "output_format", None),
        )

    @staticmethod
    def _resolve_profile_cli_attrs(profile, connection) -> tuple[list[str], bool, str | None]:
        """Resolve atributos CLI com fallback para profiles simplificados em testes."""
        if isinstance(connection, CliConnection):
            cmd_resolver = AgentClient._profile_callable(profile, "effective_cmd")
            cmd = cmd_resolver() if callable(cmd_resolver) else list(connection.cmd)
            output_format = connection.output_format
            if output_format is None:
                output_resolver = AgentClient._profile_callable(
                    profile, "effective_output_format"
                )
                output_format = output_resolver() if callable(output_resolver) else getattr(profile, "output_format", None)
            return cmd, connection.prompt_as_arg, output_format
        cmd_resolver = AgentClient._profile_callable(profile, "effective_cmd")
        prompt_resolver = AgentClient._profile_callable(profile, "effective_prompt_as_arg")
        output_resolver = AgentClient._profile_callable(profile, "effective_output_format")
        if callable(cmd_resolver) and callable(prompt_resolver) and callable(output_resolver):
            return cmd_resolver(), prompt_resolver(), output_resolver()
        return (
            list(getattr(profile, "cmd", None) or []),
            bool(getattr(profile, "prompt_as_arg", False)),
            getattr(profile, "output_format", None),
        )

    @staticmethod
    def _should_use_warm_pool(profile, cmd: list[str], *, has_mcp_context: bool = False) -> bool:
        """Retorna se o profile permite processo pré-aquecido para execução CLI."""
        if not cmd:
            return False
        if has_mcp_context:
            return False
        profile_hook = getattr(type(profile), "should_use_warm_pool", None)
        if callable(profile_hook):
            return bool(profile_hook(profile, cmd))
        return bool(getattr(profile, "supports_warm_pool", True))

    @staticmethod
    def _folded_prompt_plan(
        profile,
        prompt,
        *,
        cmd: list[str],
        extra_env: dict[str, str],
        cleanup_paths: tuple[str, ...] = (),
    ):
        """Plano legado: prompt inteiro em um único canal, formatado como antes."""
        format_stdin_input = AgentClient._profile_callable(profile, "format_stdin_input")
        rendered = format_stdin_input(prompt) if callable(format_stdin_input) else prompt
        return CliPromptPlan(
            stdin_text=rendered,
            prompt_arg=rendered,
            cmd=list(cmd),
            extra_env=dict(extra_env),
            channel="folded",
            disable_warm_pool=False,
            cleanup_paths=cleanup_paths,
        )

    @staticmethod
    def _cleanup_prompt_files(plan) -> None:
        """Remove arquivos temporários do plano, sem mascarar o erro do run."""
        for path in tuple(getattr(plan, "cleanup_paths", ()) or ()):
            try:
                os.unlink(path)
            except OSError:
                pass

    @staticmethod
    def _prepare_cli_prompt_plan(
        profile,
        prompt,
        *,
        cmd: list[str],
        prompt_as_arg: bool,
        extra_env: dict[str, str],
    ):
        """Resolve o plano de entrega do prompt com fallback legado.

        Perfis simplificados (mocks/test doubles) que não implementam
        ``prepare_cli_prompt`` caem no comportamento antigo: ``str(prompt)``
        (ou ``format_stdin_input``) em um único canal folded.
        """
        prepare = AgentClient._profile_callable(profile, "prepare_cli_prompt")
        if callable(prepare):
            try:
                plan = prepare(
                    prompt,
                    cmd=list(cmd),
                    prompt_as_arg=prompt_as_arg,
                    extra_env=dict(extra_env),
                )
            except Exception:
                _logger.exception(
                    "prepare_cli_prompt falhou; usando folded para profile=%s",
                    getattr(profile, "name", "?"),
                )
                plan = None
            if plan is not None:
                raw_channel = getattr(plan, "channel", "folded")
                channel = (
                    raw_channel.strip().lower()
                    if isinstance(raw_channel, str)
                    else "folded"
                )
                cleanup = getattr(plan, "cleanup_paths", ()) or ()
                if isinstance(cleanup, (list, tuple)):
                    cleanup_paths = tuple(
                        str(path)
                        for path in cleanup
                        if isinstance(path, (str, os.PathLike))
                    )
                else:
                    cleanup_paths = ()
                plan_cmd = getattr(plan, "cmd", None)
                plan_env = getattr(plan, "extra_env", None)
                stdin_text = getattr(plan, "stdin_text", None)
                prompt_arg = getattr(plan, "prompt_arg", None)
                disable_warm = bool(getattr(plan, "disable_warm_pool", False))
                # Só aceita canais implementados no cliente CLI e payloads
                # reais; qualquer plano suspeito cai no folded sem perda.
                valid_plan = (
                    channel in {"folded", "flag", "config"}
                    and isinstance(stdin_text, (str, PromptText))
                    and isinstance(prompt_arg, (str, PromptText))
                    and isinstance(plan_cmd, (list, tuple))
                    and isinstance(plan_env, dict)
                )
                if valid_plan and prompt_as_arg and channel != "folded":
                    # Regra absoluta: com prompt_as_arg, o plano final é folded.
                    valid_plan = False
                if valid_plan:
                    assert isinstance(stdin_text, (str, PromptText))
                    assert isinstance(prompt_arg, (str, PromptText))
                    assert isinstance(plan_cmd, (list, tuple))
                    assert isinstance(plan_env, dict)
                    return CliPromptPlan(
                        stdin_text=stdin_text,
                        prompt_arg=prompt_arg,
                        cmd=list(plan_cmd),
                        extra_env=dict(plan_env),
                        channel=channel,
                        disable_warm_pool=disable_warm or channel != "folded",
                        cleanup_paths=cleanup_paths,
                    )
                for path in cleanup_paths:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

        # Fallback legado: comportamento idêntico ao anterior.
        return AgentClient._folded_prompt_plan(
            profile, prompt, cmd=cmd, extra_env=extra_env
        )

    @staticmethod
    def _profile_callable(profile, name: str):
        """Resolve callable real do profile sem aceitar atributos fabricados por mocks."""
        class_attr = getattr(type(profile), name, None)
        if callable(class_attr):
            return lambda *args, **kwargs: class_attr(profile, *args, **kwargs)
        profile_dict = getattr(profile, "__dict__", {})
        explicit_attr = profile_dict.get(name) if isinstance(profile_dict, dict) else None
        return explicit_attr if callable(explicit_attr) else None

    def _api_connection_signature(self, connection: OpenAIConnection) -> tuple:
        """Retorna assinatura estável da conexão usada para cache do driver API."""
        extra_body = getattr(connection, "extra_body", None)
        if isinstance(extra_body, dict):
            # Snapshot profundo: tuple(sorted(items)) retinha referências para
            # dicts internos; mutações in-place ficavam invisíveis ao cache.
            extra_body_sig: object = json.dumps(
                extra_body,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
        else:
            extra_body_sig = extra_body
        api_key_env = getattr(connection, "api_key_env", None)
        api_key_value = self.runtime_secrets.get(api_key_env) if api_key_env else "ollama"
        api_key_fingerprint = (
            hashlib.sha256(api_key_value.encode("utf-8")).hexdigest()
            if api_key_value
            else None
        )
        return (
            getattr(connection, "model", None),
            getattr(connection, "base_url", None),
            getattr(connection, "api_key_env", None),
            getattr(connection, "provider", None),
            getattr(connection, "supports_native_tools", None),
            getattr(connection, "max_connections", None),
            getattr(connection, "max_model_requests", None),
            getattr(connection, "request_timeout", 300.0),
            getattr(connection, "context_window", None),
            getattr(connection, "context_reserve_tokens", None),
            api_key_fingerprint,
            extra_body_sig,
        )

    @staticmethod
    def _close_api_driver(driver) -> None:
        close = getattr(driver, "close", None)
        if not callable(close):
            return
        try:
            close()
        except Exception:
            _logger.exception("falha ao fechar driver OpenAI-compatible")

    def invalidate_api_driver(self, agent: str | None = None) -> None:
        """Invalida driver OpenAI-compatible cacheado para um agente ou todos."""
        if agent is None:
            drivers = list({id(driver): driver for driver in self._api_drivers.values()}.values())
            self._api_drivers.clear()
            self._api_driver_signatures.clear()
            for driver in drivers:
                self._close_api_driver(driver)
            return
        driver = self._api_drivers.pop(agent, None)
        self._api_driver_signatures.pop(agent, None)
        if driver is not None:
            self._close_api_driver(driver)

    # ------------------------------------------------------------------
    # call() — ponto de entrada principal
    # ------------------------------------------------------------------

    def call(
        self,
        agent,
        prompt: PromptText,
        silent=False,
        show_status=True,
        quiet=False,
        on_text_chunk=None,
        allow_tools=True,
        progress_callback=None,
        from_agent=None,
    ):
        """Executa um agente de forma serializada neste client.

        O cancelamento é limpo no início da rodada pelo chamador proprietário
        (por exemplo, ``ChatLifecycle``), nunca aqui. Assim um cancelamento que
        ocorre entre o precheck do gateway e esta chamada não é apagado.
        """
        with self._call_lock:
            if self._cancel_event.is_set():
                self._user_cancelled = True
                self._show_cancelled_once()
                return None
            with self._silent_run_identity(silent):
                return self._call_impl(
                    agent,
                    prompt,
                    silent=silent,
                    show_status=show_status,
                    quiet=quiet,
                    on_text_chunk=on_text_chunk,
                    allow_tools=allow_tools,
                    progress_callback=progress_callback,
                    from_agent=from_agent,
                )

    @contextmanager
    def _silent_run_identity(self, silent):
        """Dá identidade à execução silenciosa e a registra enquanto ela roda.

        O id viaja no ``trusted_context`` (API) ou no prelude do proxy MCP (CLI)
        e deixa o callback de preview do executor compartilhado reconhecer a
        execução e não exibir só o início de uma tool cujo fim nunca chega ao feed.
        """
        if not silent:
            yield
            return
        previous_run_id = self._run_activity_run_id
        run_id = previous_run_id or f"{SILENT_RUN_ID_PREFIX}{uuid.uuid4()}"
        self._run_activity_run_id = run_id
        try:
            with silent_run(run_id):
                yield
        finally:
            self._run_activity_run_id = previous_run_id

    def call_with_run_activity(
        self,
        agent,
        prompt: PromptText,
        *,
        run_activity_callback=None,
        run_id: str | None = None,
        **kwargs,
    ):
        """Executa uma chamada associando observabilidade de tools ao run atual."""
        with self._call_lock:
            previous_callback = self._run_activity_callback
            previous_run_id = self._run_activity_run_id
            self._run_activity_callback = run_activity_callback
            self._run_activity_run_id = str(run_id) if run_id else None
            try:
                return self.call(agent, prompt, **kwargs)
            finally:
                self._run_activity_callback = previous_callback
                self._run_activity_run_id = previous_run_id

    def _call_impl(
        self,
        agent,
        prompt: PromptText,
        silent=False,
        show_status=True,
        quiet=False,
        on_text_chunk=None,
        allow_tools=True,
        progress_callback=None,
        from_agent=None,
    ):
        """Resolve o comando do agente e delega a execução."""
        run_activity_callback = self._run_activity_callback
        run_id = self._run_activity_run_id
        profile = profiles.get(agent)
        if profile is None:
            self._show_error(f"[erro] agente desconhecido: {agent}")
            return None
        self._pending_summary_render = None
        self._spy_output_presenter.reset()
        connection = self._resolve_profile_connection(profile)
        if isinstance(connection, OpenAIConnection):
            self._spy_output_presenter.set_turn_runtime("openai")
            return self._call_api(
                agent, profile, prompt,
                silent=silent,
                show_status=show_status,
                quiet=quiet,
                on_text_chunk=on_text_chunk,
                allow_tools=allow_tools,
                progress_callback=progress_callback,
                from_agent=from_agent,
                run_activity_callback=run_activity_callback,
                run_id=run_id,
            )
        self._spy_output_presenter.set_turn_runtime("cli")
        cmd, prompt_as_arg, output_format = self._resolve_profile_cli_attrs(profile, connection)
        extra_env = dict(connection.env or {}) if isinstance(connection, CliConnection) else {}
        env_hook = self._profile_callable(profile, "env_for_cli")
        if callable(env_hook):
            extra_env.update(env_hook())
        socket_descriptor = getattr(type(profile), "mcp_socket_path", None)
        if isinstance(socket_descriptor, property):
            socket_path = socket_descriptor.__get__(profile, type(profile))
        else:
            socket_path = getattr(profile, "_mcp_socket_path", None)
        has_mcp_context = (
            bool(isinstance(socket_path, str) and socket_path.strip())
            or "OPENCODE_CONFIG_CONTENT" in extra_env
            or "QUIMERA_FAKE_MCP_SOCKET" in extra_env
        )
        if has_mcp_context:
            inherited_pythonpath = extra_env.get(
                "PYTHONPATH", os.environ.get("PYTHONPATH")
            )
            extra_env["PYTHONPATH"] = mcp_proxy_pythonpath(inherited_pythonpath)
            # Identifica este AgentClient no servidor MCP para escopar o
            # pause_idle_if às chamadas pendentes da própria execução.
            extra_env["QUIMERA_MCP_CLIENT_ID"] = str(self._mcp_client_id)
        if agent and has_mcp_context:
            extra_env["QUIMERA_MCP_AGENT_NAME"] = str(agent)
            if from_agent:
                extra_env["QUIMERA_MCP_PARENT_AGENT"] = str(from_agent)
            if run_id:
                # Identidade criada pelo AgentGateway; o proxy MCP a envia no
                # prelude autenticado, sem confiar em metadata do tool call.
                extra_env["QUIMERA_MCP_RUN_ID"] = str(run_id)
        tool_config = getattr(self.tool_executor, "config", None)
        if getattr(tool_config, "allow_ask_user", True) is False:
            current = str(extra_env.get("QUIMERA_MCP_DISABLED_TOOLS") or "")
            disabled_tools = [name.strip() for name in current.split(",") if name.strip()]
            if "ask_user" not in disabled_tools:
                disabled_tools.append("ask_user")
            extra_env["QUIMERA_MCP_DISABLED_TOOLS"] = ",".join(disabled_tools)
        if self.tool_executor is not None:
            get_approval_scope = getattr(self.tool_executor, "get_thread_approval_scope", None)
            if callable(get_approval_scope):
                approval_scope = get_approval_scope()
                if approval_scope:
                    extra_env["QUIMERA_MCP_APPROVAL_SCOPE"] = approval_scope

        # Planeja entrega do prompt (Fase 2): separa system/conversa quando o
        # perfil declara canal dedicado. O default preserva o comportamento
        # legado (folded = str(prompt) inteiro via format_stdin_input).
        prompt_plan = self._prepare_cli_prompt_plan(
            profile,
            prompt,
            cmd=cmd,
            prompt_as_arg=prompt_as_arg,
            extra_env=extra_env,
        )
        cmd = prompt_plan.cmd
        extra_env = dict(prompt_plan.extra_env)
        # Telemetria sem conteúdo do prompt.
        _logger.info(
            "cli_prompt_channel=%s agent=%s prompt_as_arg=%s",
            prompt_plan.channel,
            agent,
            prompt_as_arg,
        )

        env_override = extra_env or None
        cwd = connection.cwd if isinstance(connection, CliConnection) else None
        run_kwargs = {
            "silent": silent,
            "agent": agent,
            "show_status": show_status,
            "progress_callback": progress_callback,
        }
        if on_text_chunk is not None or run_activity_callback is not None:
            def _on_cli_stdout_line(line: str) -> None:
                if on_text_chunk is not None:
                    for text in _extract_cli_text_chunks(line, output_format):
                        on_text_chunk({"text": text, "_quimera_cli_semantic": True})
                self._notify_cli_run_activities(agent, line, run_activity_callback)

            run_kwargs["on_text_chunk"] = _on_cli_stdout_line
        if env_override is not None:
            run_kwargs["extra_env"] = env_override
        if cwd is not None:
            run_kwargs["cwd"] = cwd
        try:
            if prompt_as_arg:
                # System NUNCA vai no argumento do usuário; o plano finaliza folded.
                raw = self.run([*cmd, prompt_plan.prompt_arg], input_text=None, **run_kwargs)
            else:
                _extra_env = run_kwargs.get("extra_env")
                try:
                    _effective_cmd, _effective_cwd = self._build_effective_cmd(
                        cmd,
                        agent,
                        run_kwargs.get("cwd"),
                        die_with_parent=False,
                    )
                except SandboxError:
                    # Sem warm pool; o self.run abaixo reporta o erro fail-closed.
                    _effective_cmd, _effective_cwd = None, None
                _plan_disables_warm_pool = bool(prompt_plan.disable_warm_pool)
                _use_warm_pool = (
                    not _plan_disables_warm_pool
                    and not prompt_plan.cleanup_paths
                    and _effective_cmd is not None
                    and self._should_use_warm_pool(
                        profile,
                        cmd,
                        has_mcp_context=has_mcp_context,
                    )
                )
                _slot = self._warm_pool.take(_effective_cmd, _effective_cwd, _extra_env) if _use_warm_pool else None
                if not _use_warm_pool and not has_mcp_context and _effective_cmd is not None:
                    # Se houver um slot antigo para esse comando, descarta para evitar
                    # processos ociosos extras no gerenciador.
                    _stale_slot = self._warm_pool.take(_effective_cmd, _effective_cwd, _extra_env)
                    if _stale_slot is not None:
                        _stale_slot.discard()
                stdin_input = prompt_plan.stdin_text
                raw = self.run(cmd, input_text=stdin_input, _primed_proc=_slot.proc if _slot else None, **run_kwargs)
                if _use_warm_pool:
                    self._warm_pool.schedule_warm(
                        _effective_cmd,
                        self._build_run_env(_extra_env),
                        _effective_cwd,
                        _extra_env,
                    )
        finally:
            self._cleanup_prompt_files(prompt_plan)
        fmt = output_format
        if fmt == "stream-json" and raw is not None:
            return parse_stream_json(raw, agent, self.tool_event_callback)
        if fmt == "codex-json" and raw is not None:
            return parse_codex_json(raw, agent, self.tool_event_callback)
        if fmt == "opencode-json" and raw is not None:
            return parse_opencode_json(raw, agent, self.tool_event_callback)
        return raw

    def _call_api(
        self,
        agent,
        profile,
        prompt: PromptText,
        silent=False,
        show_status=True,
        quiet=False,
        on_text_chunk=None,
        allow_tools=True,
        progress_callback=None,
        from_agent=None,
        run_activity_callback=None,
        run_id: str | None = None,
    ):
        """Executa agentes com driver de API (ex: openai_compat para Ollama)."""
        api_started = time.monotonic()
        self.last_run_failure = None
        connection = self._resolve_profile_connection(profile)
        if not isinstance(connection, OpenAIConnection):
            self._show_error(f"[erro] conexão inválida para driver de API: {agent}")
            self._record_run_failure(
                "spawn_failed", "conexão inválida para driver de API", agent=agent,
            )
            return None
        resolved = self._ensure_api_driver(agent, profile, connection)
        if resolved is None:
            return None
        driver_instance, is_first_call = resolved
        if self._cancel_event.is_set():
            self._user_cancelled = True
            self._show_cancelled_once()
            self._record_run_failure(
                "cancelled", "cancelado antes de iniciar", agent=agent,
            )
            return None
        self.rate_limit_detected = False
        self.rate_limit_detected_at = None
        self.rate_limit_retry_after = None
        self._agent_running = True
        self._running_agent = agent
        self._start_esc_monitor()
        status_cm = self.renderer.running_status("", agent=agent) if (
                show_status and not silent and not quiet) else nullcontext(None)
        status_label = f"[dim]{'conectando' if is_first_call else 'aguardando'} {connection.model}...[/dim]"
        effective_tool_executor = None
        should_render_turn_summary = (
            not silent and self.visibility in {Visibility.SUMMARY, Visibility.FULL}
        )

        try:
            with status_cm as status:
                if status is not None:
                    status.update(status_label)
                effective_tool_executor = self._select_api_tool_executor(
                    profile, connection, allow_tools=allow_tools
                )
                approval_scope = self._attach_api_tool_executor(
                    effective_tool_executor, agent=agent, status=status
                )
                run = _ApiRun(
                    agent=agent,
                    prompt=prompt,
                    driver=driver_instance,
                    tool_executor=effective_tool_executor,
                    approval_scope=approval_scope,
                    quiet=quiet,
                    silent=silent,
                    from_agent=from_agent,
                    run_id=run_id,
                    on_text_chunk=on_text_chunk,
                    progress_callback=progress_callback,
                    run_activity_callback=run_activity_callback,
                )
                if self._cancel_event.is_set():
                    run.cancel_event.set()

                # A thread do driver herda a identidade da execução: os eventos
                # visuais que ela emite precisam chegar ao cartão deste run.
                t = threading.Thread(
                    target=run_in_current_context(self._run_api_driver),
                    args=(run,),
                    daemon=True,
                )
                self._register_api_run(run.token, run.cancel_event)
                t.start()

                if not self._wait_for_api_driver(t, run, connection=connection, api_started=api_started):
                    return None

                if run.cancel_event.is_set() or self._cancel_event.is_set():
                    # O próprio driver pode concluir imediatamente após o
                    # cancelamento do client, sem permanecer vivo tempo
                    # suficiente para o loop acima propagar o evento. Normalize
                    # o estado público do client também nesse caminho rápido.
                    run.cancel_event.set()
                    self._user_cancelled = True
                    self._show_cancelled_once()
                    self.invalidate_api_driver(agent)
                    self._record_run_failure(
                        "cancelled", "execução cancelada",
                        agent=agent, started_at=api_started,
                    )
                    return None

                if run.error is not None:
                    return self._handle_api_driver_error(
                        run.error, agent=agent, profile=profile,
                        connection=connection, api_started=api_started,
                    )

                if run.result is None:
                    self._record_run_failure(
                        "empty_response", "driver de API não retornou resposta",
                        agent=agent, started_at=api_started,
                    )
                return run.result
        finally:
            self._finalize_api_run(effective_tool_executor, agent, should_render_turn_summary)

    def _ensure_api_driver(self, agent, profile, connection):
        """Cria (ou reaproveita) o driver de API do agente.

        Devolve ``(driver, is_first_call)``; None quando a API key configurada
        não está no ambiente (erro já mostrado e registrado).
        """
        signature = self._api_connection_signature(connection)
        cached_signature = self._api_driver_signatures.get(agent)
        if cached_signature is not None and cached_signature != signature:
            self.invalidate_api_driver(agent)
        is_first_call = agent not in self._api_drivers
        if is_first_call:
            provider = str(getattr(connection, "provider", "") or "").strip().lower()
            from quimera.runtime.drivers.cloud import is_cloud_provider
            from quimera.runtime.drivers.factory import create_api_driver

            api_key = "ollama"
            openai_driver_cls = None
            if not is_cloud_provider(provider):
                global OpenAICompatDriver  # noqa: PLW0603 - import tardio no nome do módulo, que os testes substituem
                if OpenAICompatDriver is None:
                    from quimera.runtime.drivers.openai_compat import OpenAICompatDriver as _OpenAICompatDriver

                    OpenAICompatDriver = _OpenAICompatDriver
                openai_driver_cls = OpenAICompatDriver
                api_key_env = connection.api_key_env
                if api_key_env:
                    api_key = self.runtime_secrets.get(api_key_env)
                    if not api_key:
                        self._show_error(
                            f"[erro] variável de ambiente '{api_key_env}' não definida para {agent}"
                        )
                        self._record_run_failure(
                            "spawn_failed",
                            f"variável de ambiente '{api_key_env}' não definida",
                            agent=agent,
                        )
                        return None
            self._api_drivers[agent] = create_api_driver(
                provider,
                model=connection.model,
                base_url=connection.base_url,
                api_key=api_key,
                openai_driver_cls=openai_driver_cls,
                timeout=getattr(connection, "request_timeout", 300.0),
                tool_use_reliability=getattr(profile, "tool_use_reliability", "medium"),
                extra_body=connection.extra_body,
                max_connections=getattr(connection, "max_connections", 4),
                max_model_requests=getattr(connection, "max_model_requests", None),
                context_window=getattr(connection, "context_window", None),
                context_reserve_tokens=getattr(
                    connection,
                    "context_reserve_tokens",
                    None,
                ),
                runtime_secrets=self.runtime_secrets,
            )
            self._api_driver_signatures[agent] = signature
        return self._api_drivers[agent], is_first_call

    def _select_api_tool_executor(self, profile, connection, *, allow_tools):
        """Executor de tools do turno, ou None quando perfil/conexão não usam tools."""
        if (
            allow_tools
            and getattr(profile, "supports_tools", True)
            and getattr(connection, "supports_native_tools", True)
        ):
            return self.tool_executor
        return None

    def _attach_api_tool_executor(self, effective_tool_executor, *, agent, status):
        """Liga preview e spinner ao executor; devolve o escopo de aprovação da thread atual."""
        approval_scope = None
        if effective_tool_executor is not None:
            get_approval_scope = getattr(effective_tool_executor, "get_thread_approval_scope", None)
            if callable(get_approval_scope):
                approval_scope = get_approval_scope()
        if effective_tool_executor is not None:
            # O driver sempre inclui o agente em trusted_context. Manter
            # o callback baseado em metadata evita fixar o executor no
            # último agente OpenAI e contaminar chamadas MCP posteriores.
            self.bind_tool_preview_callback(effective_tool_executor, agent=agent)
        # Injeta callbacks de spinner no executor para que o approval handler
        # possa pausar o Live do Rich antes de input() bloqueante, evitando
        # race condition entre o refresh do spinner e a leitura do stdin.
        if effective_tool_executor is not None and status is not None:
            _live = getattr(status, '_live', None)
            if _live is not None:
                effective_tool_executor.set_spinner_callbacks(
                    suspend_spinner_fn=lambda: _live.stop(),
                    resume_spinner_fn=lambda: _live.start(),
                )
        return approval_scope

    def _record_api_tool_call(self, run, name, arguments, tool_call_id=None) -> None:
        """Registra (ou emite, em quiet) uma chamada de tool feita pelo driver."""
        if run.is_abandoned():
            return
        run.touch_activity()
        activity = self._spy_output_presenter.tool_call_activity(
            name,
            arguments,
            tool_call_id=tool_call_id,
        )
        self._notify_run_activity(run.run_activity_callback, activity)
        if not run.silent and self.visibility == Visibility.QUIET:
            self._spy_output_presenter.emit_tool_call(
                run.agent,
                name,
                arguments,
                tool_call_id=tool_call_id,
            )
        else:
            self._spy_output_presenter.record_tool_call(
                name,
                arguments,
                tool_call_id=tool_call_id,
            )

    def _record_api_tool_result(self, run, tool_result) -> None:
        """Registra e, fora do modo silencioso, emite o resultado de uma tool do driver.

        O início chega ao feed pela preview do executor (fora de quiet) com o
        mesmo ``tool_call_id``; o fim só chega por aqui, em toda visibilidade.
        O ``emit`` registra a telemetria uma vez e aplica a política visual.
        """
        if run.is_abandoned():
            return
        run.touch_activity()
        activity = self._spy_output_presenter.tool_result_activity(tool_result)
        self._notify_run_activity(run.run_activity_callback, activity)
        if not run.silent:
            self._spy_output_presenter.emit_tool_result(run.agent, tool_result)
        else:
            self._spy_output_presenter.record_tool_result(tool_result)
        if self.tool_event_callback is not None:
            self.tool_event_callback(run.agent, result=tool_result)

    def _run_api_driver(self, run) -> None:
        """Corpo da thread do driver: vincula escopo e cancelamento, executa e guarda o desfecho."""
        previous_scope = None
        previous_cancel_event = None
        executor = run.tool_executor
        try:
            if executor is not None:
                bind_approval_scope = getattr(
                    executor,
                    "bind_thread_approval_scope",
                    None,
                )
                if callable(bind_approval_scope):
                    previous_scope = bind_approval_scope(run.approval_scope)
                # Vincula o cancel_event à thread do driver com
                # restauração segura, em vez de gravar num slot global
                # do handler compartilhado (evita corrida entre
                # clients concorrentes usando o mesmo executor).
                bind_cancel_event = getattr(
                    executor,
                    "bind_approval_cancel_event",
                    None,
                )
                if callable(bind_cancel_event):
                    previous_cancel_event = bind_cancel_event(run.cancel_event)

            guarded_on_text_chunk = None
            if run.on_text_chunk is not None:
                def guarded_on_text_chunk(chunk):
                    if run.is_abandoned() or run.cancel_event.is_set():
                        return
                    run.touch_activity()
                    run.on_text_chunk(chunk)

            guarded_on_tool_abort = None
            if self.tool_event_callback is not None:
                def guarded_on_tool_abort(reason):
                    if run.is_abandoned():
                        return
                    self.tool_event_callback(run.agent, loop_abort=True, reason=reason)

            guarded_progress_callback = None
            if run.progress_callback is not None:
                def guarded_progress_callback(message):
                    if run.is_abandoned() or run.cancel_event.is_set():
                        return
                    run.progress_callback(message)

            driver_kwargs: dict[str, Any] = {
                "prompt": run.prompt,
                "tool_executor": executor,
                "agent_name": run.agent,
                "parent_agent": run.from_agent,
                "run_id": run.run_id,
                "quiet": run.quiet,
                "cancel_event": run.cancel_event,
                "on_tool_call": lambda name, arguments, tool_call_id=None: (
                    self._record_api_tool_call(
                        run, name, arguments, tool_call_id=tool_call_id
                    )
                ),
                "on_tool_result": lambda tool_result: self._record_api_tool_result(
                    run, tool_result
                ),
                "on_tool_abort": guarded_on_tool_abort,
                "on_text_chunk": guarded_on_text_chunk,
                "progress_callback": guarded_progress_callback,
                "begin_tool_execution": run.begin_tool_execution,
                "end_tool_execution": run.end_tool_execution,
            }
            if _accepts_keyword(run.driver.run, "on_activity"):
                driver_kwargs["on_activity"] = run.touch_activity
            run.set_result(run.driver.run(**driver_kwargs))
        except Exception as exc:
            run.set_error(exc)
        finally:
            if executor is not None:
                bind_approval_scope = getattr(
                    executor,
                    "bind_thread_approval_scope",
                    None,
                )
                if callable(bind_approval_scope):
                    bind_approval_scope(previous_scope)
                bind_cancel_event = getattr(
                    executor,
                    "bind_approval_cancel_event",
                    None,
                )
                if callable(bind_cancel_event):
                    bind_cancel_event(previous_cancel_event)
            self._unregister_api_run(run.token)

    def _abandon_api_run(self, run, *, reason: str) -> bool:
        """Marca o run como órfão, invalida o driver e libera o token do primário.

        Retorna False (sem alterar o run) quando uma tool começou na janela
        entre a checagem do chamador e a marcação; o chamador deve continuar
        aguardando o fim dessa tool.
        """
        if not run.mark_abandoned():
            return False
        self.invalidate_api_driver(run.agent)
        if not self._can_abandon_cancelled_api_run:
            # Thread órfã do client primário não pode prender has_active_work()
            # indefinidamente; forks preservam o token até o drain terminar.
            self._unregister_api_run(run.token)
        _logger.warning(
            "thread órfã do driver API abandonada agent=%s reason=%s",
            run.agent,
            reason,
        )
        return True

    def _record_api_abandon_failure(
        self,
        run,
        *,
        timeout_kind: str | None,
        max_execution_seconds: float,
        idle_timeout: float | None,
        api_started: float,
    ) -> None:
        if self._cancel_event.is_set() and not run.cancel_event.is_set():
            # O driver pode concluir antes do próximo tick do watcher; nesse
            # caso o cancelamento do client ainda precisa vencer o resultado.
            run.cancel_event.set()

        if timeout_kind == "wall_timeout":
            self._record_run_failure(
                "wall_timeout",
                f"wall-clock timeout após {max_execution_seconds:g}s em driver API",
                agent=run.agent,
                started_at=api_started,
            )
        elif timeout_kind == "idle_timeout":
            seconds = idle_timeout if idle_timeout is not None else 0.0
            self._record_run_failure(
                "idle_timeout",
                f"idle timeout após {seconds:g}s sem atividade em driver API",
                agent=run.agent,
                started_at=api_started,
            )
        else:
            self._record_run_failure(
                "cancelled",
                "execução cancelada",
                agent=run.agent,
                started_at=api_started,
            )

    def _wait_for_api_driver(self, thread, run, *, connection, api_started) -> bool:
        """Acompanha a thread do driver com liveness real, cancelamento e timeout.

        Devolve False quando a execução foi abandonada (cancelada sem tool em
        curso) ou expirou; nesses casos a falha já foi registrada.
        """
        executor = run.tool_executor
        max_execution_seconds = self._effective_max_execution_seconds()
        configured_idle = self.idle_timeout
        idle_timeout = (
            float(configured_idle)
            if (
                isinstance(configured_idle, (int, float))
                and not isinstance(configured_idle, bool)
                and configured_idle > 0
            )
            else None
        )
        grace_seconds = self.api_cancel_grace_seconds
        _api_start = time.time()
        cancellation_announced = False
        timeout_kind: str | None = None
        abandon_deadline: float | None = None
        poll_interval = 0.25
        if idle_timeout is not None:
            poll_interval = min(poll_interval, max(0.01, idle_timeout / 2.0))

        def _record_abandon_failure() -> None:
            self._record_api_abandon_failure(
                run,
                timeout_kind=timeout_kind,
                max_execution_seconds=max_execution_seconds,
                idle_timeout=idle_timeout,
                api_started=api_started,
            )

        while thread.is_alive():
            if executor is not None:
                process_input = getattr(
                    executor,
                    "process_pending_input_once",
                    None,
                )
                if callable(process_input) and process_input():
                    continue
            if self._cancel_event.is_set() and not run.cancel_event.is_set():
                run.cancel_event.set()
            if run.cancel_event.is_set():
                now = time.monotonic()
                if timeout_kind is None:
                    self._user_cancelled = True
                    if not cancellation_announced:
                        self._show_cancelled_once()
                        cancellation_announced = True
                if not run.has_active_tool_execution():
                    if self._can_abandon_cancelled_api_run:
                        if thread.is_alive():
                            if self._abandon_api_run(
                                run,
                                reason=timeout_kind or "cancelled",
                            ):
                                _record_abandon_failure()
                                return False
                            abandon_deadline = None
                    else:
                        if abandon_deadline is None:
                            abandon_deadline = now + grace_seconds
                        if now >= abandon_deadline and thread.is_alive():
                            if self._abandon_api_run(
                                run,
                                reason=timeout_kind or "cancelled",
                            ):
                                _record_abandon_failure()
                                return False
                            abandon_deadline = None
                else:
                    abandon_deadline = None
                if thread.is_alive():
                    wait_slice = 0.1
                    if abandon_deadline is not None:
                        remaining = abandon_deadline - time.monotonic()
                        wait_slice = max(0.01, min(wait_slice, remaining))
                    thread.join(timeout=wait_slice)
                continue

            time.sleep(poll_interval)
            _api_elapsed = time.time() - _api_start
            if run.progress_callback:
                run.progress_callback(
                    f"aguardando resposta da API ({connection.model})... {int(_api_elapsed)}s"
                )

            if (
                thread.is_alive()
                and _api_elapsed > max_execution_seconds
                and timeout_kind is None
            ):
                timeout_kind = "wall_timeout"
                run.cancel_event.set()
                self._show_error(
                    "[erro] wall-clock timeout after "
                    f"{max_execution_seconds:g}s em driver API"
                )
                # O timeout do transporte limita o encerramento cooperativo;
                # sem tool ativa, a política de órfão libera a rodada após o grace.
                continue

            if (
                thread.is_alive()
                and idle_timeout is not None
                and timeout_kind is None
                and not run.has_active_tool_execution()
            ):
                pause_idle = False
                try:
                    pause_callback = self.pause_idle_if
                    if callable(pause_callback):
                        pause_idle = bool(pause_callback())
                except Exception:
                    _logger.exception("pause_idle_if callback failed")
                if pause_idle:
                    run.touch_activity()
                elif time.monotonic() - run.last_activity() > idle_timeout:
                    timeout_kind = "idle_timeout"
                    run.cancel_event.set()
                    self._show_error(
                        "[erro] idle timeout after "
                        f"{idle_timeout:g}s sem atividade em driver API"
                    )
                    continue

        if timeout_kind == "wall_timeout":
            self._record_run_failure(
                "wall_timeout",
                f"wall-clock timeout após {max_execution_seconds:g}s em driver API",
                agent=run.agent,
                started_at=api_started,
            )
            return False
        if timeout_kind == "idle_timeout":
            seconds = idle_timeout if idle_timeout is not None else 0.0
            self._record_run_failure(
                "idle_timeout",
                f"idle timeout após {seconds:g}s sem atividade em driver API",
                agent=run.agent,
                started_at=api_started,
            )
            return False
        return True

    def _handle_api_driver_error(self, error, *, agent, profile, connection, api_started):
        """Traduz a exceção do driver em erro visível e recibo; erro fatal propaga."""
        if isinstance(error, _TransientAPIError):
            if error.rate_limited:
                self.rate_limit_detected = True
                self.rate_limit_retry_after = error.retry_after
                if self.rate_limit_detected_at is None:
                    self.rate_limit_detected_at = time.time()
            _cmd = getattr(profile, "cmd", None)
            _name = (
                (_cmd[0] if isinstance(_cmd, (list, tuple)) and _cmd else None)
                or connection.model or "driver"
            )
            user_message = getattr(error, "user_message", None) or (
                "Falha temporária ao comunicar com o provedor."
            )
            self._show_error(f"[erro] {_name}: {user_message}")
            self._record_run_failure(
                "rate_limited" if error.rate_limited else "api_error",
                user_message,
                agent=agent, command=_name, started_at=api_started,
                retry_after=error.retry_after if error.rate_limited else None,
            )
            return None
        if isinstance(error, (_FatalAPIError, _APIExecutionError)):
            # A camada de dispatch é a única responsável por exibir
            # erros não-retryable, evitando mensagens duplicadas.
            # O recibo fica registrado aqui porque o dispatch
            # converte o fatal em None após desistir dos retries.
            self._record_run_failure(
                "api_fatal",
                getattr(error, "user_message", None) or str(error),
                agent=agent, started_at=api_started,
            )
            raise error
        if _is_rate_limit_signal(str(error)):
            self.rate_limit_detected = True
            if self.rate_limit_detected_at is None:
                self.rate_limit_detected_at = time.time()
        _cmd = getattr(profile, "cmd", None)
        _name = (
            (_cmd[0] if isinstance(_cmd, (list, tuple)) and _cmd else None)
            or connection.model or "driver"
        )
        _logger.exception(
            "driver API falhou agent=%s model=%s",
            agent,
            connection.model,
            exc_info=error,
        )
        self._show_error(
            f"[erro] {_name}: falha inesperada na comunicação com o provedor."
        )
        self._record_run_failure(
            "api_error", str(error),
            agent=agent, command=_name, started_at=api_started,
        )
        return None

    def _finalize_api_run(self, effective_tool_executor, agent, should_render_turn_summary) -> None:
        """Solta o spinner do executor, fecha o turno do presenter e libera o client."""
        if effective_tool_executor is not None:
            # Limpa callbacks de spinner para não manter referência a Live encerrado
            clear_spinner = getattr(effective_tool_executor, "set_spinner_callbacks", None)
            if callable(clear_spinner):
                clear_spinner(None, None)
        detail = self._spy_output_presenter.build_turn_detail()
        if detail.get("tools"):
            self.last_spy_turn_detail = self._spy_output_presenter.finalize_turn(
                agent,
                render_summary=False,
            )
            self._pending_summary_render = (
                agent,
                self.last_spy_turn_detail,
                should_render_turn_summary,
            )
        else:
            self.last_spy_turn_detail = detail
        self._spy_output_presenter.reset()
        self._agent_running = False
        self._running_agent = None
        self._stop_esc_monitor()

    def flush_pending_summary(self) -> None:
        """Renderiza o resumo de turno pendente; deve ser chamado após fechar o stream."""
        pending = self._pending_summary_render
        self._pending_summary_render = None
        if pending is None:
            return
        agent, detail, should_render = pending
        if should_render:
            self._spy_output_presenter._render_turn_summary(agent, detail)

    def close(self) -> None:
        """Encerra o cliente, liberando processos pré-aquecidos pendentes."""
        self.invalidate_api_driver()
        self._warm_pool.shutdown()

    # ------------------------------------------------------------------
    # Métricas
    # ------------------------------------------------------------------

    def log_prompt_metrics(
            self, agent, metrics, session_id=None,
            round_index=0, session_call_index=0,
            history_window=12, protocol_mode="standard",
    ):
        """Persiste métricas do prompt em JSONL quando metrics_file estiver configurado."""
        largest_block = max(
            (
                ("rules", metrics.get("rules_chars", 0)),
                ("session_state", metrics.get("session_state_chars", 0)),
                ("persistent", metrics.get("persistent_chars", 0)),
                ("history", metrics.get("history_chars", 0)),
                ("delegation", metrics.get("delegation_chars", 0)),
            ),
            key=lambda item: item[1],
        )
        if self.metrics_file:
            record = {
                "session_id": session_id,
                "round_index": round_index,
                "session_call_index": session_call_index,
                "agent": agent,
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "history_window": history_window,
                "protocol_mode": protocol_mode,
                "largest_block": largest_block[0],
                **metrics,
            }
            with self._metrics_lock:
                with open(self.metrics_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
