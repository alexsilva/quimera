"""MCP Client — conecta a servidores MCP externos e expõe suas tools como handlers locais.

Suporta os transportes:
  - remote:  ``https://mcp.atlassian.com/v1/mcp`` (atalho para uma versão testada de ``mcp-remote``)
  - stdio:   ``python -m algum_servidor_mcp``
  - socket:  ``/tmp/meu-mcp.sock``
  - http:    ``http://localhost:3100/mcp``

Uso típico via CLI::

    quimera --mcp-client 'atlassian=remote:https://mcp.atlassian.com/v1/sse'
    quimera --mcp-client wiki=http://localhost:3100/mcp

O bridge conecta, faz handshake ``initialize``, descobre tools via ``tools/list``
e registra cada uma com prefixo ``<nome>_`` no ``ToolRegistry`` do Quimera.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import shlex
import socket
import sys
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, Any

from quimera import process_factory as subprocess
from quimera.environment import build_env_vars
from quimera.sandbox.state import is_sandbox_enabled, wrap_subprocess_cmd
from quimera.runtime.mcp.remote_credentials import (
    RemoteCredentialSnapshot,
    migrate_legacy_remote_credentials,
    remote_config_dir,
    snapshot_remote_credentials,
)
from quimera.runtime.models import ToolCall, ToolResult
from quimera.version import __version__

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MCPClientRuntime:
    """Estado retornado pela inicialização de MCP clients externos."""

    enabled: bool
    bridge: "MCPClientBridge | None" = None
    specs: tuple[str, ...] = ()
    env_overrides: dict[str, dict[str, str]] | None = None


class MCPConnectionPhase:
    """Fases do ciclo de vida de uma conexão MCP client."""

    PENDING = "pending"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    FAILED = "failed"
    DISCONNECTED = "disconnected"


@dataclass(frozen=True)
class MCPConnectionState:
    """Estado observável de uma conexão MCP client, para UI e diagnóstico.

    O bridge publica um snapshot imutável por conexão; ``detail`` carrega o
    erro da última falha ou um aviso operacional (ex.: autorização OAuth
    pendente no navegador) enquanto o handshake está em andamento.
    """

    name: str
    transport: str = ""
    phase: str = MCPConnectionPhase.PENDING
    detail: str = ""
    tools: int = 0
    updated_at: float = 0.0
    #: URL de autorização OAuth que o servidor pediu para abrir no navegador;
    #: vazia quando não há autorização pendente.
    auth_url: str = ""

    @property
    def connected(self) -> bool:
        return self.phase == MCPConnectionPhase.CONNECTED

    @property
    def auth_pending(self) -> bool:
        return bool(self.auth_url)

    @property
    def in_progress(self) -> bool:
        return self.phase in {MCPConnectionPhase.PENDING, MCPConnectionPhase.CONNECTING}

    @property
    def failed(self) -> bool:
        return self.phase == MCPConnectionPhase.FAILED


MCPNoticeCallback = Callable[[str, str], None]


class MCPConnectError(ConnectionError):
    """Falha de handshake com um servidor MCP externo.

    ``str(exc)`` é um resumo de uma linha, apresentável no bloco de status e
    no MCP Hub. O comando e o stderr do processo ficam em ``diagnostics`` e
    vão apenas para o log do app — nunca para o chat.
    """

    def __init__(
        self,
        reason: str,
        *,
        name: str = "",
        command: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.name = name
        self.command = command
        self.stderr = stderr

    @property
    def diagnostics(self) -> str:
        """Texto completo para o log: motivo, comando e stderr do processo."""
        parts = [self.reason]
        if self.command:
            parts.append(f"comando: {self.command}")
        if self.stderr:
            parts.append(f"stderr:\n{self.stderr}")
        return "\n".join(parts)


class MCPConnectSuperseded(MCPConnectError):
    """Handshake abandonado porque outra tentativa da mesma conexão começou.

    Um reconectar (ou desconectar) enquanto o handshake anterior ainda espera
    — por exemplo, uma autorização OAuth nunca concluída — encerra o
    transporte antigo. A thread daquela tentativa recebe esta exceção e não
    publica estado, para não sobrescrever o progresso da tentativa nova.
    """


_STDERR_PREFIX_RE = re.compile(r"^(?:\s*\[[^\]]*\])+\s*")
_STDERR_SUMMARY_PRIORITY = (
    "fatal error",
    "error:",
    "erofs",
    "eacces",
    "enoent",
    "unauthorized",
    "forbidden",
    "error",
    "failed",
    "exception",
)
_READ_ONLY_FS_MARKERS = ("erofs", "read-only file system")


def shorten_text(text: object, limit: int) -> str:
    """Colapsa espaços e corta em ``limit`` caracteres com reticências."""
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: max(limit - 1, 1)].rstrip() + "…"


def summarize_stderr(stderr: str, *, limit: int = 160, errors_only: bool = False) -> str:
    """Resume o stderr de um servidor stdio em uma única linha apresentável.

    Prefere a última linha que nomeia um erro (``Fatal error``, ``Error:``,
    códigos ``EROFS``/``EACCES``…) e ignora frames de stack trace e JSON. Sem
    linha de erro, devolve a última linha, a menos que ``errors_only`` peça
    vazio. O texto completo continua disponível para o log; este resumo é o
    que o bloco de status e o MCP Hub exibem.
    """
    lines: list[str] = []
    for raw in str(stderr or "").splitlines():
        clean = _STDERR_PREFIX_RE.sub("", raw).strip()
        if not clean:
            continue
        if clean.startswith("at ") or clean.startswith(("{", "}", "[")):
            continue
        lines.append(clean)
    if not lines:
        return ""
    lowered = [line.lower() for line in lines]
    for pattern in _STDERR_SUMMARY_PRIORITY:
        for index in range(len(lines) - 1, -1, -1):
            if pattern in lowered[index]:
                return shorten_text(lines[index], limit)
    return "" if errors_only else shorten_text(lines[-1], limit)


def _looks_like_read_only_fs(stderr: str) -> bool:
    lowered = str(stderr or "").lower()
    return any(marker in lowered for marker in _READ_ONLY_FS_MARKERS)


def _uses_mcp_remote(command: list[str]) -> bool:
    return any("mcp-remote" in str(part) for part in command)


def _ensure_directory(path) -> str:
    """Cria ``path`` (0700) se necessário; o bwrap só monta origens existentes."""
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        _logger.debug("MCP stdio: não foi possível criar %s: %s", path, exc)
    return str(path)


def _sandbox_enabled(workspace) -> bool:
    if workspace is None:
        return False
    try:
        return bool(is_sandbox_enabled(workspace))
    except Exception as exc:
        # Config inválida: wrap_subprocess_cmd falha fechado logo em seguida.
        _logger.debug("sandbox: configuração ilegível: %s", exc)
        return False

# ── Helpers ──────────────────────────────────────────────────────────────


def _build_request(
    method: str, params: dict | None = None, msg_id: str | int | None = None
) -> dict:
    request: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        request["params"] = params
    if msg_id is not None:
        request["id"] = msg_id
    return request


#: Prazo do handshake e da descoberta (``initialize``, ``tools/list``, ``ping``).
MCP_CLIENT_REQUEST_TIMEOUT_SECONDS = 30.0
#: Prazo do handshake via ``mcp-remote``. Antes de repassar o nosso
#: ``initialize``, o proxy faz um de teste com o servidor remoto, com limite
#: interno de 60 s (SDK do MCP); com 30 s, o Quimera matava tentativas que o
#: proxy ainda completaria.
MCP_CLIENT_REMOTE_HANDSHAKE_TIMEOUT_SECONDS = 120.0
#: Janela para concluir no navegador a autorização OAuth pedida pelo servidor,
#: contada do pedido. Enquanto ela dura, o prazo do pedido não se esgota.
MCP_CLIENT_OAUTH_TIMEOUT_SECONDS = 600.0
#: Prazo de um ``tools/call`` em servidor externo. A chamada também termina
#: antes se o run do agente for cancelado ou a sessão for encerrada.
MCP_CLIENT_TOOL_CALL_TIMEOUT_SECONDS = 300.0
#: Intervalo em que uma leitura pendente confere o cancelamento do run.
_CANCEL_POLL_SECONDS = 0.5
#: Identificação do Quimera no ``initialize`` de todo servidor MCP externo.
MCP_CLIENT_INFO = {"name": "Quimera", "version": __version__}


class MCPRequestCancelled(RuntimeError):
    """O run do agente foi cancelado enquanto a resposta era aguardada."""


class _LineQueueReader:
    """Entrega as linhas de um stream por fila, com prazo em cada leitura.

    ``readline()`` em pipe ou socket bloqueia sem limite quando o servidor
    emudece, e ``select`` no descritor não resolve: o ``TextIOWrapper`` pode
    já ter consumido bytes para o próprio buffer. Uma thread daemon drena o
    stream até o EOF e publica ``None`` como sentinela, de modo que
    :meth:`readline` sempre retorna dentro do prazo pedido.
    """

    def __init__(self, stream: IO[str], *, name: str = "") -> None:
        self._stream = stream
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._eof = False
        self._thread = threading.Thread(
            target=self._pump,
            name=f"quimera-mcp-reader-{name or 'external'}",
            daemon=True,
        )
        self._thread.start()

    def _pump(self) -> None:
        try:
            for line in self._stream:
                self._lines.put(line)
        except Exception:
            _logger.debug("MCP client: leitura do stdout interrompida", exc_info=True)
        finally:
            self._lines.put(None)

    def readline(self, timeout: float) -> str | None:
        """Próxima linha; ``None`` após o EOF; ``TimeoutError`` se nada chegar."""
        if self._eof:
            return None
        try:
            line = self._lines.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            raise TimeoutError("MCP client: nenhuma linha recebida no prazo") from None
        if line is None:
            self._eof = True
        return line


def _read_response(
    reader: _LineQueueReader,
    request_id: str | int,
    timeout: float = MCP_CLIENT_REQUEST_TIMEOUT_SECONDS,
    cancel_event: threading.Event | None = None,
    *,
    method: str = "",
    authorization_deadline: Callable[[], float | None] | None = None,
    authorization_response_at: Callable[[], float | None] | None = None,
) -> dict:
    """Espera a resposta de ``request_id`` respeitando prazo e cancelamento.

    Mensagens sem ``id`` (notificações) e respostas de pedidos já abandonados
    por prazo ou cancelamento são descartadas. ``method`` nomeia o pedido no
    erro de prazo: o id (``mcp-1``) não diz ao usuário que etapa travou.
    ``authorization_deadline`` devolve até quando (``time.monotonic``) o
    servidor espera o usuário autorizar no navegador; até lá o prazo não se
    esgota. Depois do retorno, ``authorization_response_at`` dá ao servidor
    um novo prazo de resposta, sem manter a espera de 10 min pelo navegador.
    """
    deadline = time.monotonic() + timeout
    while True:
        auth_deadline = authorization_deadline() if authorization_deadline else None
        response_at = authorization_response_at() if authorization_response_at else None
        if response_at is not None:
            deadline = max(deadline, response_at + timeout)
        remaining = max(deadline, auth_deadline or 0.0) - time.monotonic()
        if remaining <= 0:
            if auth_deadline is not None and auth_deadline > deadline:
                raise TimeoutError(
                    f"MCP client: autorização OAuth não concluída no navegador em "
                    f"{MCP_CLIENT_OAUTH_TIMEOUT_SECONDS / 60:.0f} min"
                )
            raise TimeoutError(
                f"MCP client: sem resposta do servidor para {method or request_id} "
                f"em {timeout:.0f}s"
            )
        if cancel_event is not None and cancel_event.is_set():
            raise MCPRequestCancelled(
                f"MCP client: pedido {request_id} cancelado pelo run do agente"
            )
        # Com uma autorização OAuth aberta, o retorno do navegador chega pelo
        # stderr enquanto o stdout segue mudo: acordamos a cada 0,5 s para
        # reavaliar o prazo. Fora disso só o cancel_event do agente pede
        # polling; um tools/call comum dorme até a resposta ou o prazo.
        poll = cancel_event is not None or auth_deadline is not None
        wait = min(remaining, _CANCEL_POLL_SECONDS) if poll else remaining
        try:
            line = reader.readline(timeout=wait)
        except TimeoutError:
            continue
        if line is None:
            raise ConnectionError("MCP client: conexão fechada pelo servidor")
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("id") == request_id:
            return msg


# ── Transporte abstrato ──────────────────────────────────────────────────


class MCPTransport(ABC):
    """Interface para transporte MCP bidirecional."""

    #: Prazo de ``initialize`` e ``tools/list`` nesta conexão.
    handshake_timeout: float = MCP_CLIENT_REQUEST_TIMEOUT_SECONDS

    def authorization_deadline(self) -> float | None:
        """Até quando (``time.monotonic``) esperar a autorização OAuth pedida.

        ``None`` quando o servidor não pediu autorização.
        """
        return None

    def authorization_response_at(self) -> float | None:
        """Último progresso OAuth após o navegador retornar (``monotonic``)."""
        return None

    @abstractmethod
    def connect(self) -> tuple[IO[str], IO[str]]:
        """Estabelece conexão e retorna (reader, writer)."""

    @abstractmethod
    def disconnect(self) -> None:
        """Fecha a conexão."""

    @property
    @abstractmethod
    def transport_type(self) -> str:
        """Identificador do tipo de transporte (stdio, socket, http)."""

    def set_notice_callback(self, callback: MCPNoticeCallback | None) -> None:
        """Registra destino para avisos OAuth, de recuperação e de erro.

        Transportes sem diagnóstico próprio ignoram o callback. Quando
        definido, o transporte deixa de escrever no stderr — a UI é quem
        apresenta o aviso.
        """
        return None


class StdioMCPTransport(MCPTransport):
    """Transporte via subprocesso (stdio)."""

    _STDERR_NOISE_PATTERNS = (
        "[Local→Remote]",
        "[Remote→Local]",
        '"jsonrpc"',
        '"method"',
        '"params"',
        '"protocolVersion"',
        '"capabilities"',
        '"clientInfo"',
        '"name"',
        '"version"',
        "{",
        "}",
    )

    _STDERR_INFO_PATTERNS = (
        "Please authorize this client by visiting:",
        "Browser opened automatically.",
        "Connected to remote server",
        "Proxy established successfully",
        "Local STDIO server running",
    )

    # Linhas literais do stderr do mcp-remote fixado em DEFAULT_MCP_REMOTE_VERSION.
    # Outra versão (QUIMERA_MCP_REMOTE_CMD) pode não emiti-las; aí o Hub fica
    # sem o progresso OAuth e a recuperação da credencial recusada não dispara:
    # a falha é publicada como qualquer outra e o usuário reconecta à mão.
    _MCP_REMOTE_AUTH_RECEIVED_LINES = (
        "Auth code received, resolving promise",
        "Completing authorization...",
    )
    _MCP_REMOTE_AUTH_COMPLETE_PREFIXES = (
        "Recursively reconnecting for reason: authentication-needed",
        "Authentication was completed by another instance",
        "Connected to remote server",
    )
    _MCP_REMOTE_REJECTED_CREDENTIAL_RE = re.compile(
        r"\b(?:InvalidGrantError|InvalidTokenError)\b"
    )
    # Frame do stack trace que distingue o invalid_request de um refresh
    # revogado (caso Atlassian) de um pedido MCP malformado.
    _MCP_REMOTE_REFRESH_FRAME = "at async refreshAuthorization ("
    # "Request timed out" é do SDK do MCP dentro do mcp-remote: o initialize de
    # teste com o servidor remoto estoura DEFAULT_REQUEST_TIMEOUT_MSEC (60 s,
    # sem flag) e o proxy encerra; o Quimera só vê o stdio fechar.
    _MCP_REMOTE_TIMEOUT_MARKER = "Request timed out"
    _MCP_REMOTE_REQUEST_TIMEOUT_SECONDS = 60

    _STDERR_EXPECTED_PATTERNS = (
        "Missing sessionId parameter",
        "falling-back-to-alternate-transport",
        "Recursively reconnecting for reason: falling-back-to-alternate-transport",
    )

    def __init__(
        self,
        command: list[str],
        env: dict[str, str] | None = None,
        name: str | None = None,
        workspace=None,
    ) -> None:
        self._command = command
        self._env = env
        self._name = name
        self.workspace = workspace
        self._process: subprocess.Popen | None = None
        self._stderr_lines: list[str] = []
        self._stderr_lock = threading.Lock()
        self._stderr_debug = os.environ.get("QUIMERA_MCP_STDIO_DEBUG", "").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self._stderr_printed: set[str] = set()
        self._stderr_thread: threading.Thread | None = None
        self._sandboxed = False
        self._notice_callback: MCPNoticeCallback | None = None
        self._auth_requested_at: float | None = None
        self._auth_response_at: float | None = None
        self._auth_completed = False
        self._lifecycle_lock = threading.RLock()
        self._closed = False
        self._credential_snapshot: RemoteCredentialSnapshot | None = None

    def set_notice_callback(self, callback: MCPNoticeCallback | None) -> None:
        self._notice_callback = callback

    def authorization_deadline(self) -> float | None:
        requested_at = self._auth_requested_at
        if requested_at is None or self._auth_response_at is not None:
            return None
        return requested_at + MCP_CLIENT_OAUTH_TIMEOUT_SECONDS

    def authorization_response_at(self) -> float | None:
        return self._auth_response_at

    def sandbox_rw_paths(self) -> list[str]:
        """Diretórios fora do workspace que o servidor precisa escrever no sandbox.

        O ``mcp-remote`` guarda tokens OAuth e lockfiles em
        ``MCP_REMOTE_CONFIG_DIR`` (padrão ``~/.mcp-auth``); sem essa exceção o
        ``$HOME`` somente leitura do sandbox derruba o handshake com ``EROFS``.
        O diretório é criado aqui porque o bwrap só monta origens existentes.
        """
        if not self._proxies_remote_server():
            return []
        return [_ensure_directory(remote_config_dir(self._env))]

    def _proxies_remote_server(self) -> bool:
        """Se o processo é o ``mcp-remote``, proxy stdio de um servidor remoto."""
        return _uses_mcp_remote(self._command)

    def _emit_notice(self, kind: str, text: str) -> bool:
        """Entrega o aviso ao callback registrado; False se não houver."""
        callback = self._notice_callback
        if callback is None:
            return False
        try:
            callback(kind, text)
        except Exception:
            _logger.debug("MCP stdio: callback de aviso falhou", exc_info=True)
        return True

    def connect(self) -> tuple[IO[str], IO[str]]:
        with self._lifecycle_lock:
            if self._closed:
                raise MCPConnectSuperseded("transporte MCP encerrado", name=self._name or "")
            return self._connect()

    def _remote_arguments(self) -> list[str]:
        for index, part in enumerate(self._command):
            if re.search(r"(?:^|[/\\])mcp-remote(?:@[^/\\]+)?$", part):
                return self._command[index + 1:]
        return []

    def _connect(self) -> tuple[IO[str], IO[str]]:
        proc_env = build_env_vars(
            os.environ,
            workspace=self.workspace,
            extra_env=self._env,
        )
        self._credential_snapshot = snapshot_remote_credentials(
            self._remote_arguments(), env=proc_env
        )
        command = list(self._command)
        if self.workspace is not None:
            self._sandboxed = _sandbox_enabled(self.workspace)
            extra_rw_paths = self.sandbox_rw_paths() if self._sandboxed else []
            command = wrap_subprocess_cmd(
                self.workspace,
                str(self.workspace.cwd),
                command,
                extra_rw_paths=extra_rw_paths,
                die_with_parent=True,
            )
        process = self._spawn_in_keeper_thread(command, proc_env)
        self._process = process
        if process.stdout is None or process.stdin is None:
            raise RuntimeError("servidor MCP iniciado sem pipes de stdin/stdout")
        return process.stdout, process.stdin

    def reauthorize_after_failure(self, error: MCPConnectError) -> bool:
        """Recupera rejeição OAuth terminal; rede e autorização já pedida não entram."""
        with self._lifecycle_lock:
            if (
                self._closed
                or self._credential_snapshot is None
                or self._auth_requested_at is not None
                or self._process is None
                or self._process.poll() is None
            ):
                return False
            stderr = error.stderr
            rejected = bool(self._MCP_REMOTE_REJECTED_CREDENTIAL_RE.search(stderr))
            # Alguns servidores, como a Atlassian, devolvem invalid_request
            # para refresh revogado. Só recuperamos esse erro no refresh;
            # um pedido MCP malformado não é evidência de token recusado.
            rejected = rejected or (
                "InvalidRequestError" in stderr and self._MCP_REMOTE_REFRESH_FRAME in stderr
            )
            if not rejected:
                return False
            self._stop_process()
            self._drain_stderr()
            try:
                self._credential_snapshot.invalidate()
            except OSError as exc:
                raise MCPConnectError(
                    f"não foi possível retirar a credencial OAuth recusada do cache: {exc}",
                    name=self._name or "",
                ) from exc
            with self._stderr_lock:
                self._stderr_lines.clear()
            self._stderr_printed.clear()
            self._auth_requested_at = None
            self._auth_response_at = None
            self._auth_completed = False
            detail = "credencial OAuth recusada; iniciando nova autorização no navegador"
            _logger.info("MCP client '%s': %s", self._name or "external", detail)
            self._emit_notice("reauthorize", detail)
            return True

    def _spawn_in_keeper_thread(
        self, command: list[str], proc_env: dict[str, str]
    ) -> subprocess.Popen:
        """Lança o servidor a partir de uma thread que vive enquanto ele viver.

        O ``--die-with-parent`` do bwrap (``PR_SET_PDEATHSIG``) amarra a vida do
        processo à *thread* que o criou, não ao processo do Quimera. As conexões
        MCP são abertas em threads curtas de handshake (boot em background e
        MCP Hub); se o ``Popen`` rodasse nelas, o servidor receberia SIGKILL
        assim que a thread terminasse — logo após ``conectado`` e antes da
        primeira ``tools/call`` — deixando a sessão viva com o pipe quebrado.
        A thread criadora é a mesma que drena o stderr e só termina depois que
        o processo sai, o que preserva o die-with-parent no encerramento do app.
        Erros do ``Popen`` são repassados à thread do handshake.
        """
        ready = threading.Event()
        outcome: dict[str, Any] = {}

        def keeper() -> None:
            try:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=proc_env,
                    start_new_session=True,
                )
            except BaseException as exc:
                outcome["error"] = exc
                ready.set()
                return
            outcome["process"] = process
            ready.set()
            self._pump_stderr(process)
            try:
                process.wait()
            except Exception:
                _logger.debug("MCP stdio: espera pelo processo falhou", exc_info=True)

        thread = threading.Thread(
            target=keeper,
            name=f"quimera-mcp-stdio-{self._name or 'external'}",
            daemon=True,
        )
        self._stderr_thread = thread
        thread.start()
        ready.wait()
        error = outcome.get("error")
        if error is not None:
            raise error
        return outcome["process"]

    def _pump_stderr(self, process) -> None:
        """Consome o stderr do processo até o EOF, guardando as últimas linhas."""
        stream = getattr(process, "stderr", None)
        if not stream:
            return
        try:
            for line in stream:
                text = line.rstrip("\n").rstrip("\r")
                if not text:
                    continue
                with self._stderr_lock:
                    self._stderr_lines.append(text)
                    if len(self._stderr_lines) > 200:
                        self._stderr_lines = self._stderr_lines[-200:]
                self._print_stderr_line(text)
        except Exception:
            _logger.debug("MCP stdio: leitura do stderr interrompida", exc_info=True)

    def _strip_mcp_remote_prefix(self, text: str) -> str:
        stripped = text.strip()
        if not stripped.startswith("[") or "]" not in stripped:
            return stripped
        _, rest = stripped.split("]", 1)
        rest = rest.strip()
        if rest.startswith("[") and "]" in rest:
            _, rest = rest.split("]", 1)
            rest = rest.strip()
        return rest or stripped

    def _print_stderr_line(self, text: str) -> None:
        if self._stderr_debug:
            print(f"  MCP stdio stderr: {text}", file=sys.stderr)
            return

        clean = self._strip_mcp_remote_prefix(text)
        if not clean:
            return

        if self._auth_requested_at is not None:
            if clean in self._MCP_REMOTE_AUTH_RECEIVED_LINES:
                self._auth_response_at = time.monotonic()
                self._emit_notice("auth_received", "retorno OAuth recebido; concluindo autenticação")
            elif clean.startswith(self._MCP_REMOTE_AUTH_COMPLETE_PREFIXES):
                self._auth_response_at = time.monotonic()
                self._auth_completed = True
                self._emit_notice("auth_complete", "autorização OAuth concluída; aguardando resposta do servidor")

        if clean in self._STDERR_NOISE_PATTERNS:
            return
        if any(pattern in clean for pattern in self._STDERR_NOISE_PATTERNS):
            return
        if any(pattern in clean for pattern in self._STDERR_EXPECTED_PATTERNS):
            _logger.debug("MCP stdio expected stderr: %s", clean)
            return

        if clean.startswith("http://") or clean.startswith("https://"):
            self._print_auth_prompt(clean)
            return

        label = f" '{self._name}'" if self._name else ""
        if any(token in clean.lower() for token in ("error", "failed", "exception", "eaddrinuse", "unauthorized", "forbidden")):
            rendered = f"MCP stdio erro{label}: {clean}"
        elif any(pattern in clean for pattern in self._STDERR_INFO_PATTERNS):
            # Sinais de progresso do mcp-remote (conexão estabelecida, proxy,
            # servidor STDIO local). A camada Quimera já anuncia
            # "conectando..."/"conectado com sucesso" por conexão, então estas
            # linhas seriam redundantes no console — ficam apenas no log.
            _logger.debug("MCP stdio progresso%s: %s", label, clean)
            return
        else:
            _logger.debug("MCP stdio stderr: %s", clean)
            return

        if rendered in self._stderr_printed:
            return
        self._stderr_printed.add(rendered)
        # Diagnóstico do processo vai para o log do app; o chat só recebe o
        # resumo da falha quando o handshake termina (ver describe_failure).
        _logger.info("%s", rendered)
        if self._emit_notice("error", clean):
            return
        print(f"  {rendered}", file=sys.stderr)

    def _print_auth_prompt(self, url: str) -> None:
        """Exibe o link de autorização OAuth como um bloco destacado.

        O ``mcp-remote`` emite a URL de autorização no stderr; em vez de deixá-la
        perdida entre linhas de diagnóstico, apresentamos um bloco claro com o
        nome da conexão e o estado de espera pelo navegador.
        """
        if url in self._stderr_printed:
            return
        self._stderr_printed.add(url)
        self._auth_requested_at = time.monotonic()
        self._auth_response_at = None
        self._auth_completed = False
        if self._emit_notice("auth", url):
            return
        label = f" '{self._name}'" if self._name else ""
        bar = "─" * 64
        lines = [
            "",
            f"  {bar}",
            f"  🔓 Autorização MCP necessária — conexão{label}",
            "     Abra este link no navegador para autorizar o acesso:",
            f"     {url}",
            "     Aguardando confirmação no navegador…",
            f"  {bar}",
            "",
        ]
        print("\n".join(lines), file=sys.stderr)

    def stderr_tail(self, limit: int = 4000) -> str:
        """Retorna stderr do processo quando ele já encerrou.

        Não lemos stderr de processo vivo para evitar bloquear o handshake MCP.
        """
        if not self._process or not self._process.stderr:
            return ""
        with self._stderr_lock:
            stderr = "\n".join(self._stderr_lines)
        return stderr.strip()[-limit:]

    def _drain_stderr(self, timeout: float = 0.5) -> None:
        """Espera (limitado) o pump consumir o stderr restante de um processo que caiu."""
        thread = self._stderr_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def describe_failure(self, exc: BaseException, *, name: str = "") -> "MCPConnectError":
        """Converte a exceção do handshake em ``MCPConnectError``.

        O motivo apresentável combina a exceção com a linha mais informativa do
        stderr (ex.: ``Fatal error: … EROFS``) e, quando o sandbox do workspace
        está ativo e o erro é de filesystem somente leitura, aponta a causa.
        Comando e stderr completos ficam só em ``diagnostics`` para o log.
        """
        self._drain_stderr()
        stderr = self.stderr_tail()
        # Quem exibe o motivo já o rotula com "MCP client '<nome>'".
        reason = str(exc).strip().removeprefix("MCP client: ") or exc.__class__.__name__
        if self._proxies_remote_server() and self._MCP_REMOTE_TIMEOUT_MARKER in stderr:
            # "conexão fechada pelo servidor" apontaria para o lado errado: quem
            # fechou foi o proxy local, depois que o servidor remoto não
            # respondeu ao seu initialize de teste.
            reason = (
                f"mcp-remote encerrou após {self._MCP_REMOTE_REQUEST_TIMEOUT_SECONDS}s "
                "sem resposta do servidor remoto ao initialize"
            )
            if self._auth_completed:
                reason = f"autorização OAuth concluída; {reason}"
        if self._sandboxed and _looks_like_read_only_fs(stderr):
            # A causa acionável vem antes do trecho do stderr: o bloco de
            # status corta detalhes longos pelo fim.
            reason = (
                f"{reason} · escrita bloqueada pelo sandbox do workspace "
                f"(/sandbox status)"
            )
        # Processo ainda vivo (prazo esgotado): o stderr é progresso, como o
        # "Using transport strategy" do mcp-remote, e só uma linha de erro
        # explica a falha.
        still_running = self._process is not None and self._process.poll() is None
        summary = summarize_stderr(stderr, errors_only=still_running)
        if summary and summary not in reason:
            reason = f"{reason} · {summary}"
        return MCPConnectError(
            reason,
            name=name or self._name or "",
            command=self.command_label(),
            stderr=stderr,
        )

    def command_label(self) -> str:
        """Comando formatado para diagnóstico sem expor ambiente."""
        return " ".join(shlex.quote(part) for part in self._command)

    def disconnect(self) -> None:
        # Sinaliza antes de esperar o lock: uma recuperação em andamento não
        # pode reacquiri-lo e iniciar outro processo antes deste cancelamento.
        self._closed = True
        with self._lifecycle_lock:
            self._stop_process()

    def _stop_process(self) -> None:
        if self._process:
            try:
                pid = self._process.pid
                pgid = os.getpgid(pid)
                if pgid == pid and pgid != os.getpgrp():
                    os.killpg(pgid, 15)
                else:
                    self._process.terminate()
            except Exception:
                self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    pid = self._process.pid
                    pgid = os.getpgid(pid)
                    if pgid == pid and pgid != os.getpgrp():
                        os.killpg(pgid, 9)
                    else:
                        self._process.kill()
                except Exception:
                    self._process.kill()
            self._process = None

    @property
    def transport_type(self) -> str:
        return "stdio"


class RemoteMCPTransport(StdioMCPTransport):
    """STDIO proxy para MCP remoto com compatibilidade de credenciais OAuth."""

    handshake_timeout = MCP_CLIENT_REMOTE_HANDSHAKE_TIMEOUT_SECONDS

    def __init__(
        self,
        endpoint: str,
        command: list[str],
        env: dict[str, str] | None = None,
        name: str | None = None,
        workspace=None,
    ) -> None:
        super().__init__(command, env=env, name=name, workspace=workspace)
        self._remote_endpoint = endpoint

    def sandbox_rw_paths(self) -> list[str]:
        # O runner pode ser sobrescrito (QUIMERA_MCP_REMOTE_CMD) sem conter
        # "mcp-remote" no nome; o transporte remote sempre usa o store OAuth.
        return [_ensure_directory(remote_config_dir(self._env))]

    def _proxies_remote_server(self) -> bool:
        return True

    def _remote_arguments(self) -> list[str]:
        return shlex.split(self._remote_endpoint)

    def _connect(self) -> tuple[IO[str], IO[str]]:
        migration = migrate_legacy_remote_credentials(
            self._remote_endpoint,
            env=self._env,
        )
        if migration.migrated:
            _logger.info(
                "MCP remote: credenciais OAuth migradas de %s para %s",
                migration.source_store,
                migration.destination_store,
            )
        return super()._connect()


class SocketMCPTransport(MCPTransport):
    """Transporte via socket Unix."""

    def __init__(self, socket_path: str) -> None:
        self._socket_path = socket_path
        self._sock: socket.socket | None = None

    def connect(self) -> tuple[IO[str], IO[str]]:
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.connect(self._socket_path)
        reader = self._sock.makefile("r", encoding="utf-8", errors="replace")
        writer = self._sock.makefile("w", encoding="utf-8")
        return reader, writer

    def disconnect(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    @property
    def transport_type(self) -> str:
        return "socket"


class HttpMCPTransport(MCPTransport):
    """Transporte via HTTP (Streamable MCP)."""

    def __init__(self, url: str, token: str | None = None) -> None:
        self._url = url.rstrip("/")
        self._token = token
        self._session_id: str | None = None
        self._session_lock = threading.Lock()

    def connect(self) -> tuple[Any, Any]:
        # HTTP não expõe streams: a sessão usa http_initialize()/_send_http_request()
        # e os placeholders só cumprem o contrato (reader, writer) de connect().
        return _HttpReaderWriter(self), _HttpWriterDummy()

    def disconnect(self) -> None:
        with self._session_lock:
            sid = self._session_id
            self._session_id = None
        if sid:
            try:
                self._send_http_request("DELETE", headers={"MCP-Session-Id": sid})
            except Exception as exc:
                _logger.debug("MCP: encerrar a sessão HTTP %s falhou: %s", sid, exc)

    @property
    def transport_type(self) -> str:
        return "http"

    def send_mcp_request(
        self,
        method: str,
        params: dict | None = None,
        *,
        timeout: float = MCP_CLIENT_REQUEST_TIMEOUT_SECONDS,
    ) -> dict:
        msg_id = str(uuid.uuid4())
        body = _build_request(method, params, msg_id)
        resp_data = self._send_http_request(
            "POST",
            headers={"Content-Type": "application/json"},
            data=body,
            timeout=timeout,
        )
        if resp_data:
            return resp_data
        return {}

    def send_mcp_notification(
        self, method: str, params: dict | None = None
    ) -> None:
        """Envia uma notificação MCP HTTP sem ``id`` JSON-RPC."""
        body = _build_request(method, params, msg_id=None)
        self._send_http_request(
            "POST",
            headers={"Content-Type": "application/json"},
            data=body,
        )

    def http_initialize(self) -> dict:
        body = _build_request(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": MCP_CLIENT_INFO,
            },
            "init-1",
        )
        resp_data = self._send_http_request(
            "POST",
            headers={"Content-Type": "application/json"},
            data=body,
            expect_session=True,
        )
        if resp_data:
            return resp_data
        return {}

    def _send_http_request(
        self,
        method: str,
        headers: dict | None = None,
        data: dict | None = None,
        expect_session: bool = False,
        timeout: float = MCP_CLIENT_REQUEST_TIMEOUT_SECONDS,
    ) -> dict:
        import urllib.error
        import urllib.request

        req_data = json.dumps(data).encode("utf-8") if data else None
        req = urllib.request.Request(
            self._url, data=req_data, method=method
        )
        req.add_header("MCP-Protocol-Version", "2025-11-25")
        with self._session_lock:
            if self._session_id:
                req.add_header("MCP-Session-Id", self._session_id)
        if self._token:
            req.add_header("Authorization", f"Bearer {self._token}")
        if headers:
            for k, v in headers.items():
                if k.lower() not in ("content-type",):
                    req.add_header(k, v)

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if expect_session:
                    sid = resp.headers.get("MCP-Session-Id")
                    if sid:
                        with self._session_lock:
                            self._session_id = sid
                body_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            body_bytes = exc.read()

        if body_bytes:
            try:
                return json.loads(body_bytes.decode("utf-8"))
            except json.JSONDecodeError:
                return {}
        return {}


class _HttpReaderWriter:
    def __init__(self, transport: HttpMCPTransport) -> None:
        self._transport = transport


class _HttpWriterDummy:
    """Placeholder — HttpMCPTransport usa request/response direto."""


# ── Sessão MCP Cliente ──────────────────────────────────────────────────


class MCPClientSession:
    """Gerencia uma sessão com um servidor MCP externo.

    O catálogo de tools é descoberto uma única vez, ao fim do handshake, e
    fica em :attr:`tools`. Registrar handlers a partir dele é uma operação
    local; a rede só volta a ser consultada em uma nova conexão (reconectar
    pelo MCP Hub).
    """

    def __init__(self, transport: MCPTransport, name: str = "external") -> None:
        self._transport = transport
        self._name = name
        self._reader: _LineQueueReader | None = None
        self._writer: IO[str] | None = None
        self._lock = threading.Lock()
        self._server_info: dict = {}
        self._protocol_version: str = ""
        self._seq = 0
        self._connected = False
        self._tools: list[dict] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def server_info(self) -> dict:
        return dict(self._server_info)

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def transport_type(self) -> str:
        return self._transport.transport_type

    @property
    def transport(self) -> MCPTransport:
        return self._transport

    @property
    def tools(self) -> list[dict]:
        """Catálogo (``tools/list``) descoberto no handshake desta sessão."""
        return list(self._tools)

    def connect(self) -> None:
        """Handshake ``initialize`` seguido da descoberta do catálogo.

        Uma sessão cujo ``tools/list`` falha não é utilizável e, portanto,
        não conecta: o bridge publica a falha e o MCP Hub permite refazer.
        """
        for attempt in range(2):
            try:
                self._connect_once()
                return
            except MCPConnectError as exc:
                if (
                    attempt == 0
                    and isinstance(self._transport, StdioMCPTransport)
                    and self._transport.reauthorize_after_failure(exc)
                ):
                    continue
                raise

    def _connect_once(self) -> None:
        reader, self._writer = self._transport.connect()
        self._connected = True

        try:
            if isinstance(self._transport, HttpMCPTransport):
                result = self._transport.http_initialize()
            else:
                self._reader = _LineQueueReader(reader, name=self._name)
                result = self._send_request(
                    "initialize",
                    {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": MCP_CLIENT_INFO,
                    },
                    timeout=self._transport.handshake_timeout,
                )
            self._server_info = result.get("serverInfo", result)
            self._protocol_version = result.get("protocolVersion", "")
            self._send_notification("notifications/initialized")
            tools = self.list_tools()
        except Exception as exc:
            self._connected = False
            if isinstance(self._transport, StdioMCPTransport):
                error = self._transport.describe_failure(exc, name=self._name)
                # Comando e stderr completos só no log do app; o chat e o MCP
                # Hub recebem apenas ``str(error)``.
                _logger.error(
                    "MCP client '%s': falha no handshake\n%s",
                    self._name,
                    error.diagnostics,
                )
                raise error from exc
            raise

        self._tools = tools
        _logger.info(
            "MCP client '%s' conectado a %s v%s · %d tool(s)",
            self._name,
            self._server_info.get("name", "?"),
            self._protocol_version,
            len(tools),
        )

    def disconnect(self) -> None:
        self._connected = False
        self._transport.disconnect()

    def list_tools(self) -> list[dict]:
        """Consulta ``tools/list`` no servidor; use :attr:`tools` para o catálogo já descoberto."""
        result = self._send_request(
            "tools/list", {}, timeout=self._transport.handshake_timeout
        )
        raw = result.get("tools", []) if isinstance(result, dict) else []
        return list(raw)

    def call_tool(
        self,
        name: str,
        arguments: dict,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        return self._send_request(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout=MCP_CLIENT_TOOL_CALL_TIMEOUT_SECONDS,
            cancel_event=cancel_event,
        )

    def send_ping(self) -> dict:
        return self._send_request("ping", {})

    def _next_id(self) -> str:
        self._seq += 1
        return f"mcp-{self._seq}"

    def _send_request(
        self,
        method: str,
        params: dict,
        *,
        timeout: float = MCP_CLIENT_REQUEST_TIMEOUT_SECONDS,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        if isinstance(self._transport, HttpMCPTransport):
            # ``urlopen`` não é interrompível: o cancelamento vale só pelo prazo.
            resp = self._transport.send_mcp_request(method, params, timeout=timeout)
            if isinstance(resp, dict):
                if "error" in resp:
                    err = resp["error"]
                    raise RuntimeError(
                        f"MCP error {err.get('code', '?')}: {err.get('message', '?')}"
                    )
                return resp.get("result") or {}
            return {}

        msg_id = self._next_id()
        body = _build_request(method, params, msg_id)

        with self._lock:
            if self._writer is None or self._reader is None:
                raise ConnectionError("MCP client: não conectado")
            line = json.dumps(body, ensure_ascii=False) + "\n"
            self._writer.write(line)
            self._writer.flush()
            resp = _read_response(
                self._reader,
                msg_id,
                timeout=timeout,
                cancel_event=cancel_event,
                method=method,
                authorization_deadline=self._transport.authorization_deadline,
                authorization_response_at=self._transport.authorization_response_at,
            )

        if "error" in resp:
            err = resp["error"]
            raise RuntimeError(
                f"MCP error {err.get('code', '?')}: {err.get('message', '?')}"
            )
        return resp.get("result") or {}

    def _send_notification(
        self, method: str, params: dict | None = None
    ) -> None:
        if isinstance(self._transport, HttpMCPTransport):
            self._transport.send_mcp_notification(method, params)
            return
        body = _build_request(method, params, msg_id=None)
        with self._lock:
            if self._writer is None:
                return
            line = json.dumps(body, ensure_ascii=False) + "\n"
            self._writer.write(line)
            self._writer.flush()


# ── Bridge ───────────────────────────────────────────────────────────────


class MCPClientBridge:
    """Bridge entre servidores MCP externos e o runtime Quimera.

    Conecta a servidores MCP externos configurados e registra, no
    ``ToolRegistry`` de cada executor, handlers que traduzem chamadas locais
    em chamadas remotas. A descoberta (``tools/list``) acontece uma vez por
    sessão, no handshake; :meth:`register_handlers` só lê esse catálogo e por
    isso pode rodar a cada fork de executor sem tocar a rede.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, MCPClientSession] = {}
        self._lock = threading.Lock()
        self._started = False
        self._closed = False
        self._schemas: list[dict] = []
        self._schema_lock = threading.Lock()
        self._states: dict[str, MCPConnectionState] = {}
        self._listeners: list[Callable[[], None]] = []
        # Geração da tentativa corrente por conexão e o transporte cujo
        # handshake está em andamento; ver ``_begin_attempt``.
        self._attempts: dict[str, int] = {}
        self._inflight: dict[str, tuple[int, MCPTransport]] = {}

    @property
    def started(self) -> bool:
        return self._started

    @property
    def sessions(self) -> dict[str, MCPClientSession]:
        with self._lock:
            return dict(self._sessions)

    # ── Estado observável ────────────────────────────────────────────

    def states(self) -> dict[str, MCPConnectionState]:
        """Snapshot do estado de todas as conexões conhecidas, na ordem de registro."""
        with self._lock:
            return dict(self._states)

    def state(self, name: str) -> MCPConnectionState | None:
        """Estado atual de uma conexão específica, se conhecida."""
        with self._lock:
            return self._states.get(name)

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Registra observador chamado a cada mudança de estado.

        O listener roda na thread que provocou a mudança (normalmente uma
        thread de conexão em background); deve ser rápido e thread-safe.
        Retorna a função de cancelamento da inscrição.
        """
        with self._lock:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._listeners.remove(listener)
                except ValueError:
                    pass

        return unsubscribe

    def _notify_listeners(self) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                _logger.exception("MCP bridge: listener de estado falhou")

    def _set_state(
        self,
        name: str,
        *,
        phase: str | None = None,
        transport: str | None = None,
        detail: str | None = None,
        tools: int | None = None,
        auth_url: str | None = None,
    ) -> MCPConnectionState:
        with self._lock:
            current = self._states.get(name) or MCPConnectionState(name=name)
            updated = MCPConnectionState(
                name=name,
                transport=current.transport if transport is None else str(transport),
                phase=current.phase if phase is None else str(phase),
                detail=current.detail if detail is None else str(detail),
                tools=current.tools if tools is None else int(tools),
                updated_at=time.time(),
                auth_url=current.auth_url if auth_url is None else str(auth_url),
            )
            self._states[name] = updated
        self._notify_listeners()
        return updated

    def mark_pending(self, name: str, transport: str = "") -> MCPConnectionState:
        """Declara uma conexão configurada cujo handshake ainda não começou."""
        return self._set_state(
            name,
            phase=MCPConnectionPhase.PENDING,
            transport=transport,
            detail="",
            tools=0,
            auth_url="",
        )

    def mark_connecting(self, name: str, transport: str = "") -> MCPConnectionState:
        """Marca o início do handshake de uma conexão."""
        return self._set_state(
            name,
            phase=MCPConnectionPhase.CONNECTING,
            transport=transport,
            detail="",
            tools=0,
            auth_url="",
        )

    def mark_failed(
        self, name: str, error: object, transport: str | None = None
    ) -> MCPConnectionState:
        """Registra falha de conexão com o erro apresentável ao usuário."""
        return self._set_state(
            name,
            phase=MCPConnectionPhase.FAILED,
            transport=transport,
            detail=str(error),
            tools=0,
            auth_url="",
        )

    def set_state_detail(self, name: str, detail: str) -> MCPConnectionState:
        """Atualiza só o aviso operacional da conexão."""
        return self._set_state(name, detail=detail)

    def set_auth_url(
        self, name: str, url: str, *, transport: MCPTransport | None = None
    ) -> MCPConnectionState | None:
        """Publica a URL de autorização OAuth pedida pelo servidor.

        Com ``transport`` informado, o aviso só é aceito se vier do handshake
        em andamento ou da sessão viva da conexão — uma tentativa abandonada
        pode ainda emitir sua URL depois que outra começou.
        """
        if transport is not None and not self._transport_is_active(name, transport):
            _logger.debug(
                "MCP bridge '%s': URL de autorização de transporte substituído ignorada",
                name,
            )
            return None
        return self._set_state(name, auth_url=str(url or ""))

    def set_auth_progress(
        self, name: str, detail: str, *, transport: MCPTransport | None = None
    ) -> MCPConnectionState | None:
        """Publica o progresso da autorização OAuth e retira o link pendente.

        Vale para o retorno do navegador, a conclusão da autenticação e a
        recuperação de uma credencial recusada: em todos, o link anterior
        deixou de valer. Como em :meth:`set_auth_url`, o aviso de um
        transporte substituído é ignorado.
        """
        if transport is not None and not self._transport_is_active(name, transport):
            _logger.debug(
                "MCP bridge '%s': progresso OAuth de transporte substituído ignorado",
                name,
            )
            return None
        return self._set_state(name, detail=str(detail or ""), auth_url="")

    def _transport_is_active(self, name: str, transport: MCPTransport) -> bool:
        with self._lock:
            inflight = self._inflight.get(name)
            session = self._sessions.get(name)
        if inflight is not None and inflight[1] is transport:
            return True
        return session is not None and getattr(session, "transport", None) is transport

    def forget_connection(self, name: str) -> None:
        """Remove o estado de uma conexão que deixou de estar configurada."""
        with self._lock:
            removed = self._states.pop(name, None) is not None
        if removed:
            self._notify_listeners()

    def _update_tool_counts(self, counts: dict[str, int]) -> None:
        with self._lock:
            changed = False
            for name, count in counts.items():
                current = self._states.get(name)
                if current is None or current.tools == count:
                    continue
                self._states[name] = MCPConnectionState(
                    name=name,
                    transport=current.transport,
                    phase=current.phase,
                    detail=current.detail,
                    tools=int(count),
                    updated_at=time.time(),
                )
                changed = True
        if changed:
            self._notify_listeners()

    # ── Sessões ──────────────────────────────────────────────────────

    @staticmethod
    def _release_failed_transport(name: str, transport: MCPTransport) -> None:
        """Encerra o transporte de um handshake que falhou (processo, sessão HTTP)."""
        try:
            transport.disconnect()
        except Exception as exc:
            _logger.debug(
                "MCP bridge '%s': erro ao encerrar transporte após falha: %s",
                name,
                exc,
            )

    # ── Tentativas de handshake ──────────────────────────────────────

    def prepare_connection(self, name: str) -> int:
        """Reserva uma geração antes de despachar uma thread de handshake.

        Uma desativação ou edição posterior invalida também o trabalho que
        ainda não começou a rodar, além dos handshakes já em andamento.
        """
        with self._lock:
            if self._closed:
                raise MCPConnectSuperseded("bridge MCP encerrado", name=name)
            attempt = self._attempts.get(name, 0) + 1
            self._attempts[name] = attempt
            previous = self._inflight.pop(name, None)
        if previous is not None:
            self._release_failed_transport(name, previous[1])
        return attempt

    def _begin_attempt(
        self, name: str, transport: MCPTransport, expected_attempt: int | None = None
    ) -> int:
        """Registra uma nova tentativa de handshake e abandona a anterior.

        Cada tentativa recebe uma geração; só a corrente pode publicar o
        resultado. O transporte da tentativa anterior é encerrado (o processo
        preso em OAuth morre), o que libera a thread que o aguardava com
        :class:`MCPConnectSuperseded`.
        """
        with self._lock:
            if self._closed or (
                expected_attempt is not None and self._attempts.get(name) != expected_attempt
            ):
                raise MCPConnectSuperseded(f"handshake de '{name}' cancelado antes de iniciar", name=name)
            attempt = expected_attempt if expected_attempt is not None else self._attempts.get(name, 0) + 1
            self._attempts[name] = attempt
            previous = self._inflight.pop(name, None)
            self._inflight[name] = (attempt, transport)
        if previous is not None:
            _logger.info(
                "MCP bridge '%s': handshake anterior abandonado por nova tentativa",
                name,
            )
            self._release_failed_transport(name, previous[1])
        return attempt

    def _attempt_is_current(self, name: str, attempt: int) -> bool:
        with self._lock:
            return not self._closed and self._attempts.get(name) == attempt

    def _end_attempt(self, name: str, attempt: int) -> None:
        with self._lock:
            inflight = self._inflight.get(name)
            if inflight is not None and inflight[0] == attempt:
                self._inflight.pop(name)

    def abort_inflight(self, name: str) -> bool:
        """Cancela o handshake em andamento de ``name``, se houver.

        Encerra o transporte (processo/sessão HTTP) e invalida a geração, de
        modo que a thread da tentativa não publique estado. Retorna True se
        havia handshake em andamento.
        """
        with self._lock:
            previous = self._inflight.pop(name, None)
            # Invalida também a thread reservada que ainda não chegou ao
            # _begin_attempt; caso contrário ela reconectaria após Desativar.
            self._attempts[name] = self._attempts.get(name, 0) + 1
        if previous is None:
            return False
        _logger.info("MCP bridge '%s': handshake em andamento cancelado", name)
        self._release_failed_transport(name, previous[1])
        return True

    def connecting(self, name: str) -> bool:
        """Há um handshake em andamento para ``name``?"""
        with self._lock:
            return name in self._inflight

    # ── Sessões ──────────────────────────────────────────────────────

    def add_connection(
        self, name: str, transport: MCPTransport
    ) -> MCPClientSession:
        """Conecta ``name``; equivale a :meth:`replace_connection` sem sessão prévia."""
        return self.replace_connection(name, transport)

    def replace_connection(
        self, name: str, transport: MCPTransport, *, expected_attempt: int | None = None
    ) -> MCPClientSession:
        """Conecta a nova sessão antes de substituir uma conexão existente.

        A troca é transacional do ponto de vista do bridge: se o novo handshake
        falhar, a sessão antiga continua registrada e utilizável — o estado
        publicado segue ``connected`` com o motivo da reconexão falha em
        ``detail``. Um handshake anterior ainda em andamento para o mesmo nome
        é abandonado (ver :meth:`_begin_attempt`).
        """
        new_session = MCPClientSession(transport, name=name)
        attempt = self._begin_attempt(name, transport, expected_attempt)
        with self._lock:
            had_session = name in self._sessions
        if not had_session:
            self.mark_connecting(name, transport.transport_type)
        try:
            new_session.connect()
        except Exception as exc:
            self._end_attempt(name, attempt)
            if not self._attempt_is_current(name, attempt):
                self._release_failed_transport(name, transport)
                raise MCPConnectSuperseded(
                    f"handshake de '{name}' abandonado por nova tentativa", name=name
                ) from exc
            if had_session:
                # A sessão antiga segue viva: continua "connected", com o
                # motivo da reconexão falha visível no detalhe.
                self._set_state(
                    name,
                    phase=MCPConnectionPhase.CONNECTED,
                    detail=f"reconexão falhou: {exc}",
                    auth_url="",
                )
            else:
                self.mark_failed(name, exc, transport=transport.transport_type)
            self._release_failed_transport(name, transport)
            raise
        with self._lock:
            current = not self._closed and self._attempts.get(name) == attempt
            if current:
                self._inflight.pop(name, None)
                old_session = self._sessions.get(name)
                self._sessions[name] = new_session
                self._started = True
        if not current:
            # Outra tentativa (ou um desconectar) venceu enquanto o handshake
            # terminava: a sessão recém-aberta não pode entrar no bridge.
            try:
                new_session.disconnect()
            except Exception:
                _logger.debug("MCP bridge '%s': erro ao descartar sessão superada", name)
            raise MCPConnectSuperseded(
                f"handshake de '{name}' abandonado por nova tentativa", name=name
            )
        self._set_state(
            name,
            phase=MCPConnectionPhase.CONNECTED,
            transport=transport.transport_type,
            detail="",
            tools=0,
            auth_url="",
        )
        if old_session is not None:
            try:
                old_session.disconnect()
            except Exception as exc:
                _logger.warning(
                    "MCP bridge: erro ao encerrar conexão anterior '%s': %s",
                    name,
                    exc,
                )
        _logger.info(
            "MCP bridge: '%s' reconectado (%s)", name, transport.transport_type
        )
        return new_session

    def disconnect_connection(self, name: str, *, forget: bool = False) -> bool:
        """Desconecta uma sessão específica e a remove do bridge.

        Com ``forget=True`` o estado da conexão também é descartado (a
        configuração deixou de existir); caso contrário ela segue visível
        como ``disconnected`` e pode ser reconectada pelo MCP Hub.
        """
        aborted = self.abort_inflight(name)
        with self._lock:
            session = self._sessions.pop(name, None)
            self._started = bool(self._sessions)
        if forget:
            self.forget_connection(name)
        elif session is not None or aborted or self.state(name) is not None:
            self._set_state(
                name,
                phase=MCPConnectionPhase.DISCONNECTED,
                detail="",
                tools=0,
                auth_url="",
            )
        if session is None:
            return aborted
        try:
            session.disconnect()
        finally:
            _logger.info("MCP bridge: '%s' desconectado", name)
        return True

    def register_handlers(self, registry) -> list[str]:
        """Registra no ToolRegistry as tools já descobertas pelas sessões conectadas.

        Operação local: percorre ``session.tools`` de cada sessão e liga um
        handler por tool. Não há ida à rede aqui, o que mantém o fork de
        executor por execução na casa dos milissegundos e livre de travar
        quando um servidor externo emudece.

        Returns:
            Lista de nomes de tools registradas.
        """
        registered = []
        all_schemas: list[dict] = []
        tool_counts: dict[str, int] = {}

        # Snapshot: conexões em background podem entrar no dict durante a
        # iteração; elas serão incluídas no próximo refresh_registration.
        for session_name, session in list(self.sessions.items()):
            tool_counts[session_name] = 0
            effective_prefix = f"{session_name}_"
            for tool in session.tools:
                tool_name = tool.get("name", "")
                if not tool_name:
                    continue

                local_name = f"{effective_prefix}{tool_name}"
                if local_name in registry.names():
                    _logger.warning(
                        "MCP bridge '%s': tool '%s' ignorada porque o nome local '%s' já existe",
                        session_name,
                        tool_name,
                        local_name,
                    )
                    continue
                description = tool.get("description", "")
                input_schema = tool.get(
                    "inputSchema", {"type": "object", "properties": {}}
                )

                handler = self._make_handler(
                    session, tool_name, description, input_schema
                )
                registry.register(local_name, handler)
                registered.append(local_name)
                tool_counts[session_name] += 1

                openai_schema = {
                    "type": "function",
                    "function": {
                        "name": local_name,
                        "description": description,
                        "parameters": input_schema,
                    },
                }
                all_schemas.append(openai_schema)

                _logger.debug(
                    "MCP bridge '%s': registrou '%s' <- '%s'",
                    session_name,
                    local_name,
                    tool_name,
                )

        with self._schema_lock:
            self._schemas = all_schemas
        self._update_tool_counts(tool_counts)

        return registered

    def get_schemas(self) -> list[dict]:
        """Retorna schemas OpenAI das tools bridgeadas."""
        with self._schema_lock:
            return list(self._schemas)

    @staticmethod
    def _make_handler(
        session: MCPClientSession,
        remote_tool_name: str,
        description: str,
        input_schema: dict,
    ) -> Callable[[ToolCall], ToolResult]:
        def handler(call: ToolCall) -> ToolResult:
            start = time.monotonic()
            # Evento publicado pelo MCPServer (agentes CLI) e pelo driver
            # OpenAI-compatível (perfis de API e cloud) quando o run é
            # cancelado: a espera pela resposta remota termina junto.
            cancel_event = call.metadata.get("_mcp_cancel_event")
            try:
                result = session.call_tool(
                    remote_tool_name, call.arguments, cancel_event=cancel_event
                )
                duration = int((time.monotonic() - start) * 1000)

                content_parts = result.get("content", [])
                text_parts = []
                content_blocks = []
                for part in content_parts:
                    if isinstance(part, dict):
                        if part.get("type") == "text":
                            text_parts.append(str(part.get("text", "")))
                        else:
                            content_blocks.append(dict(part))
                    else:
                        text_parts.append(str(part))

                is_error = result.get("isError", False)
                return ToolResult(
                    ok=not is_error,
                    tool_name=call.name,
                    content="\n".join(text_parts),
                    error=result.get("error") if is_error else None,
                    duration_ms=duration,
                    data=result,
                    content_blocks=content_blocks,
                )
            except Exception as exc:
                duration = int((time.monotonic() - start) * 1000)
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error=str(exc),
                    duration_ms=duration,
                )

        return handler

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            inflight = list(self._inflight)
        for name in inflight:
            # Sem isso um ``mcp-remote`` esperando OAuth sobreviveria ao app.
            self.abort_inflight(name)
        for name, session in self.sessions.items():
            try:
                session.disconnect()
                _logger.info("MCP bridge: '%s' desconectado", name)
            except Exception as exc:
                _logger.warning(
                    "MCP bridge '%s': erro ao desconectar: %s", name, exc
                )
        with self._lock:
            self._sessions.clear()
            self._started = False
            self._states = {
                name: MCPConnectionState(
                    name=name,
                    transport=state.transport,
                    phase=MCPConnectionPhase.DISCONNECTED,
                    tools=0,
                    updated_at=time.time(),
                )
                for name, state in self._states.items()
            }
        with self._schema_lock:
            self._schemas.clear()


# ── Factory ──────────────────────────────────────────────────────────────


DEFAULT_MCP_REMOTE_VERSION = "0.3.2"
DEFAULT_MCP_REMOTE_RUNNER = f"npx -y mcp-remote@{DEFAULT_MCP_REMOTE_VERSION}"
#: Cliente OAuth que o ``mcp-remote`` registra no servidor; ``client_name`` é o
#: nome do app na tela de consentimento e na lista de apps conectados. O proxy
#: só o envia ao registrar: um ``client_info.json`` já salvo mantém o nome (e a
#: versão) com que foi registrado.
MCP_REMOTE_OAUTH_CLIENT_METADATA = {
    "client_name": f"Quimera {__version__}",
    "client_uri": "https://github.com/alexsilva/quimera",
}


def build_mcp_remote_command(endpoint: str) -> list[str]:
    """Expande o atalho ``remote:`` para o comando do ``mcp-remote``.

    ``endpoint`` é a URL do servidor remoto, opcionalmente seguida de argumentos
    extras do ``mcp-remote`` (ex.: ``--header ...``). O runner padrão fixa a
    versão conhecida/testada do pacote e pode ser sobrescrito via
    ``QUIMERA_MCP_REMOTE_CMD`` (útil para testar outra versão ou executor).
    O cliente OAuth é registrado como Quimera, salvo se a conexão já trouxer o
    seu ``--static-oauth-client-metadata``.
    """
    tail = shlex.split(endpoint or "")
    if not tail:
        return []
    if "--static-oauth-client-metadata" not in tail:
        tail += [
            "--static-oauth-client-metadata",
            json.dumps(MCP_REMOTE_OAUTH_CLIENT_METADATA),
        ]
    runner = os.environ.get("QUIMERA_MCP_REMOTE_CMD", DEFAULT_MCP_REMOTE_RUNNER).strip()
    return shlex.split(runner) + tail


def parse_mcp_client_spec(
    spec: str,
    env_overrides: dict[str, dict[str, str]] | None = None,
    workspace=None,
) -> tuple[str, MCPTransport]:
    """Interpreta uma especificação ``--mcp-client``.

    Formatos aceitos:

    * ``nome=remote:https://host/mcp`` — atalho para servidores OAuth remotos;
      expande para a versão testada do ``mcp-remote``
    * ``nome=stdio:comando arg1 arg2`` — subprocesso
    * ``nome=socket:/path/to/sock`` — socket Unix
    * ``nome=http://host:port/path`` — HTTP Streamable MCP
    * ``nome=https://host:port/path`` — HTTPS Streamable MCP

    ``env_overrides`` é opcional: mapeia nome_da_conexão -> {VAR: valor, ...}.
    """
    if "=" not in spec:
        raise ValueError(
            f"Formato inválido para --mcp-client: {spec!r} "
            f"(esperado nome=transporte:...)"
        )

    name, rest = spec.split("=", 1)
    name = name.strip()
    if not name:
        raise ValueError(f"Nome vazio em --mcp-client: {spec!r}")

    rest = rest.strip()

    env_override = (env_overrides or {}).get(name, {})

    if rest.startswith("http://") or rest.startswith("https://"):
        token = env_override.get("MCP_TOKEN") or env_override.get("token")
        return name, HttpMCPTransport(rest, token=token)

    if ":" not in rest:
        raise ValueError(
            f"Formato inválido para --mcp-client: {spec!r}. "
            f"Para stdio, use: nome=stdio:cmd arg1 arg2. "
            f"Para socket, use: nome=socket:/path/to/sock"
        )

    transport_type, endpoint = rest.split(":", 1)
    transport_type = transport_type.strip().lower()
    endpoint = endpoint.strip()

    if transport_type == "stdio":
        args = shlex.split(endpoint)
        return name, StdioMCPTransport(
            args,
            env=env_override or None,
            name=name,
            workspace=workspace,
        )
    if transport_type == "remote":
        command = build_mcp_remote_command(endpoint)
        if not command:
            raise ValueError(
                f"Transporte remote exige uma URL em --mcp-client: {spec!r}. "
                f"Ex: nome=remote:https://mcp.exemplo.com/sse"
            )
        return name, RemoteMCPTransport(
            endpoint,
            command,
            env=env_override or None,
            name=name,
            workspace=workspace,
        )
    if transport_type == "socket":
        return name, SocketMCPTransport(endpoint)

    raise ValueError(
        f"Transporte desconhecido em --mcp-client: {transport_type!r}. "
        f"Esperado: stdio, remote, socket, http, https"
    )


def build_bridge_from_cli(
    specs: list[str],
    env_overrides: dict[str, dict[str, str]] | None = None,
    workspace=None,
) -> MCPClientBridge:
    """Constrói e conecta um MCPClientBridge a partir de especificações CLI."""
    bridge = MCPClientBridge()
    for spec in specs:
        display_name = spec
        try:
            name, transport = parse_mcp_client_spec(spec, env_overrides, workspace=workspace)
            display_name = name
            print(
                f"  MCP client '{name}': conectando via {transport.transport_type}...",
                file=sys.stderr,
            )
            bridge.add_connection(name, transport)
            _logger.info(
                "MCP client '%s' conectado via %s",
                name, transport.transport_type,
            )
            print(
                f"  MCP client '{name}': conectado com sucesso",
                file=sys.stderr,
            )
        except Exception as exc:
            _logger.error(
                "Falha ao conectar MCP client '%s': %s", display_name, exc
            )
            print(
                f"  MCP client '{display_name}': FALHA — {exc}",
                file=sys.stderr,
            )
    return bridge


def parse_mcp_client_env_specs(
    specs: list[str] | tuple[str, ...] | None,
) -> dict[str, dict[str, str]] | None:
    """Normaliza specs ``--mcp-client-env`` para overrides por conexão.

    Formato aceito: ``nome=KEY=valor,KEY2=valor2``.
    Entradas inválidas são ignoradas com warning, preservando o bootstrap.
    """
    if not specs:
        return None
    env_overrides: dict[str, dict[str, str]] = {}
    for spec in specs:
        if "=" not in spec:
            _logger.warning("Formato inválido para --mcp-client-env: %r", spec)
            continue
        conn_name, rest = spec.split("=", 1)
        conn_name = conn_name.strip()
        pairs: dict[str, str] = {}
        for raw_part in rest.split(","):
            part = raw_part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                pairs[k.strip()] = v.strip()
        if conn_name and pairs:
            env_overrides[conn_name] = pairs
    return env_overrides or None


def _spec_name(spec: str) -> str:
    """Extrai o nome da conexão de uma spec ``nome=...``."""
    return spec.split("=", 1)[0].strip() if "=" in spec else spec.strip()


def spec_transport_type(spec: str) -> str:
    """Deduz o transporte declarado em uma spec ``nome=...`` sem abrir conexão."""
    rest = spec.split("=", 1)[1].strip() if "=" in spec else ""
    if rest.startswith("http://") or rest.startswith("https://"):
        return "http"
    if ":" in rest:
        return rest.split(":", 1)[0].strip().lower()
    return ""


def merge_specs_by_name(
    existing: list[str] | None, incoming: list[str] | None
) -> list[str]:
    """Combina specs ``nome=...`` mantendo unicidade por nome de conexão.

    Uma spec de ``incoming`` com nome já presente em ``existing`` substitui a
    anterior (mesma conexão reconfigurada); nomes novos são anexados ao final.
    A ordem de ``existing`` é preservada.
    """
    merged = list(existing or [])
    index = {_spec_name(spec): pos for pos, spec in enumerate(merged)}
    for spec in incoming or []:
        name = _spec_name(spec)
        if name in index:
            merged[index[name]] = spec
        else:
            index[name] = len(merged)
            merged.append(spec)
    return merged


def start_mcp_clients(
    *,
    cli_specs: list[str] | None,
    cli_env_specs: list[str] | None,
    store: Any,
    workspace=None,
) -> MCPClientRuntime:
    """Prepara os MCP clients externos e publica o bridge global sem conectar.

    Deve rodar antes da criação do ``QuimeraApp``: o ``ToolExecutor`` encontra
    o bridge (ainda sem sessões) durante o bootstrap e as tools externas passam
    a ser registradas dinamicamente conforme cada handshake completa em
    background — ver :func:`connect_mcp_clients_in_background`. Assim uma
    conexão lenta ou quebrada nunca bloqueia a inicialização da interface; o
    bloco de status do boot e o MCP Hub refletem cada conexão como
    ``pending``/``connecting``/``connected``/``failed``.

    ``store`` é o :class:`~quimera.runtime.mcp.settings.MCPConnectionStore`
    do workspace: catálogo global mais overlay local. Specs vindas da CLI são
    persistidas como conexões locais do workspace (uma de mesmo nome é
    reconfigurada, nunca duplicada) e as conexões que entram na sessão são as
    ativas para este workspace.
    """
    if cli_specs:
        store.add_local(cli_specs, cli_env_specs)
    absorbed = store.normalize()
    if absorbed:
        _logger.info(
            "MCP clients: conexões locais idênticas ao catálogo global viraram ativações: %s",
            ", ".join(absorbed),
        )
    specs, env_specs = store.active_specs()
    if not specs:
        return MCPClientRuntime(enabled=False)

    from quimera.runtime.drivers.tool_schemas import set_bridge_schemas
    from quimera.runtime.tools.mcp_clients import (
        set_bridge as set_mcp_client_bridge,
    )

    env_overrides = parse_mcp_client_env_specs(env_specs)
    bridge = MCPClientBridge()
    for spec in specs:
        name = _spec_name(spec)
        if name:
            bridge.mark_pending(name, spec_transport_type(spec))
    set_mcp_client_bridge(bridge)
    set_bridge_schemas([])

    return MCPClientRuntime(
        enabled=True,
        bridge=bridge,
        specs=tuple(specs),
        env_overrides=env_overrides,
    )


def connect_mcp_clients_in_background(
    runtime: MCPClientRuntime | None,
    *,
    executor: Any,
    workspace=None,
    thread_factory: Callable[..., threading.Thread] = threading.Thread,
) -> list[threading.Thread]:
    """Conecta cada MCP client preparado por :func:`start_mcp_clients` em background.

    Cada conexão ganha uma thread daemon própria, para que um handshake
    travado (ex.: OAuth aguardando o navegador) não atrase as demais. O
    progresso é publicado no bridge; ao conectar, as tools do servidor são
    registradas no ``executor`` via ``refresh_registration`` e aparecem para
    os agentes na próxima chamada ``tools/list``. Falhas ficam no estado da
    conexão com o erro e podem ser refeitas pelo MCP Hub.
    """
    bridge = getattr(runtime, "bridge", None)
    specs = tuple(getattr(runtime, "specs", ()) or ())
    if bridge is None or not specs:
        return []
    env_overrides = getattr(runtime, "env_overrides", None)
    threads: list[threading.Thread] = []
    for spec in specs:
        name = _spec_name(spec) or spec
        thread = thread_factory(
            target=connect_mcp_client_spec,
            args=(bridge, spec),
            kwargs={
                "env_overrides": env_overrides,
                "workspace": workspace,
                "executor": executor,
                "expected_attempt": bridge.prepare_connection(name),
            },
            name=f"quimera-mcp-client-{name}",
            daemon=True,
        )
        thread.start()
        threads.append(thread)
    return threads


def bind_bridge_notices(
    bridge: MCPClientBridge, name: str, transport: MCPTransport
) -> None:
    """Encaminha os avisos do transporte ao estado da conexão no bridge.

    A recuperação da credencial e a autorização OAuth viram estado visível
    (``detail``/``auth_url``). As linhas de erro do stderr já foram para o log
    do app pelo transporte; se o handshake falhar, o resumo chega via
    :class:`MCPConnectError`. Com o callback registrado o transporte também
    deixa de escrever no stderr do processo, o que mantém o chat (Textual ou
    pipe) limpo.
    """

    def _on_notice(kind: str, text: str) -> None:
        if kind == "auth":
            bridge.set_auth_url(name, text, transport=transport)
        elif kind in {"reauthorize", "auth_received", "auth_complete"}:
            bridge.set_auth_progress(name, text, transport=transport)

    transport.set_notice_callback(_on_notice)


def connect_mcp_client_spec(
    bridge: MCPClientBridge,
    spec: str,
    *,
    env_overrides: dict[str, dict[str, str]] | None = None,
    workspace=None,
    executor: Any = None,
    expected_attempt: int | None = None,
) -> bool:
    """Conecta uma spec ao bridge e registra suas tools no executor.

    Nunca propaga exceções: o resultado vai para o estado da conexão no
    bridge (``connected`` ou ``failed`` com o motivo). Retorna True quando a
    conexão está utilizável.
    """
    name = _spec_name(spec) or spec
    if expected_attempt is not None and not bridge._attempt_is_current(name, expected_attempt):
        return False
    try:
        name, transport = parse_mcp_client_spec(
            spec, env_overrides, workspace=workspace
        )
    except Exception as exc:
        _logger.error("MCP client '%s': especificação inválida: %s", name, exc)
        if expected_attempt is None or bridge._attempt_is_current(name, expected_attempt):
            bridge.mark_failed(name, exc, transport=spec_transport_type(spec))
        return False

    bind_bridge_notices(bridge, name, transport)
    try:
        if expected_attempt is None:
            bridge.replace_connection(name, transport)
        else:
            bridge.replace_connection(name, transport, expected_attempt=expected_attempt)
    except MCPConnectSuperseded:
        # Outra tentativa (reconectar/desconectar pelo hub) assumiu; o estado
        # publicado é o dela.
        _logger.info("MCP client '%s': tentativa substituída por outra", name)
        return False
    except Exception as exc:
        # replace_connection já publicou o estado failed/detail.
        _logger.error("Falha ao conectar MCP client '%s': %s", name, exc)
        return False

    if executor is None:
        return True
    from quimera.runtime.tools.mcp_clients import refresh_registration

    try:
        refresh_registration(executor, bridge)
    except Exception as exc:
        _logger.exception("MCP client '%s': falha ao registrar tools", name)
        bridge.mark_failed(name, f"tools não registradas: {exc}")
        return False
    return True
