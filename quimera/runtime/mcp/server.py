"""MCPServer: servidor MCP sobre stdio que expõe ferramentas do ToolExecutor.

Implementa o protocolo MCP (Model Context Protocol) versão 2025-11-25
via JSON-RPC 2.0 sobre stdio. Sem dependências externas.

Uso como módulo standalone:
    python -m quimera.runtime.mcp

Uso programático:
    executor = ToolExecutor(config, approval_handler)
    server = MCPServer(executor)
    server.serve()
"""
from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import json
import logging
import os
import select
import socket
import sys
import threading
import time
import uuid
from collections.abc import Iterable
from pathlib import Path

from ...agent_identity import normalize_agent_name
from typing import IO, Any, Protocol

from quimera.domain.agent_run_events import AgentRunEvent, coerce_agent_run_sink
from quimera.domain.agent_run_scope import AgentRunScope, bind_agent_run_scope
from quimera.runtime.approval import ApprovalManager, TrustedToolExecutionContext
from quimera.runtime.config import (
    DEFAULT_DELEGATE_TIMEOUT_SECONDS,
    ToolRuntimeConfig,
)
from quimera.runtime.executor import ToolExecutor
from quimera.runtime.models import ToolCall
from quimera.runtime.tool_metadata import ToolRisk, get_tool_metadata
from quimera.runtime.tool_deferral import (
    DEFERRAL_OVERRIDE_STATE_KEY,
    DEFERRAL_STATE_KEY,
    TOOL_SEARCH_TOOL_NAME,
    build_exposed_schemas,
    is_mcp_tool_deferral_enabled,
)
from quimera.runtime.drivers.tool_schemas import resolve_tool_schemas
from quimera.version import __version__
from quimera.workspace import Workspace
from quimera.session_paths import SessionPaths

_logger = logging.getLogger(__name__)


class _WritableOutput(Protocol):
    """Saída textual mínima usada pelo transporte MCP."""

    def write(self, data: str) -> int: ...

    def flush(self) -> None: ...


def _openai_schema_to_mcp(schema: dict) -> dict:
    """Converte schema OpenAI (type/function) para formato MCP (tools/list).
    
    Inclui outputSchema (spec 2025-06-18) quando presente no schema original.
    """
    fn = schema.get("function", {})
    tool = {
        "name": fn.get("name", ""),
        "description": fn.get("description", ""),
        "inputSchema": fn.get("parameters", {"type": "object", "properties": {}}),
    }
    output_schema = fn.get("output_schema")
    if output_schema is not None:
        tool["outputSchema"] = output_schema
    metadata = get_tool_metadata(str(fn.get("name") or ""))
    if metadata is not None:
        # MCP ToolAnnotations são hints para clientes; enforcement continua
        # exclusivamente em ToolPolicy/ApprovalManager no servidor.
        tool["annotations"] = {
            "readOnlyHint": not metadata.mutates,
            "destructiveHint": bool(
                metadata.mutates
                and metadata.risk in {
                    ToolRisk.WRITE,
                    ToolRisk.SHELL,
                    ToolRisk.DESTRUCTIVE,
                    ToolRisk.DELEGATION,
                }
            ),
            "openWorldHint": bool(
                metadata.risk in {ToolRisk.NETWORK, ToolRisk.DELEGATION, ToolRisk.SHELL}
                or str(fn.get("name") or "") in {
                    "start_browser",
                    "get_browser_status",
                    "close_browser",
                    "navigate_browser",
                    "get_page_snapshot",
                    "click_element",
                    "type_text",
                    "press_key",
                    "control_mouse",
                    "wait_for_condition",
                    "evaluate_javascript",
                    "capture_page_screenshot",
                    "read_console_logs",
                    "read_network_requests",
                    "fetch_git_remote",
                    "push_git_commits",
                }
            ),
        }
    return tool


def _proxy_stdio_to_socket(
    path: str,
    *,
    token: str | None = None,
    agent_name: str | None = None,
    parent_agent: str | None = None,
    stdin: IO | None = None,
    stdout: IO | None = None,
) -> None:
    """Faz bridge entre stdio e um servidor MCP em socket Unix.

    Se *token* for fornecido, envia a linha de autenticação antes de repassar
    stdin/stdout, conforme o protocolo de auth do MCPServer.
    """
    inp = stdin or sys.stdin
    out = stdout or sys.stdout

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(path)
    with sock:
        sock_in = sock.makefile("r", encoding="utf-8", errors="replace")
        sock_out = sock.makefile("w", encoding="utf-8")

        normalized_token = (token or "").strip() or None
        if normalized_token:
            auth_payload = {"quimera_auth_token": normalized_token}
            disabled_tools = (os.environ.get("QUIMERA_MCP_DISABLED_TOOLS") or "").strip()
            if disabled_tools:
                auth_payload["quimera_disabled_tools"] = disabled_tools
            approval_scope = (os.environ.get("QUIMERA_MCP_APPROVAL_SCOPE") or "").strip()
            if approval_scope:
                auth_payload["quimera_approval_scope"] = approval_scope
            run_id = (os.environ.get("QUIMERA_MCP_RUN_ID") or "").strip()
            if run_id:
                auth_payload["quimera_run_id"] = run_id
            client_id = (os.environ.get("QUIMERA_MCP_CLIENT_ID") or "").strip()
            if client_id:
                auth_payload["quimera_client_id"] = client_id
            tool_deferral = (os.environ.get("QUIMERA_MCP_TOOL_DEFERRAL") or "").strip()
            if tool_deferral:
                auth_payload[DEFERRAL_OVERRIDE_STATE_KEY] = tool_deferral
            resolved_agent_name = (
                str(agent_name or "").strip()
                or (os.environ.get("QUIMERA_MCP_AGENT_NAME") or "").strip()
            )
            if resolved_agent_name:
                auth_payload["quimera_agent_name"] = resolved_agent_name
            parent_agent_name = (
                str(parent_agent or "").strip()
                or (os.environ.get("QUIMERA_MCP_PARENT_AGENT") or "").strip()
            )
            if parent_agent_name:
                auth_payload["quimera_parent_agent"] = parent_agent_name
            auth_line = json.dumps(auth_payload) + "\n"
            sock_out.write(auth_line)
            sock_out.flush()

        def _pump_stdin_to_socket() -> None:
            try:
                for raw in inp:
                    sock_out.write(raw)
                    sock_out.flush()
            finally:
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        writer_thread = threading.Thread(target=_pump_stdin_to_socket, daemon=True)
        writer_thread.start()

        try:
            for raw in sock_in:
                out.write(raw)
                out.flush()
        finally:
            writer_thread.join(timeout=0.2)


class MCPServer:
    """Servidor MCP sobre stdio que expõe as ferramentas do ToolExecutor.

    Suporta os métodos obrigatórios do protocolo:
      - initialize
      - initialized (notificação, sem resposta)
      - tools/list
      - tools/call
      - ping
    """

    PROTOCOL_VERSION = "2025-11-25"
    SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
    SERVER_NAME = "quimera"
    SERVER_VERSION = __version__
    #: Margem extra, após o deadline da última pendência, antes de forçar timeout no shutdown.
    _DRAIN_GRACE_SECONDS: float = 5.0
    #: Shutdown global só aguarda esta janela por cancelamento cooperativo.
    _SHUTDOWN_WAIT_SECONDS: float = 2.0

    def __init__(
        self,
        tool_executor,
        *,
        auth_token: str | None = None,
        allowed_tools: Iterable[str] | None = None,
        agent_run_sink: Any = None,
    ) -> None:
        """Inicializa uma instância de MCPServer.

        Args:
            tool_executor: Executor de ferramentas a expor via MCP.
            auth_token: Token de autenticação por sessão. Quando definido, toda
                conexão via socket Unix deve enviar uma linha JSON de autenticação
                antes de qualquer mensagem MCP.
            allowed_tools: Allowlist opcional de ferramentas expostas via MCP.
                Quando definido, ``tools/list`` filtra schemas e ``tools/call``
                rejeita nomes fora da lista.
        """
        self._executor = tool_executor
        self._write_lock = threading.Lock()
        normalized = (auth_token or "").strip()
        self._auth_token: str | None = normalized or None
        self._allowed_tools = self._normalize_allowed_tools(allowed_tools)
        self._agent_run_sink = coerce_agent_run_sink(agent_run_sink)
        self._cancel_events: dict[Any, threading.Event] = {}
        self._cancel_lock = threading.Lock()
        self._pending_calls: list[dict] = []
        self._pending_lock = threading.Lock()
        self._progress_seq = 0
        self._progress_seq_lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        # O pool é compartilhado por todos os agentes da sessão e tem limite
        # próprio; ``max_parallel_tool_calls`` dimensiona só o lote nativo de
        # um turno e não interfere aqui.
        config = tool_executor.config
        self._thread_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=config.mcp_tool_pool_workers,
            thread_name_prefix="mcp-tool",
        )
        # Uma delegate síncrona espera o agente filho, que por sua vez chama
        # tools neste mesmo servidor. Se ela ocupar o pool geral, limite 1 (ou
        # N delegates com limite N) deixa as tools filhas presas atrás dos pais.
        # O pool separado preserva o limite das tools e deixa o runtime de
        # agentes aplicar seu próprio controle de concorrência/delegação.
        self._delegation_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(
                config.mcp_tool_pool_workers,
                config.delegation_budget_per_run,
            ),
            thread_name_prefix="mcp-delegate",
        )
        self._resource_subscriptions: set[str] = set()

    @staticmethod
    def _trusted_agent_run_scope(state: dict) -> AgentRunScope | None:
        """Execução do agente CLI dona da conexão MCP local, quando autenticada.

        A tool roda numa thread do servidor, fora do contexto da execução que
        a pediu. O ``trusted_run_id`` só entra no estado pelo prelude
        autenticado do socket (``QUIMERA_MCP_RUN_ID``); como escopo, preview,
        pergunta e aprovação da tool vão para o cartão dessa execução, e não
        para o de outra execução simultânea do mesmo agente. O renderer só o
        usa se conhecer a execução.
        """
        if state.get("transport") == "http_mcp":
            return None
        agent_name = str(state.get("agent_name") or "").strip()
        run_id = str(state.get("trusted_run_id") or "").strip()
        if not agent_name or not run_id:
            return None
        return AgentRunScope(agent=agent_name, run_id=run_id)

    @staticmethod
    def _visual_transport(context: TrustedToolExecutionContext | None) -> str:
        transport = str(getattr(context, "transport", "") or "").strip()
        return "mcp_http" if transport == "http_mcp" else (transport or "mcp_stdio")

    @staticmethod
    def _visual_agent(context: TrustedToolExecutionContext | None) -> str:
        agent = str(getattr(context, "agent_name", "") or "").strip()
        if agent:
            return agent
        return "mcp-http" if getattr(context, "server_origin", "") == "mcp_http" else "mcp-stdio"

    def _emit_tool_run_event(
        self,
        kind: str,
        context: TrustedToolExecutionContext | None,
        tool_name: str,
        *,
        msg_id: Any = None,
        arg_keys: list[str] | None = None,
        duration_ms: int | None = None,
        ok: bool | None = None,
        error: str = "",
    ) -> None:
        if self._visual_transport(context) != "mcp_http":
            return
        run_id = str(getattr(context, "run_id", "") or "").strip()
        if not run_id:
            return
        transport = self._visual_transport(context)
        metadata: dict[str, Any] = {
            "run_id": run_id,
            "parent_run_id": str(getattr(context, "parent_run_id", "") or ""),
            "transport": transport,
            "tool_name": tool_name,
            "msg_id": msg_id,
            "arg_keys": list(arg_keys or []),
            "session_id": getattr(context, "session_id", None),
            "client_name": getattr(context, "client_name", None),
            "client_version": getattr(context, "client_version", None),
            "http_profile": getattr(context, "http_profile", None),
        }
        if duration_ms is not None:
            metadata["duration_ms"] = duration_ms
        if ok is not None:
            metadata["ok"] = ok
        if error:
            metadata["error"] = error
        status = "running"
        if kind == "tool_finished":
            status = "finished" if ok is not False else "failed"
        elif kind == "tool_failed":
            status = "failed"
        elif kind == "tool_cancelled":
            status = "cancelled"
        self._agent_run_sink.emit(
            AgentRunEvent(
                kind,
                self._visual_agent(context),
                text=tool_name,
                metadata=metadata,
                run_id=run_id,
                parent_run_id=metadata["parent_run_id"],
                transport=transport,
                status=status,
            )
        )

    @staticmethod
    def _normalize_allowed_tools(
        allowed_tools: Iterable[str] | None,
    ) -> frozenset[str] | None:
        if allowed_tools is None:
            return None
        normalized = frozenset(
            str(name).strip() for name in allowed_tools if str(name).strip()
        )
        return normalized or frozenset()

    @property
    def allowed_tools(self) -> frozenset[str] | None:
        """Ferramentas permitidas via MCP; ``None`` significa sem filtro."""
        return self._allowed_tools

    @property
    def has_pending_calls(self) -> bool:
        """Indica se há tools/call ainda em execução neste servidor MCP."""
        with self._pending_lock:
            return bool(self._pending_calls)

    def has_pending_calls_for(self, client_id: str | None) -> bool:
        """Indica se o ``client_id`` informado tem tools/call em execução."""
        normalized = str(client_id or "").strip()
        if not normalized:
            return False
        with self._pending_lock:
            return any(
                str(call.get("client_id") or "").strip() == normalized
                for call in self._pending_calls
            )

    def set_allowed_tools(self, allowed_tools: Iterable[str] | None) -> None:
        """Atualiza a allowlist de ferramentas expostas por este servidor MCP."""
        self._allowed_tools = self._normalize_allowed_tools(allowed_tools)

    def is_tool_allowed(self, tool_name: str) -> bool:
        return self._allowed_tools is None or tool_name in self._allowed_tools

    def shutdown(self) -> None:
        """Cancela pendências e encerra o pool sem bloquear em tool defeituosa.

        Futures já em execução não podem ser interrompidos à força por
        ``ThreadPoolExecutor``. Por isso o servidor primeiro sinaliza todos os
        ``cancel_event`` confiáveis, dá uma janela curta para cooperação e então
        libera o pool com ``wait=False``. Pendências são removidas antes da
        espera para impedir flush/progress tardio em conexões encerradas.
        """
        with self._shutdown_lock:
            if self._shutdown_event.is_set():
                return
            self._shutdown_event.set()
            self._stop_background_flush()

            with self._pending_lock:
                pending = list(self._pending_calls)
                self._pending_calls.clear()

            futures: list[concurrent.futures.Future] = []
            for call in pending:
                cancel_event = call.get("cancel_event")
                if cancel_event is not None:
                    cancel_event.set()
                future = call.get("future")
                if future is not None:
                    future.cancel()
                    futures.append(future)

            with self._cancel_lock:
                for event in self._cancel_events.values():
                    event.set()
                self._cancel_events.clear()

            if futures:
                concurrent.futures.wait(
                    futures,
                    timeout=self._SHUTDOWN_WAIT_SECONDS,
                )

            self._thread_pool.shutdown(wait=False, cancel_futures=True)
            self._delegation_pool.shutdown(wait=False, cancel_futures=True)
    # ------------------------------------------------------------------
    # I/O
    # ------------------------------------------------------------------

    def _write(self, obj: dict | list, out: _WritableOutput) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            out.write(line)
            out.flush()

    # ------------------------------------------------------------------
    # Despacho de métodos
    # ------------------------------------------------------------------

    def _handle(
        self,
        msg: dict,
        out: _WritableOutput,
        blocking: bool = False,
        used_ids: collections.OrderedDict[Any, None] | None = None,
        state: dict | None = None,
        batch_token: object | None = None,
    ) -> dict | None:
        validation_error = self._validate_jsonrpc_message(msg)
        msg_id = msg.get("id") if isinstance(msg, dict) else None
        if validation_error is not None:
            return self._err(msg_id, -32600, validation_error)

        method = msg.get("method", "")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if msg_id is not None and used_ids is not None:
            if msg_id in used_ids:
                return self._err(msg_id, -32600, "Duplicate request ID")
            used_ids[msg_id] = None
            if len(used_ids) > 10_000:
                used_ids.popitem(last=False)

        if method == "initialize":
            return self._handle_initialize(msg_id, params, state)

        if method == "notifications/initialized":
            if state is not None:
                state["initialized"] = True
            return None

        if method == "notifications/cancelled":
            self._handle_cancelled(params, out)
            return None

        if method == "ping":
            return self._ok(msg_id, {})

        if state is not None and state.get("strict_lifecycle") and not state.get("initialize_seen"):
            return self._err(msg_id, -32002, "Server not initialized")

        if method == "tools/list":
            return self._handle_tools_list(msg_id, params, state=state)

        if method == "tools/call":
            return self._handle_tools_call(
                msg_id,
                params,
                out=out,
                blocking=blocking,
                batch_token=batch_token,
            )

        if method == "resources/list":
            return self._handle_resources_list(msg_id, params)
        if method == "resources/read":
            return self._handle_resources_read(msg_id, params)
        if method == "resources/templates/list":
            return self._handle_resource_templates_list(msg_id, params)
        if method == "resources/subscribe":
            return self._handle_resources_subscribe(msg_id, params)
        if method == "resources/unsubscribe":
            return self._handle_resources_unsubscribe(msg_id, params)
        if method == "prompts/list":
            return self._handle_prompts_list(msg_id, params)
        if method == "prompts/get":
            return self._handle_prompts_get(msg_id, params)
        if method == "completion/complete":
            return self._handle_completion_complete(msg_id, params)

        if method == "logging/setLevel":
            return self._handle_logging_set_level(msg_id, params)

        if msg_id is not None:
            return self._err(msg_id, -32601, f"Method not found: {method}")
        return None


    def _validate_jsonrpc_message(self, msg: dict) -> str | None:
        if not isinstance(msg, dict):
            return "Invalid Request"
        if msg.get("jsonrpc") != "2.0":
            return "Invalid Request: jsonrpc must be '2.0'"
        if "method" not in msg or not isinstance(msg.get("method"), str):
            return "Invalid Request: method is required"
        if "id" in msg:
            msg_id = msg.get("id")
            if msg_id is None or isinstance(msg_id, bool) or not isinstance(msg_id, (str, int)):
                return "Invalid Request: id must be a string or integer"
        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            return "Invalid Request: params must be an object"
        return None

    def _handle_initialize(self, msg_id: Any, params: dict, state: dict | None) -> dict:
        selected = self.PROTOCOL_VERSION
        if state is not None:
            state["initialize_seen"] = True
            state["protocol_version"] = selected
            state["client_capabilities"] = params.get("capabilities") or {}
            state["client_info"] = params.get("clientInfo") or {}
        return self._ok(msg_id, {
            "protocolVersion": selected,
            "serverInfo": {
                "name": self.SERVER_NAME,
                "title": "Quimera MCP Server",
                "version": self.SERVER_VERSION,
                "description": "Quimera runtime tools, resources and prompts",
            },
            "instructions": "Use Quimera tools for workspace-safe inspection, execution and cross-agent delegation.",
            "capabilities": {
                "tools": {"listChanged": True},
                "resources": {"subscribe": True, "listChanged": True},
                "prompts": {"listChanged": True},
                "completions": {},
                "logging": {},
            },
        })

    def _handle_logging_set_level(self, msg_id: Any, params: dict) -> dict:
        level = str(params.get("level", "info")).upper()
        valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if level not in valid:
            return self._err(msg_id, -32602, f"Invalid logging level: {level.lower()}")
        logging.getLogger().setLevel(getattr(logging, level))
        _logger.info("MCP log level set to %s via logging/setLevel", level)
        return self._ok(msg_id, {})

    def _workspace_root(self) -> Path:
        config = getattr(self._executor, "config", None)
        workspace = getattr(config, "workspace", None)
        if workspace is None:
            raise RuntimeError("MCP server sem Workspace configurado")
        return workspace.cwd

    def _resource_entries(self) -> list[dict]:
        root = self._workspace_root()
        entries = [
            {"uri": "quimera://workspace", "name": "workspace", "title": "Quimera Workspace", "description": str(root), "mimeType": "text/plain"},
            {"uri": "quimera://prompts/chat", "name": "chat-prompt", "title": "Chat Prompt Template", "description": "Base chat prompt used by Quimera", "mimeType": "text/markdown"},
            {"uri": "quimera://prompts/task", "name": "task-prompt", "title": "Task Prompt Template", "description": "Prompt used for explicit /task execution", "mimeType": "text/markdown"},
            {"uri": "quimera://prompts/reviewer", "name": "task-reviewer-prompt", "title": "Task Reviewer Prompt Template", "description": "Prompt used for cross-agent task review", "mimeType": "text/markdown"},
            {"uri": "quimera://prompts/delegation", "name": "delegation-prompt", "title": "Delegation Prompt Template", "description": "Prompt used when an agent delegates to another agent", "mimeType": "text/markdown"},
        ]
        for rel in ("README.md", "AGENTS.md", "ARCHITECTURE.md"):
            path = root / rel
            if path.exists():
                entries.append({"uri": path.as_uri(), "name": rel, "title": rel, "description": f"Workspace file {rel}", "mimeType": "text/markdown"})
        return entries

    def _paginate(self, items: list, params: dict, key: str, page_size: int = 100) -> dict:
        cursor = params.get("cursor")
        page = 0
        if isinstance(cursor, str):
            try:
                decoded = base64.urlsafe_b64decode(cursor.encode()).decode()
                page = int(decoded.split(":", 1)[1])
            except (ValueError, IndexError, TypeError):
                return {"__error__": "Invalid cursor"}
        start = page * page_size
        end = start + page_size
        result: dict[str, object] = {key: items[start:end]}
        if end < len(items):
            result["nextCursor"] = base64.urlsafe_b64encode(f"page:{page + 1}".encode()).decode()
        return result

    def _handle_resources_list(self, msg_id: Any, params: dict) -> dict:
        result = self._paginate(self._resource_entries(), params, "resources")
        if "__error__" in result:
            return self._err(msg_id, -32602, result["__error__"])
        return self._ok(msg_id, result)

    def _handle_resource_templates_list(self, msg_id: Any, params: dict) -> dict:
        templates = [{
            "uriTemplate": "file:///{path}",
            "name": "workspace-file",
            "title": "Workspace file",
            "description": "Read a file under the Quimera workspace by relative path",
            "mimeType": "text/plain",
        }]
        result = self._paginate(templates, params, "resourceTemplates")
        if "__error__" in result:
            return self._err(msg_id, -32602, result["__error__"])
        return self._ok(msg_id, result)

    def _read_prompt_resource(self, name: str) -> str | None:
        root = Path(__file__).resolve().parents[2]
        mapping = {
            "chat": root / "prompt.md",
            "task": root / "task_prompt.md",
            "reviewer": root / "task_reviewer_prompt.md",
            "delegation": root / "delegate_prompt.md",
        }
        path = mapping.get(name)
        if path and path.exists():
            return path.read_text(encoding="utf-8")
        return None

    def _handle_resources_read(self, msg_id: Any, params: dict) -> dict:
        text: str | None
        uri = str(params.get("uri") or "")
        if not uri:
            return self._err(msg_id, -32602, "resources/read: 'uri' is required")
        if uri == "quimera://workspace":
            text = str(self._workspace_root())
            return self._ok(msg_id, {"contents": [{"uri": uri, "mimeType": "text/plain", "text": text}]})
        if uri.startswith("quimera://prompts/"):
            text = self._read_prompt_resource(uri.rsplit("/", 1)[-1])
            if text is None:
                return self._err(msg_id, -32602, f"Unknown resource: {uri}")
            return self._ok(msg_id, {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": text}]})
        if uri.startswith("file://"):
            try:
                path = Path(uri.removeprefix("file://")).resolve()
                path.relative_to(self._workspace_root())
                if not path.is_file():
                    return self._err(msg_id, -32602, f"Resource is not a file: {uri}")
                if not path.exists():
                    return self._err(msg_id, -32602, f"Resource not found: {uri}")
                text = path.read_text(encoding="utf-8")
            except ValueError:
                return self._err(msg_id, -32602, f"Path outside workspace root: {uri}")
            except Exception as exc:
                return self._err(msg_id, -32602, f"Cannot read resource: {exc}")
            return self._ok(msg_id, {"contents": [{"uri": uri, "mimeType": "text/plain", "text": text}]})
        return self._err(msg_id, -32602, f"Unknown resource: {uri}")

    def _handle_resources_subscribe(self, msg_id: Any, params: dict) -> dict:
        uri = str(params.get("uri") or "")
        if not uri:
            return self._err(msg_id, -32602, "resources/subscribe: 'uri' is required")
        self._resource_subscriptions.add(uri)
        return self._ok(msg_id, {})

    def _handle_resources_unsubscribe(self, msg_id: Any, params: dict) -> dict:
        uri = str(params.get("uri") or "")
        if not uri:
            return self._err(msg_id, -32602, "resources/unsubscribe: 'uri' is required")
        self._resource_subscriptions.discard(uri)
        return self._ok(msg_id, {})

    def _prompt_entries(self) -> list[dict]:
        return [
            {"name": "quimera-chat", "title": "Quimera chat", "description": "Base prompt for a normal Quimera chat turn", "arguments": [{"name": "message", "description": "User message to append", "required": False}]},
            {"name": "quimera-task", "title": "Quimera task", "description": "Prompt for explicit /task execution", "arguments": [{"name": "task", "description": "Task description", "required": True}, {"name": "context", "description": "Optional context", "required": False}]},
            {"name": "quimera-review", "title": "Quimera review", "description": "Prompt for reviewing another agent result", "arguments": [{"name": "task", "description": "Original task", "required": True}, {"name": "result", "description": "Candidate result", "required": True}]},
        ]

    def _handle_prompts_list(self, msg_id: Any, params: dict) -> dict:
        result = self._paginate(self._prompt_entries(), params, "prompts")
        if "__error__" in result:
            return self._err(msg_id, -32602, result["__error__"])
        return self._ok(msg_id, result)

    def _handle_prompts_get(self, msg_id: Any, params: dict) -> dict:
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return self._err(msg_id, -32602, "prompts/get: 'arguments' must be an object")
        mapping = {"quimera-chat": "chat", "quimera-task": "task", "quimera-review": "reviewer"}
        key = mapping.get(name)
        if key is None:
            return self._err(msg_id, -32602, f"Unknown prompt: {name}")
        if name in {"quimera-task", "quimera-review"} and not args.get("task"):
            return self._err(msg_id, -32602, "Missing required argument: task")
        if name == "quimera-review" and not args.get("result"):
            return self._err(msg_id, -32602, "Missing required argument: result")
        template = self._read_prompt_resource(key) or ""
        suffix = "\n\n" + "\n".join(f"{k}: {v}" for k, v in args.items() if v) if args else ""
        return self._ok(msg_id, {
            "description": next(p["description"] for p in self._prompt_entries() if p["name"] == name),
            "messages": [{"role": "user", "content": {"type": "text", "text": template + suffix}}],
        })

    def _handle_completion_complete(self, msg_id: Any, params: dict) -> dict:
        ref = params.get("ref") or {}
        argument = params.get("argument") or {}
        if not isinstance(ref, dict) or not isinstance(argument, dict):
            return self._err(msg_id, -32602, "completion/complete: invalid params")
        value = str(argument.get("value") or "").lower()
        candidates: list[str]
        if ref.get("type") == "ref/prompt":
            candidates = [p["name"] for p in self._prompt_entries()] + ["message", "task", "context", "result"]
        elif ref.get("type") == "ref/resource":
            candidates = [r["uri"] for r in self._resource_entries()] + ["README.md", "AGENTS.md", "ARCHITECTURE.md"]
        else:
            return self._err(msg_id, -32602, "completion/complete: unsupported ref type")
        values = [c for c in candidates if value in c.lower()][:100]
        return self._ok(msg_id, {"completion": {"values": values, "total": len(values), "hasMore": False}})

    @staticmethod
    def _request_key(out: _WritableOutput, msg_id: Any) -> tuple[int, Any]:
        """Identifica request JSON-RPC dentro da conexão que originou o ID."""
        return id(out), msg_id

    def _handle_cancelled(
        self,
        params: dict,
        out: _WritableOutput | None = None,
    ) -> None:
        cancel_id = params.get("requestId")
        if cancel_id is None:
            return
        request_key = self._request_key(out, cancel_id) if out is not None else cancel_id
        with self._cancel_lock:
            event = self._cancel_events.pop(request_key, None)
        if event is not None:
            event.set()
            with self._pending_lock:
                pending = next(
                    (
                        call
                        for call in self._pending_calls
                        if call.get("request_key") == request_key
                    ),
                    None,
                )
            if pending is not None:
                pending["future"].cancel()
            _logger.debug("MCP cancel event set for id=%s", cancel_id)

    @staticmethod
    def _disabled_tools_for_state(state: dict | None) -> frozenset[str]:
        """Retorna a denylist de tools desabilitadas para a conexão MCP."""
        if not state:
            return frozenset()
        value = state.get("quimera_disabled_tools")
        if value is None:
            return frozenset()
        names: Iterable[object]
        if isinstance(value, str):
            names = value.split(",")
        elif isinstance(value, Iterable):
            names = value
        else:
            names = [value]
        return frozenset(str(name).strip() for name in names if str(name).strip())

    def _filter_schemas_for_state(self, schemas: list[dict], state: dict | None) -> list[dict]:
        disabled_tools = self._disabled_tools_for_state(state)
        if not disabled_tools:
            return schemas
        return [
            schema
            for schema in schemas
            if schema.get("function", {}).get("name") not in disabled_tools
        ]

    def _tool_deferral_active(self, state: dict | None) -> bool:
        """Deferral de schemas para esta conexão (config "all" ou prelude "on")."""
        config = getattr(self._executor, "config", None)
        return is_mcp_tool_deferral_enabled(config, state)

    def _notify_tools_list_changed(self, out: _WritableOutput) -> None:
        """Avisa o cliente que o tools/list mudou após um search_tools."""
        try:
            self._write(
                {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"},
                out,
            )
        except (OSError, ValueError):
            _logger.debug(
                "MCP list_changed descartado (socket indisponível)", exc_info=True
            )

    def _handle_tools_list(self, msg_id: Any, params: dict, state: dict | None = None) -> dict:
        schemas = resolve_tool_schemas(
            self._executor, agent_name=(state or {}).get("agent_name")
        )
        if self._allowed_tools is not None:
            schemas = [
                schema
                for schema in schemas
                if schema.get("function", {}).get("name") in self._allowed_tools
            ]
        schemas = self._filter_schemas_for_state(schemas, state)
        if self._tool_deferral_active(state):
            # Filtro de apresentação: tools diferidas continuam aceitas pelo
            # tools/call; search_tools habilita nomes no estado da conexão.
            enabled = (state or {}).get(DEFERRAL_STATE_KEY) or ()
            schemas = build_exposed_schemas(schemas, enabled)
        tools = [_openai_schema_to_mcp(s) for s in schemas]
        cursor = params.get("cursor")
        page = 0
        if isinstance(cursor, str):
            try:
                decoded = base64.urlsafe_b64decode(cursor).decode()
                page = int(decoded.split(":")[1])
            except (ValueError, IndexError, Exception):
                return self._err(msg_id, -32602, "Invalid cursor")
        start = page * 100
        end = start + 100
        result: dict[str, Any] = {"tools": tools[start:end]}
        if end < len(tools):
            next_bytes = f"page:{page + 1}".encode()
            result["nextCursor"] = base64.urlsafe_b64encode(next_bytes).decode()
        return self._ok(msg_id, result)

    def _handle_tools_call(
        self,
        msg_id: Any,
        params: dict,
        out: _WritableOutput,
        blocking: bool = False,
        batch_token: object | None = None,
    ) -> dict | None:
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        if self._shutdown_event.is_set():
            return self._err(msg_id, -32603, "MCP server is shutting down")
        meta = params.get("_meta") or {}
        progress_token = meta.get("progressToken") if isinstance(meta, dict) else None
        if progress_token is not None and not getattr(out, "supports_notifications", True):
            # Sem canal de notificação (resposta HTTP JSON pura), o progress
            # seria concatenado como NDJSON no body da resposta do tools/call.
            progress_token = None
        state = getattr(out, "_mcp_state", {}) or {}
        real_transport = str(state.get("transport") or "internal_mcp")
        session_id = state.get("session_id")
        client_info = state.get("client_info") or {}
        if not isinstance(client_info, dict):
            client_info = {}
        orchestrator_provider = getattr(
            getattr(self._executor, "_wiring", None), "orchestrator_provider", None
        )
        orchestrator = orchestrator_provider() if callable(orchestrator_provider) else None
        agent_name = state.get("agent_name")
        is_orchestrator = bool(
            agent_name and orchestrator
            and normalize_agent_name(agent_name) == normalize_agent_name(orchestrator)
        )
        trusted_context = TrustedToolExecutionContext(
            agent_name=agent_name,
            parent_agent=state.get("parent_agent"),
            run_id=state.get("trusted_run_id") or f"{real_transport}:{uuid.uuid4()}",
            parent_run_id=state.get("parent_run_id"),
            job_id=state.get("job_id"),
            task_id=state.get("task_id"),
            transport=real_transport,
            session_id=session_id,
            client_name=str(client_info.get("name") or "").strip() or None,
            client_version=str(client_info.get("version") or "").strip() or None,
            server_origin="mcp_http" if real_transport == "http_mcp" else "mcp_stdio",
            http_profile=state.get("http_profile"),
            approval_scope_id=state.get("approval_scope_id"),
            delegation_budget=state.get("delegation_budget"),
            delegation_budget_unlimited=is_orchestrator,
            http_delegate_auto_approve=bool(state.get("http_delegate_auto_approve", False)),
        )
        cancel_event = threading.Event()
        call_metadata = {
            "trusted_context": trusted_context,
            "_mcp_state": state,
            "_mcp_cancel_event": cancel_event,
            "mcp_msg_id": msg_id,
        }

        if not tool_name:
            return self._err(msg_id, -32602, "tools/call: 'name' é obrigatório")
        if not isinstance(arguments, dict):
            return self._err(msg_id, -32602, "tools/call: 'arguments' must be an object")
        try:
            available_tools = {
                schema.get("function", {}).get("name")
                for schema in resolve_tool_schemas(
                    self._executor, agent_name=(state or {}).get("agent_name")
                )
            }
            available_tools.discard(None)
        except Exception:
            try:
                available_tools = set(self._executor.registry.names())
            except Exception:
                available_tools = set()
        if tool_name not in available_tools:
            return self._err(msg_id, -32602, f"Unknown tool: {tool_name}")
        if not self.is_tool_allowed(tool_name):
            return self._err(msg_id, -32602, f"Tool not allowed: {tool_name}")
        if tool_name in self._disabled_tools_for_state(state):
            return self._err(msg_id, -32602, f"Tool disabled in this MCP context: {tool_name}")

        arg_keys = sorted(str(key) for key in arguments.keys()) if isinstance(arguments, dict) else []
        started_at = time.perf_counter()
        _logger.debug("MCP tools/call start tool=%s arg_keys=%s", tool_name, arg_keys)
        self._emit_tool_run_event(
            "tool_started",
            trusted_context,
            tool_name,
            msg_id=msg_id,
            arg_keys=arg_keys,
        )

        # Progresso é fire-and-forget: se o socket do chamador morrer (ex.: o
        # agente que delegou já encerrou), a falha não pode abortar a tool em
        # execução — apenas silencia os envios seguintes deste call.
        progress_dead = [False]

        def _progress_callback(msg: str) -> None:
            if self._shutdown_event.is_set():
                return
            _logger.debug("MCP progress [%s]: %s", tool_name, msg)
            if not progress_token or progress_dead[0]:
                return
            with self._progress_seq_lock:
                self._progress_seq += 1
                seq = self._progress_seq
            try:
                self._write({
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": progress_token,
                        "progress": seq,
                        "message": msg,
                    }
                }, out)
            except (OSError, ValueError) as exc:
                progress_dead[0] = True
                _logger.debug(
                    "MCP progress descartado (socket do chamador indisponível) tool=%s: %s",
                    tool_name, exc,
                )

        request_key = self._request_key(out, msg_id)
        with self._cancel_lock:
            self._cancel_events[request_key] = cancel_event

        tool_call = ToolCall(
            name=tool_name,
            arguments=arguments,
            metadata=call_metadata,
        )

        run_scope = self._trusted_agent_run_scope(state)

        def _execute_unless_cancelled():
            # Fecha a janela entre submit e início do worker. Em especial,
            # impede que uma mutação ainda na fila execute depois de o cliente
            # cancelar a request.
            if cancel_event.is_set():
                return None
            with bind_agent_run_scope(run_scope, remember=False):
                return self._executor.execute(tool_call, _progress_callback)

        pool = self._delegation_pool if tool_name == "delegate_task" else self._thread_pool
        future = pool.submit(_execute_unless_cancelled)

        call_info = {
            "msg_id": msg_id,
            "request_key": request_key,
            "future": future,
            "out": out,
            "started_at": started_at,
            "deadline_at": started_at + self._configured_tool_timeout(tool_name),
            "tool_name": tool_name,
            "arg_keys": arg_keys,
            "trusted_context": trusted_context,
            "client_id": str(state.get("mcp_client_id") or "").strip() or None,
            "cancel_event": cancel_event,
            "batch_token": batch_token,
        }
        with self._pending_lock:
            self._pending_calls.append(call_info)

        if blocking:
            return self._resolve_tool_response(call_info)

        return None

    # Folga acima do deadline interno da delegação: garante que o timeout
    # estruturado do delegate (por step) sempre dispara antes do teto do
    # servidor, que atua apenas como backstop.
    _DELEGATE_DEADLINE_GRACE_SECONDS = 120.0

    @staticmethod
    def _coerce_timeout(raw: object, fallback: float) -> float:
        # isinstance evita objetos com __float__ sintético (ex.: mocks de
        # executors de compatibilidade), que passariam num float() cru.
        if not isinstance(raw, (int, float, str)):
            return fallback
        try:
            return float(raw)
        except (TypeError, ValueError):
            return fallback

    def _configured_tool_timeout(self, tool_name: str | None = None) -> float:
        """Retorna timeout MCP válido, tolerando executors de compatibilidade.

        ``delegate_task`` tem orçamento próprio: um delegado tem direito ao tempo
        integral de processamento configurado em
        ``delegate_parallel_timeout_seconds``, e o teto do servidor fica acima
        dele para nunca matar uma delegação ativa antes do relógio interno.
        """
        config = getattr(self._executor, "config", None)
        timeout = self._coerce_timeout(
            getattr(config, "mcp_tool_timeout_seconds", 600), 600.0
        )
        if tool_name == "delegate_task":
            delegate_timeout = self._coerce_timeout(
                getattr(
                    config,
                    "delegate_parallel_timeout_seconds",
                    DEFAULT_DELEGATE_TIMEOUT_SECONDS,
                ),
                float(DEFAULT_DELEGATE_TIMEOUT_SECONDS),
            )
            timeout = max(
                timeout, delegate_timeout + self._DELEGATE_DEADLINE_GRACE_SECONDS
            )
        return max(1.0, timeout)

    def _call_deadline(self, call: dict) -> float:
        """Retorna (memoizando) o instante limite de uma tool call pendente.

        Chamadas montadas antes da introdução de ``deadline_at`` derivam o
        limite de ``started_at`` mais o timeout configurado.
        """
        deadline = call.get("deadline_at")
        if deadline is None:
            deadline = call["started_at"] + self._configured_tool_timeout(
                call.get("tool_name")
            )
            call["deadline_at"] = deadline
        return deadline

    def _discard_pending_call(self, call: dict) -> None:
        """Remove somente a chamada da mesma conexão e request JSON-RPC."""
        request_key = call.get("request_key") or self._request_key(call["out"], call["msg_id"])
        with self._pending_lock:
            stale = [
                c for c in self._pending_calls
                if c is call
                or (c.get("request_key") or self._request_key(c["out"], c["msg_id"])) == request_key
            ]
            for c in stale:
                try:
                    self._pending_calls.remove(c)
                except ValueError:
                    pass

    def _expire_pending_call(self, call: dict) -> dict:
        """Expira uma tool call: cancela, limpa tracking e monta o erro de timeout."""
        msg_id = call["msg_id"]
        request_key = call.get("request_key") or self._request_key(call["out"], msg_id)
        _logger.debug("MCP tools/call timeout tool=%s", call["tool_name"])
        call["cancel_event"].set()
        duration_ms = int((time.perf_counter() - call["started_at"]) * 1000)
        timeout_s = int(self._configured_tool_timeout(call["tool_name"]))
        message = f"Tool '{call['tool_name']}' timed out after {timeout_s}s"
        self._emit_tool_run_event(
            "tool_failed",
            call.get("trusted_context"),
            call["tool_name"],
            msg_id=msg_id,
            arg_keys=call.get("arg_keys") or [],
            duration_ms=duration_ms,
            ok=False,
            error=message,
        )
        with self._cancel_lock:
            self._cancel_events.pop(request_key, None)
            self._cancel_events.pop(msg_id, None)
        self._discard_pending_call(call)
        return self._err(msg_id, -32603, message)

    def _resolve_tool_response(
        self, call: dict, wait_timeout: float | None = None
    ) -> dict | None:
        """Aguarda uma tool pendente e serializa seu resultado.

        ``wait_timeout`` limita somente o tempo gasto aguardando um future que
        ainda não terminou; quando omitido, usa o tempo restante até
        ``deadline_at``. Um resultado já concluído nunca é descartado apenas
        pela idade da chamada: no fluxo assíncrono o servidor pode só chegar a
        este método depois que a execução longa terminou.
        """
        future = call["future"]
        msg_id = call["msg_id"]
        request_key = call.get("request_key") or self._request_key(call["out"], msg_id)
        tool_name = call["tool_name"]
        started_at = call["started_at"]
        cancel_event = call["cancel_event"]
        if wait_timeout is None:
            wait_timeout = max(0.0, self._call_deadline(call) - time.perf_counter())

        if cancel_event.is_set():
            _logger.debug("MCP tools/call cancelled tool=%s — no response sent", tool_name)
            duration_ms = int((time.perf_counter() - started_at) * 1000)
            self._emit_tool_run_event(
                "tool_cancelled",
                call.get("trusted_context"),
                tool_name,
                msg_id=msg_id,
                arg_keys=call.get("arg_keys") or [],
                duration_ms=duration_ms,
                ok=False,
                error="cancelled",
            )
            with self._cancel_lock:
                self._cancel_events.pop(request_key, None)
            return None

        if not future.done():
            try:
                future.result(timeout=wait_timeout)
            except concurrent.futures.TimeoutError:
                return self._expire_pending_call(call)

        if cancel_event.is_set():
            _logger.debug("MCP tools/call cancelled tool=%s — no response sent", tool_name)
            duration_ms = int((time.perf_counter() - started_at) * 1000)
            self._emit_tool_run_event(
                "tool_cancelled",
                call.get("trusted_context"),
                tool_name,
                msg_id=msg_id,
                arg_keys=call.get("arg_keys") or [],
                duration_ms=duration_ms,
                ok=False,
                error="cancelled",
            )
            with self._cancel_lock:
                self._cancel_events.pop(request_key, None)
            return None

        try:
            result = future.result(timeout=0)
        except Exception as exc:
            with self._cancel_lock:
                self._cancel_events.pop(request_key, None)
            duration_ms = int((time.perf_counter() - started_at) * 1000)
            _logger.debug("MCP tools/call error tool=%s duration_ms=%d", tool_name, duration_ms, exc_info=True)
            self._emit_tool_run_event(
                "tool_failed",
                call.get("trusted_context"),
                tool_name,
                msg_id=msg_id,
                arg_keys=call.get("arg_keys") or [],
                duration_ms=duration_ms,
                ok=False,
                error=str(exc),
            )
            return self._err(msg_id, -32603, f"Internal error: {exc}")

        with self._cancel_lock:
            self._cancel_events.pop(request_key, None)

        duration_ms = int((time.perf_counter() - started_at) * 1000)
        _log = _logger.info if (not result.ok or duration_ms > 500) else _logger.debug
        _log(
            "MCP tools/call done tool=%s ok=%s duration_ms=%d",
            tool_name,
            result.ok,
            duration_ms,
        )
        self._emit_tool_run_event(
            "tool_finished" if result.ok else "tool_failed",
            call.get("trusted_context"),
            tool_name,
            msg_id=msg_id,
            arg_keys=call.get("arg_keys") or [],
            duration_ms=duration_ms,
            ok=result.ok,
            error=str(result.error or "") if not result.ok else "",
        )

        if result.ok and tool_name == TOOL_SEARCH_TOOL_NAME:
            # O handler já gravou as habilitações no estado da conexão; o
            # aviso faz clientes como o Claude Code refazerem o tools/list.
            # Saídas sem canal de notificação (resposta HTTP JSON pura) expõem
            # supports_notifications=False: emitir ali concatenaria a
            # notificação no body da resposta do tools/call.
            out_stream = call["out"]
            state = getattr(out_stream, "_mcp_state", None)
            if self._tool_deferral_active(state) and getattr(
                out_stream, "supports_notifications", True
            ):
                self._notify_tools_list_changed(out_stream)

        if result.ok:
            text = result.content or ""
        else:
            error_text = str(result.error) if result.error is not None else ""
            diagnostic_parts = []
            for part in (error_text, result.content or ""):
                if part and part not in diagnostic_parts:
                    diagnostic_parts.append(part)
            text = "\n\n".join(diagnostic_parts) or "Tool execution failed"

        structured = {
            "ok": result.ok,
            "content": result.content,
        }
        if result.error is not None:
            structured["error"] = str(result.error)
        data = getattr(result, "data", None) or {}
        if data:
            structured["data"] = data
        if getattr(result, "truncated", None) is not None:
            structured["truncated"] = result.truncated
        if getattr(result, "exit_code", None) is not None:
            structured["exit_code"] = result.exit_code

        return self._ok(msg_id, {
            "content": self._build_content(text) + list(result.content_blocks),
            "isError": not result.ok,
            "structuredContent": structured,
        })

    def _flush_pending(self, out: _WritableOutput) -> None:
        with self._pending_lock:
            owned = [
                c
                for c in self._pending_calls
                if c["out"] is out and c.get("batch_token") is None
            ]

        if not owned:
            return

        now = time.perf_counter()
        to_remove = []
        for call in owned:
            expired = False
            if not call["future"].done():
                if now < self._call_deadline(call):
                    continue
                expired = True
            # Marca atomicamente como "em resolução" para evitar double-write
            # quando background flush e _drain_all_pending rodam concorrentemente.
            with self._pending_lock:
                if call.get("_resolving"):
                    continue
                call["_resolving"] = True
            response: dict | None
            if expired:
                response = self._expire_pending_call(call)
            else:
                response = self._resolve_tool_response(call)
            if response is not None:
                try:
                    self._write(response, call["out"])
                except (OSError, ValueError):
                    # Socket do chamador morreu antes da resposta; descarta o
                    # call mesmo assim para não ficar preso em _pending_calls.
                    _logger.debug(
                        "MCP resposta descartada (socket indisponível) tool=%s",
                        call.get("tool_name"), exc_info=True,
                    )
            to_remove.append(call)

        if to_remove:
            with self._pending_lock:
                for call in to_remove:
                    try:
                        self._pending_calls.remove(call)
                    except ValueError:
                        pass

    def _flush_all_pending(self) -> None:
        """Faz flush de todos os pending calls para todos os `out` registrados."""
        with self._pending_lock:
            outs = list({id(c["out"]): c["out"] for c in self._pending_calls}.values())
        for out in outs:
            try:
                self._flush_pending(out)
            except Exception:
                _logger.debug("MCP flush_all error", exc_info=True)

    def _start_background_flush(self) -> None:
        """Inicia thread de flush periódico em background (idempotente).

        Necessário quando o MCPServer é usado sem `serve()` (ex: HTTP+SSE),
        para entregar respostas de tools/call assíncronas via SSE.
        """
        if getattr(self, "_bg_flush_active", False):
            return
        self._bg_flush_active = True

        def _loop() -> None:
            while self._bg_flush_active:
                time.sleep(0.05)
                try:
                    self._flush_all_pending()
                except Exception:
                    _logger.debug("MCP bg flush error", exc_info=True)

        t = threading.Thread(target=_loop, daemon=True, name="mcp-bg-flush")
        t.start()

    def _stop_background_flush(self) -> None:
        """Para a thread de flush periódico em background."""
        self._bg_flush_active = False

    def _drain_all_pending(self, out: _WritableOutput) -> None:
        """Entrega ou expira todas as pendências de ``out`` antes do shutdown.

        O laço termina quando nada mais está pendente; ``_flush_pending`` já
        expira chamadas que passaram do próprio ``deadline_at``. A margem extra
        cobre chamadas presas em resolução por outra thread.
        """
        while True:
            self._flush_pending(out)
            with self._pending_lock:
                owned = [c for c in self._pending_calls if c["out"] is out]
            if not owned:
                break
            hard_deadline = max(self._call_deadline(c) for c in owned) + self._DRAIN_GRACE_SECONDS
            if time.perf_counter() >= hard_deadline:
                self._force_expire_pending(owned, out)
                break
            time.sleep(0.05)

    def _cancel_pending_for_output(self, out: _WritableOutput) -> None:
        """Cancela tools da conexão encerrada sem aguardar o timeout global."""
        with self._pending_lock:
            owned = [call for call in self._pending_calls if call["out"] is out]
        for call in owned:
            call["cancel_event"].set()
            call["future"].cancel()
            request_key = call.get("request_key") or self._request_key(
                out,
                call["msg_id"],
            )
            with self._cancel_lock:
                self._cancel_events.pop(request_key, None)
            self._discard_pending_call(call)

    def _close_command_sessions_for_output(self, out: _WritableOutput) -> None:
        """Encerra comandos persistentes pertencentes à conexão abortada."""
        state = getattr(out, "_mcp_state", {}) or {}
        run_id = str(state.get("trusted_run_id") or "").strip()
        close_sessions = getattr(
            self._executor,
            "close_command_sessions_for_run",
            None,
        )
        if not run_id or not callable(close_sessions):
            return
        try:
            closed = close_sessions(run_id)
            if closed:
                _logger.debug(
                    "MCP EOF: sessões de comando encerradas run_id=%s sessions=%s",
                    run_id,
                    closed,
                )
        except Exception:
            _logger.warning(
                "MCP EOF: falha ao encerrar sessões de comando run_id=%s",
                run_id,
                exc_info=True,
            )

    def _force_expire_pending(
        self,
        calls: list[dict],
        out: _WritableOutput,
    ) -> None:
        """Expira pendências travadas no shutdown, sem duplicar respostas."""
        for call in calls:
            with self._pending_lock:
                already_resolving = bool(call.get("_resolving"))
                call["_resolving"] = True
            response = self._expire_pending_call(call)
            if not already_resolving:
                self._write(response, out)

    # ------------------------------------------------------------------
    # Helpers de resposta JSON-RPC 2.0
    # ------------------------------------------------------------------

    @staticmethod
    def _build_content(text: str, content_type: str = "text") -> list[dict]:
        if content_type == "image":
            return [{"type": "image", "data": text, "mimeType": "image/png"}]
        if content_type == "resource":
            return [{"type": "resource", "resource": {"text": text, "mimeType": "text/plain", "uri": "resource://quimera"}}]
        if content_type == "audio":
            return [{"type": "audio", "data": text, "mimeType": "audio/wav"}]
        return [{"type": "text", "text": text}]

    def _ok(self, msg_id: Any, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _err(self, msg_id: Any, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}

    # ------------------------------------------------------------------
    # Autenticação de socket
    # ------------------------------------------------------------------

    _AUTH_READLINE_TIMEOUT: float = 5.0

    def _authenticate_socket_connection(self, inp: IO) -> dict | None:
        """Valida a linha de autenticação na abertura de uma conexão socket.

        Retorna um dict de prelude imediatamente se auth_token não estiver
        configurado.
        Caso contrário, lê a primeira linha (com timeout) e valida o token
        sem logar seu valor.
        """
        if not self._auth_token:
            return {}
        raw_sock = getattr(inp, "buffer", None)
        raw_sock = getattr(raw_sock, "raw", None)
        underlying = getattr(raw_sock, "_sock", None) if raw_sock else None
        if underlying is None:
            underlying = getattr(inp, "_sock", None)
        previous_timeout = None
        if underlying is not None:
            try:
                previous_timeout = underlying.gettimeout()
            except (OSError, AttributeError, ValueError):
                previous_timeout = None
            try:
                underlying.settimeout(self._AUTH_READLINE_TIMEOUT)
            except (OSError, AttributeError, ValueError) as exc:
                _logger.debug("MCP auth: settimeout falhou: %s", exc)
        try:
            first_line = inp.readline()
            if not first_line:
                _logger.debug("MCP auth: conexão encerrada antes da autenticação")
                return None
            payload = json.loads(first_line.strip())
            if payload.get("quimera_auth_token") == self._auth_token:
                return payload if isinstance(payload, dict) else {}
            _logger.debug("MCP auth: token inválido — conexão recusada")
            return None
        except Exception:
            _logger.debug("MCP auth: prelude inválido — conexão recusada")
            return None
        finally:
            if underlying is not None:
                try:
                    underlying.settimeout(previous_timeout)
                except (OSError, AttributeError, ValueError) as exc:
                    _logger.debug("MCP auth: restaurar o timeout falhou: %s", exc)

    # ------------------------------------------------------------------
    # Socket Unix
    # ------------------------------------------------------------------

    def _serve_connection(self, conn: socket.socket) -> None:
        """Serve uma conexão Unix socket até EOF."""
        try:
            with conn:
                inp = conn.makefile("r", encoding="utf-8", errors="replace")
                out = conn.makefile("w", encoding="utf-8")
                prelude = self._authenticate_socket_connection(inp)
                if prelude is None:
                    return
                conn_state = {}
                disabled_tools = prelude.get("quimera_disabled_tools")
                if disabled_tools:
                    conn_state["quimera_disabled_tools"] = disabled_tools
                approval_scope = prelude.get("quimera_approval_scope")
                if approval_scope:
                    conn_state["quimera_approval_scope"] = approval_scope
                run_id = prelude.get("quimera_run_id")
                if run_id:
                    # O prelude só chega aqui após autenticação do socket.
                    # Campos homônimos em params/_meta nunca alimentam o estado.
                    conn_state["trusted_run_id"] = str(run_id)
                agent_name = prelude.get("quimera_agent_name")
                if agent_name:
                    conn_state["agent_name"] = str(agent_name)
                parent_agent_name = prelude.get("quimera_parent_agent")
                if parent_agent_name:
                    conn_state["parent_agent"] = str(parent_agent_name)
                client_id = prelude.get("quimera_client_id")
                if client_id:
                    conn_state["mcp_client_id"] = str(client_id)
                tool_deferral = prelude.get(DEFERRAL_OVERRIDE_STATE_KEY)
                if tool_deferral:
                    conn_state[DEFERRAL_OVERRIDE_STATE_KEY] = str(tool_deferral)
                if conn_state:
                    setattr(out, "_mcp_state", conn_state)
                setattr(
                    out,
                    "_mcp_cancel_pending_on_eof",
                    lambda: self._socket_peer_disconnected(conn),
                )
                self.serve(stdin=inp, stdout=out)
        except Exception:
            _logger.debug("Conexão MCP encerrada com erro", exc_info=True)

    @staticmethod
    def _socket_peer_disconnected(conn: socket.socket) -> bool:
        """Distingue close total de um half-close de escrita do cliente."""
        poller = select.poll()
        poller.register(conn, select.POLLIN | select.POLLHUP | select.POLLERR)
        return any(
            flags & (select.POLLHUP | select.POLLERR)
            for _, flags in poller.poll(0)
        )

    def serve_socket(self, path: str) -> None:
        """Escuta num socket Unix e serve cada cliente numa thread daemon.

        Bloqueia até o socket ser fechado ou o processo encerrado.
        Remove o socket anterior no path, se existir.
        """
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(path)
            try:
                os.chmod(path, 0o600)
            except OSError as exc:
                _logger.debug("MCP socket: não foi possível definir permissão 0600 em %s: %s", path, exc)
            srv.listen(5)
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    break
                t = threading.Thread(
                    target=self._serve_connection, args=(conn,), daemon=True
                )
                t.start()
        finally:
            srv.close()
            try:
                os.unlink(path)
            except OSError:
                pass

    def start_background(self, path: str) -> None:
        """Inicia serve_socket e retorna somente quando aceita conexões."""
        t = threading.Thread(target=self.serve_socket, args=(path,), daemon=True)
        t.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not os.path.exists(path):
                time.sleep(0.01)
                continue
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(0.2)
                probe.connect(path)
                return
            except OSError:
                time.sleep(0.01)
            finally:
                probe.close()
        raise TimeoutError(f"MCP socket não ficou pronto: {path}")

    # ------------------------------------------------------------------
    # Loop principal
    # ------------------------------------------------------------------

    def _process_message(
        self,
        msg: Any,
        out: _WritableOutput,
        used_ids: collections.OrderedDict[Any, None] | None = None,
        transport: str | None = None,
        asynchronous_batches: bool = False,
    ) -> threading.Thread | None:
        """Processa uma mensagem ou lote JSON-RPC e escreve respostas."""
        state = getattr(out, "_mcp_state", None)
        if state is None:
            state = {"initialize_seen": False, "initialized": False, "strict_lifecycle": False}
            try:
                setattr(out, "_mcp_state", state)
            except (AttributeError, TypeError):
                pass  # stream sem __dict__: o estado vale só nesta chamada
        if transport:
            state["transport"] = transport
        else:
            state.setdefault("transport", "internal_mcp")
        if not state.get("trusted_run_id"):
            namespace = "http" if state.get("transport") == "http_mcp" else "stdio"
            state["trusted_run_id"] = f"{namespace}:{uuid.uuid4()}"
        if isinstance(msg, list):
            if not msg:
                self._write(self._err(None, -32600, "Invalid Request: empty batch"), out)
                return None
            return self._process_batch(
                msg,
                out,
                used_ids=used_ids,
                state=state,
                asynchronous=asynchronous_batches,
            )

        if not isinstance(msg, dict):
            self._write(self._err(None, -32600, "Invalid Request"), out)
            return None

        try:
            response = self._handle(msg, out=out, used_ids=used_ids, state=state)
        except Exception as exc:
            _logger.debug("Erro inesperado no handler MCP", exc_info=True)
            msg_id = msg.get("id")
            response = self._err(msg_id, -32603, f"Internal error: {exc}") if msg_id is not None else None

        if response is not None:
            self._write(response, out)
        return None

    def _process_batch(
        self,
        msg: list,
        out: _WritableOutput,
        used_ids: collections.OrderedDict[Any, None] | None = None,
        state: dict | None = None,
        asynchronous: bool = False,
    ) -> threading.Thread | None:
        """Processa lote JSON-RPC: submete tools/call concorrentemente, resolve em bloco."""
        responses: list[dict | None] = [None] * len(msg)
        pending_ids: dict[Any, int] = {}  # msg_id -> list index
        batch_token = object()

        for idx, item in enumerate(msg):
            if not isinstance(item, dict):
                responses[idx] = self._err(None, -32600, "Invalid Request")
                continue
            try:
                item_id = item.get("id")
                if item.get("method") == "tools/call":
                    response = self._handle(
                        item,
                        out=out,
                        blocking=False,
                        used_ids=used_ids,
                        state=state,
                        batch_token=batch_token,
                    )
                    if response is not None:
                        responses[idx] = response
                    elif item_id is not None:
                        pending_ids[item_id] = idx
                else:
                    resp = self._handle(item, out=out, used_ids=used_ids, state=state)
                    responses[idx] = resp
            except Exception as exc:
                _logger.debug("Erro inesperado no handler MCP batch", exc_info=True)
                item_id = item.get("id")
                responses[idx] = self._err(item_id, -32603, f"Internal error: {exc}") if item_id is not None else None

        with self._pending_lock:
            has_pending_calls = any(
                call["out"] is out and call.get("batch_token") is batch_token
                for call in self._pending_calls
            )

        if has_pending_calls and asynchronous:
            worker = threading.Thread(
                target=self._finish_batch,
                args=(out, responses, pending_ids, batch_token),
                daemon=True,
                name="mcp-batch",
            )
            worker.start()
            return worker

        if has_pending_calls:
            self._resolve_batch_calls(
                out,
                responses,
                pending_ids,
                batch_token=batch_token,
            )

        non_null = [r for r in responses if r is not None]
        if non_null:
            self._write(non_null, out)
        return None

    def _finish_batch(
        self,
        out: _WritableOutput,
        responses: list[dict | None],
        pending_ids: dict[Any, int],
        batch_token: object,
    ) -> None:
        """Agrega um batch stdio sem bloquear o reader de notificações."""
        try:
            self._resolve_batch_calls(
                out,
                responses,
                pending_ids,
                batch_token=batch_token,
            )
            non_null = [response for response in responses if response is not None]
            if non_null:
                self._write(non_null, out)
        except (OSError, ValueError):
            _logger.debug("MCP batch descartado: saída indisponível", exc_info=True)
        except Exception:
            _logger.debug("MCP batch assíncrono falhou", exc_info=True)

    def _resolve_batch_calls(
        self,
        out: _WritableOutput,
        responses: list,
        pending_ids: dict,
        *,
        batch_token: object,
    ) -> None:
        """Aguarda e coleta respostas de tools/call submetidas em lote."""
        with self._pending_lock:
            owned = [
                call
                for call in self._pending_calls
                if call["out"] is out and call.get("batch_token") is batch_token
            ]

        remaining = list(owned)
        while remaining:
            now = time.perf_counter()
            ready = [
                call
                for call in remaining
                if call["cancel_event"].is_set()
                or call["future"].done()
                or now >= self._call_deadline(call)
            ]
            if not ready:
                # Future.cancel() só acorda futures ainda enfileirados. Para uma
                # tool já em execução e não cooperativa, o cancel_event exige
                # polling curto para que as demais respostas do batch não
                # fiquem bloqueadas até o retorno tardio dessa tool.
                next_deadline = min(self._call_deadline(call) for call in remaining)
                wait_timeout = min(0.05, max(0.0, next_deadline - now))
                concurrent.futures.wait(
                    [call["future"] for call in remaining],
                    timeout=wait_timeout,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                continue

            for call in ready:
                resp = self._resolve_tool_response(call, wait_timeout=0)
                idx = pending_ids.get(call["msg_id"])
                if idx is not None and resp is not None:
                    responses[idx] = resp
                with self._pending_lock:
                    try:
                        self._pending_calls.remove(call)
                    except ValueError:
                        pass
                remaining.remove(call)

    def serve(self, stdin: IO | None = None, stdout: IO | None = None) -> None:
        """Processa mensagens MCP até EOF no stdin.

        Suporta mensagens individuais (dict) e lotes (list) JSON-RPC 2.0.
        Tools/call é executado de forma assíncrona: o loop continua
        processando novas mensagens enquanto a tool roda em background.

        Args:
            stdin: stream de entrada (padrão: sys.stdin).
            stdout: stream de saída (padrão: sys.stdout).
        """
        inp = stdin or sys.stdin
        out = stdout or sys.stdout

        flusher_active = [True]

        def _periodic_flush() -> None:
            while flusher_active[0]:
                time.sleep(0.05)
                try:
                    self._flush_pending(out)
                except Exception:
                    _logger.debug("MCP flush error", exc_info=True)

        flush_thread = threading.Thread(target=_periodic_flush, daemon=True)
        flush_thread.start()

        used_ids: collections.OrderedDict[Any, None] = collections.OrderedDict()
        batch_workers: list[threading.Thread] = []

        for raw_line in inp:
            line = raw_line.strip()
            if not line:
                continue

            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _logger.debug("JSON inválido ignorado: %s — %s", line[:80], exc)
                self._write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}, out)
                continue

            batch_worker = self._process_message(
                msg,
                out,
                used_ids=used_ids,
                asynchronous_batches=True,
            )
            if batch_worker is not None:
                batch_workers = [worker for worker in batch_workers if worker.is_alive()]
                batch_workers.append(batch_worker)

        flusher_active[0] = False
        cancel_pending_on_eof = getattr(out, "_mcp_cancel_pending_on_eof", False)
        should_cancel = cancel_pending_on_eof() if callable(cancel_pending_on_eof) else False
        if should_cancel:
            self._cancel_pending_for_output(out)
            # Full-close durante tools ativas representa queda/cancelamento do
            # CLI. No half-close normal, preserve sessões persistentes que o
            # agente pode consultar depois em outro turno/conexão.
            self._close_command_sessions_for_output(out)
        else:
            for worker in batch_workers:
                worker.join()
            self._drain_all_pending(out)


# ---------------------------------------------------------------------------
# Ponto de entrada standalone
# ---------------------------------------------------------------------------

def _build_standalone_executor():
    """Constrói um ToolExecutor mínimo para uso standalone."""
    workspace_root = Path(os.environ.get("QUIMERA_WORKSPACE", os.getcwd()))
    workspace = Workspace(workspace_root)
    session_paths = SessionPaths(workspace)
    config = ToolRuntimeConfig(
        workspace=workspace,
        session_paths=session_paths,
    )
    approval = ApprovalManager(config)
    return ToolExecutor(config, approval)


def main() -> None:
    """Inicia o MCPServer sobre stdio com executor autônomo ou proxy de socket."""
    parser = argparse.ArgumentParser(prog="python -m quimera.runtime.mcp")
    parser.add_argument(
        "--connect-socket",
        dest="connect_socket",
        default=None,
        help="Conecta no socket Unix informado e faz bridge stdio <-> socket.",
    )
    parser.add_argument(
        "--token",
        dest="token",
        default=None,
        help="Token de autenticação para o socket MCP (ou use QUIMERA_MCP_TOKEN).",
    )
    parser.add_argument(
        "--agent-name",
        dest="agent_name",
        default=None,
        help="Identidade do agente vinculada à conexão MCP autenticada.",
    )
    parser.add_argument(
        "--parent-agent",
        dest="parent_agent",
        default=None,
        help="Agente pai opcional da execução delegada.",
    )
    args = parser.parse_args()

    level_name = (
        os.environ.get("QUIMERA_MCP_LOG_LEVEL")
        or os.environ.get("QUIMERA_LOG_LEVEL")
        or "WARNING"
    ).upper()
    level = getattr(logging, level_name, logging.WARNING)
    logging.basicConfig(
        stream=sys.stderr,
        level=level,
        format="%(levelname)s mcp_server: %(message)s",
    )
    if args.connect_socket:
        token = args.token or os.environ.get("QUIMERA_MCP_TOKEN") or None
        _proxy_stdio_to_socket(
            args.connect_socket,
            token=token,
            agent_name=args.agent_name,
            parent_agent=args.parent_agent,
        )
        return

    executor = _build_standalone_executor()
    server = MCPServer(executor)
    server.serve()


if __name__ == "__main__":
    main()
