"""Testes para quimera.runtime.mcp.http_server.MCP_HTTPServer."""
from __future__ import annotations

import io
import json
import os
import queue
import socket
import time
from http.client import HTTPConnection
from unittest.mock import MagicMock, patch

import pytest

from quimera.runtime.mcp import (
    MCP_HTTPServer,
    create_server,
    MCPServer,
)
from quimera.runtime.mcp.http_server import (
    DEFAULT_HTTP_READ_ONLY_TOOLS,
    HTTP_AGENT_TOOLS,
    HTTP_READ_LOCAL_TOOLS,
    _SSEQueueOutput,
)
from quimera.runtime.mcp.session import parse_http_allowed_tools
from quimera.runtime.mcp.oauth import IssuedToken, OAuthClient, OAuthConfig, OAuthProvider
from quimera.runtime.config import ToolRuntimeConfig
from quimera.workspace import Workspace
from quimera.runtime.executor import ToolExecutor
from quimera.runtime.models import ToolResult
from quimera.runtime.workspace_policy import WorkspacePolicy

from tests.helpers import make_mcp_executor as _make_executor
from tests.helpers import make_mcp_server as _make_mcp_server


def _wait_for_server(host: str, port: int, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.5)
            s.connect((host, port))
            s.close()
            return
        except (OSError, ConnectionRefusedError):
            time.sleep(0.05)


class _Response:
    def __init__(self, status: int, headers: dict, data: bytes) -> None:
        self.status = status
        self.headers = headers
        self.data = data

    def header(self, name: str) -> str | None:
        for k, v in self.headers.items():
            if k.lower() == name.lower():
                return v
        return None


def _send_http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict | None = None,
) -> _Response:
    conn = HTTPConnection(host, port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        status = resp.status
        resp_headers = dict(resp.getheaders())
        data = resp.read()
        return _Response(status, resp_headers, data)
    finally:
        conn.close()


def _start_http_server(mcp=None, cors_origins="*") -> MCP_HTTPServer:
    if mcp is None:
        mcp = _make_mcp_server()
    httpd = MCP_HTTPServer(mcp, host="127.0.0.1", port=0, cors_origins=cors_origins)
    httpd.start_background()
    _wait_for_server(httpd.host, httpd.port)
    return httpd


def test_http_background_start_propagates_bind_failure():
    """Falha de bind deve chegar ao chamador, sem thread fantasma."""
    httpd = MCP_HTTPServer(_make_mcp_server(), host="127.0.0.1", port=0)

    with patch(
        "quimera.runtime.mcp.http_server._QuietThreadingHTTPServer",
        side_effect=OSError("address unavailable"),
    ):
        with pytest.raises(RuntimeError, match="Não foi possível iniciar"):
            httpd.start_background()

    assert httpd._thread is None
    assert httpd.httpd is None


def test_http_shutdown_joins_background_thread():
    """Shutdown deve encerrar e recolher a thread do transporte HTTP."""
    httpd = _start_http_server()
    thread = httpd._thread

    httpd.shutdown()

    assert thread is not None
    assert not thread.is_alive()
    assert httpd._thread is None
    assert httpd.httpd is None


def test_connected_clients_exposes_authenticated_http_session():
    """Hub MCP deve enxergar clients de entrada autenticados no HTTP."""
    httpd = MCP_HTTPServer(_make_mcp_server(), host="127.0.0.1", port=0)
    httpd._http_sessions["session-1"] = {
        "oauth_client_id": "client-1",
        "client_info": {"name": "ChatGPT"},
        "oauth_scope": "mcp:agent",
        "http_profile": "agent",
        "initialized": True,
    }

    clients = httpd.connected_clients()

    assert len(clients) == 1
    assert clients[0].session_id == "session-1"
    assert clients[0].client_id == "client-1"
    assert clients[0].client_name == "ChatGPT"
    assert clients[0].scope == "mcp:agent"


def test_revoke_client_authorization_closes_http_and_sse_sessions():
    provider = OAuthProvider(
        OAuthConfig(
            enabled=True,
            clients=(OAuthClient(client_id="chatgpt", client_name="ChatGPT"),),
        )
    )
    httpd = MCP_HTTPServer(
        _make_mcp_server(),
        host="127.0.0.1",
        port=0,
        oauth=provider,
    )
    sse_queue = queue.Queue()
    httpd._http_sessions["session-1"] = {
        "oauth_client_id": "chatgpt",
        "initialized": True,
    }
    httpd._sse_clients["session-1"] = sse_queue

    httpd.revoke_client_authorization("chatgpt")

    assert "session-1" not in httpd._http_sessions
    assert "session-1" not in httpd._sse_clients
    assert sse_queue.get_nowait() is None


def test_known_clients_includes_registered_oauth_client_without_live_session():
    """Hub deve manter client OAuth registrado visível entre sessões HTTP."""
    provider = OAuthProvider(
        OAuthConfig(
            enabled=True,
            clients=(
                OAuthClient(
                    client_id="chatgpt-client",
                    client_name="ChatGPT",
                    scope="mcp:agent",
                ),
            ),
        )
    )
    httpd = MCP_HTTPServer(
        _make_mcp_server(),
        host="127.0.0.1",
        port=0,
        oauth=provider,
    )

    clients = httpd.known_clients()

    assert len(clients) == 1
    assert clients[0].client_id == "chatgpt-client"
    assert clients[0].client_name == "ChatGPT"
    assert clients[0].scope == "mcp:agent"
    assert clients[0].connected is False
    assert clients[0].initialized is False


def test_known_clients_hides_dynamic_client_without_authorization():
    provider = OAuthProvider(OAuthConfig(enabled=True))
    provider._clients["old-grok"] = OAuthClient(
        client_id="old-grok",
        client_name="Grok",
        dynamic=True,
    )
    provider._clients["active-chatgpt"] = OAuthClient(
        client_id="active-chatgpt",
        client_name="ChatGPT",
        dynamic=True,
    )
    provider._access_tokens["access-chatgpt"] = IssuedToken(
        token="access-chatgpt",
        client_id="active-chatgpt",
        scope="mcp",
        resource="",
        expires_at=time.time() + 3600,
    )
    httpd = MCP_HTTPServer(
        _make_mcp_server(),
        host="127.0.0.1",
        port=0,
        oauth=provider,
    )

    clients = httpd.known_clients()

    assert [client.client_id for client in clients] == ["active-chatgpt"]


def _issue_access_token(provider: OAuthProvider, token: str, client_id: str, scope: str = "mcp") -> None:
    provider._access_tokens[token] = IssuedToken(
        token=token,
        client_id=client_id,
        scope=scope,
        resource="",
        expires_at=time.time() + 3600,
    )


def test_http_rejects_authenticated_client_not_active_in_workspace():
    """Token válido não basta: o client precisa estar liberado no workspace (403, sem desafio)."""
    provider = OAuthProvider(
        OAuthConfig(
            enabled=True,
            clients=(
                OAuthClient(client_id="chatgpt-1", client_name="ChatGPT"),
                OAuthClient(client_id="claude-1", client_name="Claude Code"),
            ),
        )
    )
    _issue_access_token(provider, "token-chatgpt", "chatgpt-1")
    _issue_access_token(provider, "token-claude", "claude-1")
    active = {"Claude Code"}
    httpd = MCP_HTTPServer(
        _make_mcp_server(),
        host="127.0.0.1",
        port=0,
        oauth=provider,
        client_access=active.__contains__,
    )
    httpd.start_background()
    _wait_for_server(httpd.host, httpd.port)
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }).encode()
    headers = {"Content-Type": "application/json"}
    try:
        denied = _send_http_request(
            httpd.host, httpd.port, "POST", "/mcp", body=body,
            headers={**headers, "Authorization": "Bearer token-chatgpt"},
        )
        assert denied.status == 403
        assert denied.header("WWW-Authenticate") is None
        error = json.loads(denied.data)["error"]
        assert error["code"] == -32003
        assert "ChatGPT" in error["message"] and "MCP Hub" in error["message"]
        assert httpd._http_sessions == {}

        allowed = _send_http_request(
            httpd.host, httpd.port, "POST", "/mcp", body=body,
            headers={**headers, "Authorization": "Bearer token-claude"},
        )
        assert allowed.status == 200
        assert allowed.header("MCP-Session-Id")

        # A liberação é lida a cada requisição: ativar no Hub vale sem reiniciar.
        active.add("ChatGPT")
        now_allowed = _send_http_request(
            httpd.host, httpd.port, "POST", "/mcp", body=body,
            headers={**headers, "Authorization": "Bearer token-chatgpt"},
        )
        assert now_allowed.status == 200

        # Sem token continua 401 com desafio: autenticação vem antes da liberação.
        anonymous = _send_http_request(httpd.host, httpd.port, "POST", "/mcp", body=body, headers=headers)
        assert anonymous.status == 401
        assert anonymous.header("WWW-Authenticate")
    finally:
        httpd.shutdown()


def test_http_without_client_access_filter_admits_every_authenticated_client():
    provider = OAuthProvider(
        OAuthConfig(enabled=True, clients=(OAuthClient(client_id="grok-1", client_name="Grok"),))
    )
    _issue_access_token(provider, "token-grok", "grok-1")
    httpd = MCP_HTTPServer(_make_mcp_server(), host="127.0.0.1", port=0, oauth=provider)
    assert httpd.client_access is None
    httpd.start_background()
    _wait_for_server(httpd.host, httpd.port)
    try:
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode()
        resp = _send_http_request(
            httpd.host, httpd.port, "POST", "/message", body=body,
            headers={"Content-Type": "application/json", "Authorization": "Bearer token-grok"},
        )
        assert resp.status == 200
    finally:
        httpd.shutdown()


def test_close_client_sessions_closes_only_the_named_clients_and_keeps_tokens():
    provider = OAuthProvider(
        OAuthConfig(
            enabled=True,
            clients=(
                OAuthClient(client_id="chatgpt-1", client_name="ChatGPT"),
                OAuthClient(client_id="chatgpt-2", client_name="ChatGPT"),
                OAuthClient(client_id="grok-1", client_name="Grok"),
            ),
        )
    )
    _issue_access_token(provider, "token-chatgpt", "chatgpt-1")
    httpd = MCP_HTTPServer(_make_mcp_server(), host="127.0.0.1", port=0, oauth=provider)
    closed_queue, kept_queue = queue.Queue(), queue.Queue()
    httpd._http_sessions["s-chatgpt-1"] = {"oauth_client_id": "chatgpt-1", "initialized": True}
    httpd._http_sessions["s-chatgpt-2"] = {"oauth_client_id": "chatgpt-2", "initialized": True}
    httpd._http_sessions["s-grok"] = {"oauth_client_id": "grok-1", "initialized": True}
    httpd._sse_clients["s-chatgpt-1"] = closed_queue
    httpd._sse_clients["s-grok"] = kept_queue

    assert httpd.close_client_sessions(["chatgpt-1", "chatgpt-2", "", None]) == 2

    assert set(httpd._http_sessions) == {"s-grok"}
    assert set(httpd._sse_clients) == {"s-grok"}
    assert closed_queue.get_nowait() is None
    assert kept_queue.empty()
    assert provider.validate_access_token("token-chatgpt") is not None
    assert httpd.close_client_sessions([]) == 0


def test_known_clients_collapses_multiple_sessions_for_same_oauth_client():
    """Hub representa um client OAuth uma vez, mesmo com múltiplas sessões HTTP."""
    provider = OAuthProvider(
        OAuthConfig(
            enabled=True,
            clients=(OAuthClient(client_id="chatgpt", client_name="ChatGPT"),),
        )
    )
    httpd = MCP_HTTPServer(
        _make_mcp_server(),
        host="127.0.0.1",
        port=0,
        oauth=provider,
    )
    httpd._http_sessions["session-a"] = {
        "oauth_client_id": "chatgpt",
        "client_info": {"name": "ChatGPT"},
        "initialized": False,
    }
    httpd._http_sessions["session-b"] = {
        "oauth_client_id": "chatgpt",
        "client_info": {"name": "ChatGPT"},
        "initialized": True,
    }

    clients = httpd.known_clients()

    assert len(clients) == 1
    assert clients[0].client_id == "chatgpt"
    assert clients[0].initialized is True
    assert clients[0].connected is True


def test_http_start_timeout_marks_late_startup_as_abandoned():
    """Servidor que ficar pronto tarde não pode sobreviver ao timeout de startup."""
    httpd = MCP_HTTPServer(_make_mcp_server(), host="127.0.0.1", port=0)
    fake_thread = MagicMock()

    with patch(
        "quimera.runtime.mcp.http_server.threading.Thread",
        return_value=fake_thread,
    ), patch.object(httpd._ready_event, "wait", return_value=False):
        with pytest.raises(TimeoutError, match="não ficou pronto"):
            httpd.start_background()

    assert httpd._startup_abandoned.is_set()
    fake_thread.start.assert_called_once_with()
    fake_thread.join.assert_called_once_with(timeout=1)


# ---------------------------------------------------------------------------
# _SSEQueueOutput
# ---------------------------------------------------------------------------

class TestSSEQueueOutput:
    def test_write_parses_json_and_puts_on_queue(self):
        """Verifica que Test write parses json and puts on queue."""
        q = MagicMock()
        out = _SSEQueueOutput(q)
        out.write('{"jsonrpc":"2.0","id":1,"result":{}}\n')
        q.put_nowait.assert_called_once_with(
            {"jsonrpc": "2.0", "id": 1, "result": {}}
        )

    def test_write_ignores_empty_string(self):
        """Verifica que Test write ignores empty string."""
        q = MagicMock()
        out = _SSEQueueOutput(q)
        out.write("\n")
        q.put_nowait.assert_not_called()

    def test_write_ignores_invalid_json(self):
        """Verifica que Test write ignores invalid json."""
        q = MagicMock()
        out = _SSEQueueOutput(q)
        out.write("not json\n")
        q.put_nowait.assert_not_called()

    def test_flush_does_nothing(self):
        """Verifica que Test flush does nothing."""
        out = _SSEQueueOutput(MagicMock())
        out.flush()


# ---------------------------------------------------------------------------
# GET /health
# ---------------------------------------------------------------------------

class TestHealth:
    def test_health_returns_200_with_status_ok(self):
        """Verifica que Test health returns 200 with status ok."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET", "/health"
            )
            assert resp.status == 200
            body = json.loads(resp.data)
            assert body["status"] == "ok"
            assert "server" in body
        finally:
            httpd.shutdown()

    def test_health_has_cors_headers(self):
        """Verifica que Test health has cors headers."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET", "/health"
            )
            assert resp.header("access-control-allow-origin") == "*"
        finally:
            httpd.shutdown()

    def test_health_returns_json_content_type(self):
        """Verifica que Test health returns json content type."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET", "/health"
            )
            ct = resp.header("content-type") or ""
            assert "application/json" in ct
        finally:
            httpd.shutdown()


# ---------------------------------------------------------------------------
# GET /sse
# ---------------------------------------------------------------------------

class TestSSE:
    def test_sse_returns_200_with_event_stream_content_type(self):
        """Verifica que Test sse returns 200 with event stream content type."""
        httpd = _start_http_server()
        try:
            conn = HTTPConnection(httpd.host, httpd.port, timeout=5)
            conn.request("GET", "/sse")
            resp = conn.getresponse()
            assert resp.status == 200
            ct = resp.getheader("content-type", "")
            assert "text/event-stream" in ct
            resp.close()
            conn.close()
        finally:
            httpd.shutdown()

    def test_sse_has_cors_headers(self):
        """Verifica que Test sse has cors headers."""
        httpd = _start_http_server()
        try:
            conn = HTTPConnection(httpd.host, httpd.port, timeout=5)
            conn.request("GET", "/sse")
            resp = conn.getresponse()
            assert resp.getheader("access-control-allow-origin") == "*"
            resp.close()
            conn.close()
        finally:
            httpd.shutdown()

    def test_sse_sends_endpoint_event(self):
        """Verifica que Test sse sends endpoint event."""
        httpd = _start_http_server()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect((httpd.host, httpd.port))
            s.sendall(b"GET /sse HTTP/1.1\r\nHost: localhost\r\n\r\n")
            chunks = b""
            while True:
                try:
                    data = s.recv(4096)
                    if not data:
                        break
                    chunks += data
                    if b"event: endpoint" in chunks:
                        break
                except socket.timeout:
                    break
            s.close()
            body = chunks.split(b"\r\n\r\n", 1)[-1] if b"\r\n\r\n" in chunks else chunks
            assert b"event: endpoint" in body
            assert b"/message?sessionId=" in body
            assert b"data: http://" not in body
        finally:
            httpd.shutdown()

    def test_sse_sends_keepalive(self):
        """Verifica que Test sse sends keepalive."""
        httpd = _start_http_server()
        try:
            with patch("queue.Queue.get", side_effect=queue.Empty):
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(5)
                s.connect((httpd.host, httpd.port))
                s.sendall(b"GET /sse HTTP/1.1\r\nHost: localhost\r\n\r\n")
                chunks = b""
                deadline = time.time() + 5
                while time.time() < deadline:
                    try:
                        data = s.recv(4096)
                        if not data:
                            break
                        chunks += data
                        if b": keepalive" in chunks:
                            break
                    except socket.timeout:
                        break
                s.close()
                assert b": keepalive" in chunks
        finally:
            httpd.shutdown()


# ---------------------------------------------------------------------------
# OPTIONS
# ---------------------------------------------------------------------------

class TestOptions:
    def test_options_returns_204_with_cors(self):
        """Verifica que Test options returns 204 with cors."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "OPTIONS", "/health"
            )
            assert resp.status == 204
            assert resp.header("access-control-allow-origin") == "*"
            expose_headers = resp.header("access-control-expose-headers") or ""
            assert "MCP-Session-Id" in expose_headers
            methods = resp.header("access-control-allow-methods") or ""
            assert "GET" in methods
        finally:
            httpd.shutdown()

    @patch.dict(os.environ, {"QUIMERA_MCP_HTTP_CORS_ORIGINS": "https://app.example, https://admin.example"})
    def test_cors_uses_configured_origin_allowlist(self):
        """Verifica que Test cors uses configured origin allowlist."""
        httpd = _start_http_server(cors_origins=None)
        try:
            resp = _send_http_request(
                httpd.host,
                httpd.port,
                "OPTIONS",
                "/health",
                headers={"Origin": "https://app.example"},
            )
            assert resp.status == 204
            assert resp.header("access-control-allow-origin") == "https://app.example"
            assert resp.header("vary") == "Origin"
        finally:
            httpd.shutdown()

    @patch.dict(os.environ, {"QUIMERA_MCP_HTTP_CORS_ORIGINS": "https://app.example"})
    def test_cors_omits_unconfigured_origin(self):
        """Verifica que Test cors omits unconfigured origin."""
        httpd = _start_http_server(cors_origins=None)
        try:
            resp = _send_http_request(
                httpd.host,
                httpd.port,
                "OPTIONS",
                "/health",
                headers={"Origin": "https://evil.example"},
            )
            assert resp.status == 204
            assert resp.header("access-control-allow-origin") is None
        finally:
            httpd.shutdown()

    def test_cors_default_is_secure_not_wildcard(self):
        """Verifica que o default CORS é http://127.0.0.1:8080, não *."""
        httpd = MCP_HTTPServer(_make_mcp_server(), host="127.0.0.1", port=0)
        try:
            httpd.start_background()
            _wait_for_server(httpd.host, httpd.port)
            resp = _send_http_request(
                httpd.host, httpd.port, "OPTIONS", "/health",
                headers={"Origin": "http://127.0.0.1:8080"},
            )
            assert resp.header("access-control-allow-origin") == "http://127.0.0.1:8080"
            resp2 = _send_http_request(
                httpd.host, httpd.port, "OPTIONS", "/health",
            )
            assert resp2.header("access-control-allow-origin") is None
        finally:
            httpd.shutdown()


# ---------------------------------------------------------------------------
# POST /message
# ---------------------------------------------------------------------------

class TestMessage:
    def test_ping_returns_pong(self):
        """Verifica que Test ping returns pong."""
        httpd = _start_http_server()
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "ping"
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
            result = json.loads(resp.data)
            assert result["id"] == 1
            assert result["result"] == {}
        finally:
            httpd.shutdown()

    def test_initialize_returns_server_info(self):
        """Verifica que Test initialize returns server info."""
        httpd = _start_http_server()
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {},
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            result = json.loads(resp.data)
            assert result["result"]["protocolVersion"] == MCPServer.PROTOCOL_VERSION
        finally:
            httpd.shutdown()

    def test_message_has_cors_headers(self):
        """Verifica que Test message has cors headers."""
        httpd = _start_http_server()
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "ping"
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.header("access-control-allow-origin") == "*"
        finally:
            httpd.shutdown()

    def test_invalid_json_returns_400(self):
        """Verifica que Test invalid json returns 400."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=b"not json",
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 400
            result = json.loads(resp.data)
            assert result["error"]["code"] == -32700
        finally:
            httpd.shutdown()

    def test_non_dict_body_returns_400(self):
        """Verifica que Test non dict body returns 400."""
        httpd = _start_http_server()
        try:
            body = json.dumps(["not", "a", "dict"]).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
            result = json.loads(resp.data)
            assert isinstance(result, list)
            assert len(result) == 3
            for item in result:
                assert item["error"]["code"] == -32600
        finally:
            httpd.shutdown()

    def test_initialized_notification_no_response(self):
        """Verifica que Test initialized notification no response."""
        httpd = _start_http_server()
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "method": "notifications/initialized"
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 202
            assert resp.data == b""
        finally:
            httpd.shutdown()


# ---------------------------------------------------------------------------
# 404
# ---------------------------------------------------------------------------

class TestNotFound:
    def test_unknown_get_returns_404(self):
        """Verifica que Test unknown get returns 404."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET", "/unknown"
            )
            assert resp.status == 404
        finally:
            httpd.shutdown()

    def test_unknown_post_returns_404(self):
        """Verifica que Test unknown post returns 404."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/unknown",
            )
            assert resp.status == 404
        finally:
            httpd.shutdown()

    def test_404_has_cors_headers(self):
        """Verifica que Test 404 has cors headers."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET", "/nonexistent"
            )
            assert resp.header("access-control-allow-origin") == "*"
        finally:
            httpd.shutdown()


# ---------------------------------------------------------------------------
# SSE integration
# ---------------------------------------------------------------------------

class TestSSEIntegration:
    def test_message_goes_through_sse_channel(self):
        """Verifica que Test message goes through sse channel."""
        httpd = _start_http_server()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect((httpd.host, httpd.port))
            s.sendall(b"GET /sse HTTP/1.1\r\nHost: localhost\r\n\r\n")

            chunks = b""
            while True:
                data = s.recv(4096)
                if not data:
                    break
                chunks += data
                if b"event: endpoint" in chunks:
                    break

            body_part = chunks.decode("utf-8", errors="replace")
            http_body = body_part.split("\r\n\r\n", 1)[-1]
            endpoint_path = None
            for line in http_body.split("\n"):
                if "data:" in line and "/message?" in line:
                    raw = line.split("data:", 1)[-1].strip()
                    from urllib.parse import urlparse
                    parsed = urlparse(raw)
                    endpoint_path = parsed.path + "?" + parsed.query if parsed.query else parsed.path
                    break

            assert endpoint_path, "endpoint_path not found"

            ping_body = json.dumps({
                "jsonrpc": "2.0", "id": 99, "method": "ping"
            }).encode("utf-8")
            conn = HTTPConnection(httpd.host, httpd.port, timeout=5)
            conn.request(
                "POST", endpoint_path,
                body=ping_body,
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            assert resp.status == 202
            resp.read()
            conn.close()

            while True:
                data = s.recv(4096)
                if not data:
                    break
                chunks += data
                if b'"id": 99' in chunks or b'"id":99' in chunks:
                    break

            s.close()
            assert b"event: message" in chunks
            assert b'"id": 99' in chunks or b'"id":99' in chunks
        finally:
            httpd.shutdown()


# ---------------------------------------------------------------------------
# Env var configuration
# ---------------------------------------------------------------------------

class TestEnvConfig:
    @patch.dict(os.environ, {"QUIMERA_MCP_HTTP_HOST": "0.0.0.0",
                              "QUIMERA_MCP_HTTP_PORT": "9090"})
    def test_env_vars_configure_host_and_port(self):
        """Verifica que Test env vars configure host and port."""
        mcp = _make_mcp_server()
        httpd = MCP_HTTPServer(mcp)
        assert httpd.host == "0.0.0.0"
        assert httpd.port == 9090

    @patch.dict(os.environ, {}, clear=True)
    def test_default_host_and_port(self):
        """Verifica que Test default host and port."""
        mcp = _make_mcp_server()
        httpd = MCP_HTTPServer(mcp)
        assert httpd.host == "127.0.0.1"
        assert httpd.port == 8080

    def test_constructor_args_override_env(self):
        """Verifica que Test constructor args override env."""
        os.environ["QUIMERA_MCP_HTTP_HOST"] = "0.0.0.0"
        os.environ["QUIMERA_MCP_HTTP_PORT"] = "9090"
        try:
            mcp = _make_mcp_server()
            httpd = MCP_HTTPServer(mcp, host="10.0.0.1", port=7070)
            assert httpd.host == "10.0.0.1"
            assert httpd.port == 7070
        finally:
            del os.environ["QUIMERA_MCP_HTTP_HOST"]
            del os.environ["QUIMERA_MCP_HTTP_PORT"]


# ---------------------------------------------------------------------------
# create_server helper
# ---------------------------------------------------------------------------

class TestCreateServer:
    def test_create_server_returns_configured_instance(self):
        """Verifica que Test create server returns configured instance."""
        mcp = _make_mcp_server()
        httpd = create_server(mcp, host="127.0.0.1", port=9999)
        assert isinstance(httpd, MCP_HTTPServer)
        assert httpd.host == "127.0.0.1"
        assert httpd.port == 9999
        assert httpd._mcp is mcp

    def test_create_server_uses_defaults(self):
        """Verifica que Test create server uses defaults."""
        mcp = _make_mcp_server()
        httpd = create_server(mcp)
        assert httpd.host == "127.0.0.1"
        assert httpd.port == 8080


# ---------------------------------------------------------------------------
# tools/call via HTTP
# ---------------------------------------------------------------------------

class TestToolsCallHTTP:
    def test_tools_call_no_session_returns_result_synchronously(self):
        """POST /message com tools/call sem sessionId retorna resultado direto (200)."""
        result = ToolResult(ok=True, tool_name="read_file", content="conteudo http")
        executor = _make_executor(call_result=result)
        httpd = _start_http_server(_make_mcp_server(executor))
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "foo.py"}},
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
            result_data = json.loads(resp.data)
            assert result_data["id"] == 1
            assert result_data["result"]["isError"] is False
            assert result_data["result"]["content"][0]["text"] == "conteudo http"
        finally:
            httpd.shutdown()

    def test_tools_call_http_preserves_native_image_content(self):
        image_block = {
            "type": "image",
            "data": "aW1hZ2U=",
            "mimeType": "image/png",
        }
        result = ToolResult(
            ok=True,
            tool_name="read_file",
            content="Screenshot salvo.",
            content_blocks=[image_block],
        )
        httpd = _start_http_server(
            _make_mcp_server(_make_executor(call_result=result))
        )
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "shot.png"}},
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )

            assert resp.status == 200
            result_data = json.loads(resp.data)["result"]
            assert result_data["content"] == [
                {"type": "text", "text": "Screenshot salvo."},
                image_block,
            ]
        finally:
            httpd.shutdown()

    def test_tools_call_http_reusa_preview_do_executor_para_tool_sem_approval(self, tmp_path):
        """POST /message deve acionar o mesmo preview operacional do executor."""
        (tmp_path / "foo.py").write_text("print('ok')\n", encoding="utf-8")
        previews = []
        executor = ToolExecutor(ToolRuntimeConfig(workspace=Workspace(tmp_path)), MagicMock())
        executor.set_tool_preview_callback(lambda name, args: previews.append((name, args)))
        httpd = _start_http_server(_make_mcp_server(executor))
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 101, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "foo.py"}},
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )

            assert resp.status == 200
            result_data = json.loads(resp.data)
            assert result_data["result"]["isError"] is False
            assert previews == [("read_file", {"path": "foo.py"})]
        finally:
            httpd.shutdown()

    def test_tools_call_http_reusa_preview_para_tool_auto_aprovada_por_policy(self, tmp_path):
        """POST /message deve exibir preview para tool auto-aprovada por policy."""
        previews = []
        approval_handler = MagicMock()
        executor = ToolExecutor(
            ToolRuntimeConfig(
                workspace=Workspace(tmp_path),
                workspace_policy=WorkspacePolicy.autonomous(),
            ),
            approval_handler,
        )
        executor.set_tool_preview_callback(
            lambda name, args, metadata=None: previews.append((name, args, metadata))
        )
        httpd = MCP_HTTPServer(
            _make_mcp_server(executor),
            host="127.0.0.1",
            port=0,
            allowed_tools=None,
        )
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 102, "method": "tools/call",
                "params": {"name": "run_shell", "arguments": {"command": "pwd"}},
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )

            assert resp.status == 200
            result_data = json.loads(resp.data)
            assert result_data["result"]["isError"] is False
            assert previews[0][0] == "run_shell"
            assert previews[0][1] == {"command": "pwd"}
            assert previews[0][2]["trusted_context"].transport == "http_mcp"
            assert previews[0][2]["trusted_context"].agent_name == "mcp-http"
            assert approval_handler.approve.call_count == 0
        finally:
            httpd.shutdown()

    def test_tools_call_http_propagates_quimera_run_headers_to_metadata(self, tmp_path):
        (tmp_path / "foo.py").write_text("print('ok')\n", encoding="utf-8")
        previews = []
        executor = ToolExecutor(ToolRuntimeConfig(workspace=Workspace(tmp_path)), MagicMock())
        executor.set_tool_preview_callback(
            lambda name, args, metadata=None: previews.append((name, args, metadata))
        )
        httpd = MCP_HTTPServer(
            _make_mcp_server(executor),
            host="127.0.0.1",
            port=0,
            allowed_tools=None,
        )
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 103, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "foo.py"}},
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Quimera-Agent": "remote-agent",
                    "X-Quimera-Run": "http:run-1",
                    "X-Quimera-Trace": "trace-1",
                    "X-Quimera-Parent-Run": "agentrun:parent",
                },
            )

            assert resp.status == 200
            context = previews[0][2]["trusted_context"]
            state = previews[0][2]["_mcp_state"]
            assert context.agent_name == "remote-agent"
            assert context.run_id == "http:run-1"
            assert context.parent_run_id == "agentrun:parent"
            assert state["trace_id"] == "trace-1"
            assert previews[0][2]["mcp_msg_id"] == 103
        finally:
            httpd.shutdown()


    def test_read_local_profile_excludes_network_tools(self):
        """Verifica que Test read local profile excludes network tools."""
        assert parse_http_allowed_tools("read-local") == HTTP_READ_LOCAL_TOOLS
        assert "inspect_symbols" in HTTP_READ_LOCAL_TOOLS
        assert "list_host_processes" in HTTP_READ_LOCAL_TOOLS
        assert "inspect_host_process" in HTTP_READ_LOCAL_TOOLS
        assert "get_host_memory" in HTTP_READ_LOCAL_TOOLS
        assert "fetch_git_remote" not in HTTP_READ_LOCAL_TOOLS
        assert "search_web" not in HTTP_READ_LOCAL_TOOLS
        assert "fetch_webpage" not in HTTP_READ_LOCAL_TOOLS

    def test_read_profile_keeps_network_read_tools(self):
        """Verifica que Test read profile keeps network read tools."""
        tools = parse_http_allowed_tools("read")
        assert tools == DEFAULT_HTTP_READ_ONLY_TOOLS
        assert "search_web" in tools
        assert "fetch_webpage" in tools

    def test_agent_profile_adds_delegate_without_dangerous_write_or_shell_tools(self):
        """Verifica que Test agent profile adds call agent without dangerous write or shell tools."""
        tools = parse_http_allowed_tools("agent")
        assert tools == HTTP_AGENT_TOOLS
        assert "delegate_task" in tools
        assert "save_memory" in tools
        assert "replace_text" in tools
        assert "fetch_git_remote" in tools
        for blocked in {"run_shell", "exec_command", "write_file", "remove_file", "apply_patch"}:
            assert blocked not in tools

    def test_all_profile_disables_allowlist(self):
        """Verifica que Test all profile disables allowlist."""
        assert parse_http_allowed_tools("all") is None

    def test_tools_list_uses_default_read_only_allowlist(self):
        """Verifica que Test tools list uses default read only allowlist."""
        executor = _make_executor(tool_names=["read_file", "run_shell", "grep_search"])
        httpd = _start_http_server(_make_mcp_server(executor))
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 3, "method": "tools/list",
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
            tool_names = {
                tool["name"] for tool in json.loads(resp.data)["result"]["tools"]
            }
            assert "read_file" in tool_names
            assert "grep_search" in tool_names
            assert "run_shell" not in tool_names
            assert httpd.allowed_tools == DEFAULT_HTTP_READ_ONLY_TOOLS
        finally:
            httpd.shutdown()


    def test_profile_allowlists_filter_http_tools_for_external_clients(self):
        """Verifica que Test profile allowlists filter http tools for external clients."""
        executor = _make_executor(tool_names=[
            "read_file", "grep_search", "inspect_symbols", "search_web", "fetch_webpage",
            "retrieve_memory", "save_memory", "delegate_task", "run_shell", "write_file", "apply_patch",
            "replace_text",
        ])
        cases = {
            "read-local": {"read_file", "grep_search", "inspect_symbols", "retrieve_memory"},
            "read": {"read_file", "grep_search", "inspect_symbols", "search_web", "fetch_webpage", "retrieve_memory"},
            "agent": {"read_file", "grep_search", "inspect_symbols", "search_web", "fetch_webpage", "retrieve_memory", "save_memory", "delegate_task", "replace_text"},
        }
        for profile, expected_subset in cases.items():
            httpd = MCP_HTTPServer(
                _make_mcp_server(executor),
                host="127.0.0.1",
                port=0,
                allowed_tools=parse_http_allowed_tools(profile),
            )
            httpd.start_background()
            _wait_for_server(httpd.host, httpd.port)
            try:
                body = json.dumps({
                    "jsonrpc": "2.0", "id": 33, "method": "tools/list",
                }).encode("utf-8")
                resp = _send_http_request(
                    httpd.host, httpd.port, "POST", "/message",
                    body=body, headers={"Content-Type": "application/json"},
                )
                tool_names = {tool["name"] for tool in json.loads(resp.data)["result"]["tools"]}
                assert expected_subset <= tool_names
                if profile == "read-local":
                    assert "search_web" not in tool_names
                    assert "fetch_webpage" not in tool_names
                if profile != "agent":
                    assert "delegate_task" not in tool_names
                    assert "replace_text" not in tool_names
                assert "run_shell" not in tool_names
                assert "write_file" not in tool_names
                assert "apply_patch" not in tool_names
            finally:
                httpd.shutdown()

    def test_internal_mcp_server_lists_sensitive_tools_without_http_allowlist(self):
        """Verifica que Test internal mcp server lists sensitive tools without http allowlist."""
        executor = _make_executor(tool_names=["read_file", "run_shell", "write_file", "apply_patch"])
        server = _make_mcp_server(executor)
        inp = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 34, "method": "tools/list"}) + "\n")
        out = io.StringIO()

        server.serve(stdin=inp, stdout=out)

        response = json.loads(out.getvalue())
        tool_names = {tool["name"] for tool in response["result"]["tools"]}
        assert {"run_shell", "write_file", "apply_patch"} <= tool_names

    def test_sensitive_internal_tool_calls_still_go_through_tool_policy_and_approval(self, tmp_path):
        """Verifica que Test sensitive internal tool calls still go through tool policy and approval."""
        approval = MagicMock()
        approval.approve.return_value = False
        executor = ToolExecutor(
            ToolRuntimeConfig(workspace=Workspace(tmp_path)),
            approval_handler=approval,
        )
        server = _make_mcp_server(executor)
        inp = io.StringIO(json.dumps({
            "jsonrpc": "2.0",
            "id": 35,
            "method": "tools/call",
            "params": {"name": "run_shell", "arguments": {"command": "pwd"}},
        }) + "\n")
        out = io.StringIO()

        server.serve(stdin=inp, stdout=out)

        approval.approve.assert_called_once()
        response = json.loads(out.getvalue())
        assert response["result"]["isError"] is True
        assert "Execução não aprovada" in response["result"]["content"][0]["text"]

    def test_tools_call_blocks_tools_outside_default_allowlist(self):
        """Verifica que Test tools call blocks tools outside default allowlist."""
        executor = _make_executor(tool_names=["read_file", "run_shell"])
        httpd = _start_http_server(_make_mcp_server(executor))
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "run_shell", "arguments": {"command": "pwd"}},
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
            result = json.loads(resp.data)
            assert result["error"]["code"] == -32602
            assert "Tool not allowed: run_shell" in result["error"]["message"]
            executor.execute.assert_not_called()
        finally:
            httpd.shutdown()

    def test_custom_allowlist_can_expose_run_shell(self):
        """Verifica que Test custom allowlist can expose run shell."""
        executor = _make_executor(tool_names=["read_file", "run_shell"])
        httpd = MCP_HTTPServer(
            _make_mcp_server(executor),
            host="127.0.0.1",
            port=0,
            allowed_tools={"run_shell"},
        )
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 5, "method": "tools/list",
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
            tool_names = {
                tool["name"] for tool in json.loads(resp.data)["result"]["tools"]
            }
            assert tool_names == {"run_shell"}
        finally:
            httpd.shutdown()

    def test_tools_call_no_session_error_result(self):
        """tools/call com erro retorna isError: true (não JSON-RPC error)."""
        result = ToolResult(ok=False, tool_name="read_file", error="Arquivo não encontrado")
        executor = _make_executor(call_result=result)
        httpd = _start_http_server(_make_mcp_server(executor))
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {}},
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
            result_data = json.loads(resp.data)
            assert result_data["result"]["isError"] is True
            assert "Arquivo não encontrado" in result_data["result"]["content"][0]["text"]
        finally:
            httpd.shutdown()

    def test_tools_call_http_preserves_failed_process_content_without_error(self):
        """HTTP MCP não substitui stderr/exit_code por 'Tool execution failed'."""
        content = "exit_code: 7\n\nstderr:\nfalha real"
        result = ToolResult(
            ok=False,
            tool_name="run_shell",
            content=content,
            exit_code=7,
        )
        executor = _make_executor(call_result=result, tool_names=["run_shell"])
        httpd = MCP_HTTPServer(
            _make_mcp_server(executor),
            host="127.0.0.1",
            port=0,
            allowed_tools={"run_shell"},
        )
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "run_shell", "arguments": {"command": "probe"}},
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )

            assert resp.status == 200
            result_data = json.loads(resp.data)
            assert result_data["result"]["isError"] is True
            assert result_data["result"]["content"][0]["text"] == content
            assert result_data["result"]["structuredContent"]["exit_code"] == 7
        finally:
            httpd.shutdown()

    def test_tools_call_via_sse_delivers_result_to_sse_channel(self):
        """tools/call via SSE: resultado chega pelo canal SSE (202 no POST)."""
        import time as _time
        result = ToolResult(ok=True, tool_name="read_file", content="sse result")
        executor = _make_executor(call_result=result)
        mcp = _make_mcp_server(executor)
        httpd = MCP_HTTPServer(mcp, host="127.0.0.1", port=0)
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect((httpd.host, httpd.port))
            s.sendall(b"GET /sse HTTP/1.1\r\nHost: localhost\r\n\r\n")

            # Lê até receber event: endpoint
            chunks = b""
            while b"event: endpoint" not in chunks:
                data = s.recv(4096)
                assert data, "SSE connection closed unexpectedly"
                chunks += data

            body_part = chunks.decode("utf-8", errors="replace")
            http_body = body_part.split("\r\n\r\n", 1)[-1]
            endpoint_path = None
            for line in http_body.split("\n"):
                if "data:" in line and "/message?" in line:
                    from urllib.parse import urlparse
                    raw = line.split("data:", 1)[-1].strip()
                    parsed = urlparse(raw)
                    endpoint_path = parsed.path + "?" + parsed.query
                    break

            assert endpoint_path, "endpoint_path não encontrado"

            # Envia tools/call via POST com sessionId
            call_body = json.dumps({
                "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {}},
            }).encode("utf-8")
            conn = HTTPConnection(httpd.host, httpd.port, timeout=5)
            conn.request("POST", endpoint_path, body=call_body,
                         headers={"Content-Type": "application/json"})
            post_resp = conn.getresponse()
            assert post_resp.status == 202
            post_resp.read()
            conn.close()

            # Aguarda resultado via SSE
            deadline = _time.time() + 5
            while _time.time() < deadline:
                data = s.recv(4096)
                if not data:
                    break
                chunks += data
                if b'"id": 10' in chunks or b'"id":10' in chunks:
                    break

            s.close()
            assert b"event: message" in chunks
            assert b'"id": 10' in chunks or b'"id":10' in chunks
            assert b"sse result" in chunks
        finally:
            httpd.shutdown()


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------

class TestShutdown:
    def test_shutdown_clears_sse_clients(self):
        """Verifica que Test shutdown clears sse clients."""
        mcp = _make_mcp_server()
        httpd = MCP_HTTPServer(mcp, host="127.0.0.1", port=0)
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)

        conn = HTTPConnection(httpd.host, httpd.port, timeout=5)
        conn.request("GET", "/sse")
        conn.getresponse()

        httpd.shutdown()

        assert len(httpd._sse_clients) == 0

    def test_shutdown_without_start_does_not_raise(self):
        """Verifica que Test shutdown without start does not raise."""
        mcp = _make_mcp_server()
        httpd = MCP_HTTPServer(mcp)
        httpd.shutdown()

class TestStreamableHTTP:
    def test_mcp_post_initialize_cria_sessao_e_exige_header_de_versao_depois(self):
        """Verifica que Test mcp post initialize cria sessao e exige header de versao depois."""
        httpd = _start_http_server(_make_mcp_server())
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test"}},
            }).encode("utf-8")
            resp = _send_http_request(httpd.host, httpd.port, "POST", "/mcp", body=body, headers={"Content-Type": "application/json"})
            assert resp.status == 200
            assert resp.header("MCP-Session-Id")
            session_id = resp.header("MCP-Session-Id")
            assert httpd._http_sessions[session_id]["trusted_run_id"].startswith("http:")
            assert httpd._http_sessions[session_id]["trusted_run_id"] != session_id
            assert json.loads(resp.data)["result"]["protocolVersion"] == "2025-11-25"

            bad = _send_http_request(httpd.host, httpd.port, "POST", "/mcp", body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode(), headers={"Content-Type": "application/json", "MCP-Session-Id": resp.header("MCP-Session-Id")})
            assert bad.status == 400

            ok = _send_http_request(httpd.host, httpd.port, "POST", "/mcp", body=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}).encode(), headers={"Content-Type": "application/json", "MCP-Session-Id": resp.header("MCP-Session-Id"), "MCP-Protocol-Version": "2025-11-25"})
            assert ok.status == 200
            assert "tools" in json.loads(ok.data)["result"]
        finally:
            httpd.shutdown()

    def test_mcp_post_tools_call_reusa_preview_do_executor(self, tmp_path):
        """POST /mcp deve acionar preview operacional como /message."""
        (tmp_path / "foo.py").write_text("print('ok')\n", encoding="utf-8")
        previews = []
        executor = ToolExecutor(ToolRuntimeConfig(workspace=Workspace(tmp_path)), MagicMock())
        executor.set_tool_preview_callback(
            lambda name, args, metadata=None: previews.append((name, args, metadata))
        )
        httpd = _start_http_server(_make_mcp_server(executor))
        try:
            init_body = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test"},
                },
            }).encode("utf-8")
            init_resp = _send_http_request(
                httpd.host,
                httpd.port,
                "POST",
                "/mcp",
                body=init_body,
                headers={"Content-Type": "application/json"},
            )
            assert init_resp.status == 200
            session_id = init_resp.header("MCP-Session-Id")
            assert session_id

            call_body = json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "foo.py"}},
            }).encode("utf-8")
            call_resp = _send_http_request(
                httpd.host,
                httpd.port,
                "POST",
                "/mcp",
                body=call_body,
                headers={
                    "Content-Type": "application/json",
                    "MCP-Session-Id": session_id,
                    "MCP-Protocol-Version": "2025-11-25",
                },
            )

            assert call_resp.status == 200
            result_data = json.loads(call_resp.data)
            assert result_data["result"]["isError"] is False
            assert previews[0][0] == "read_file"
            assert previews[0][1] == {"path": "foo.py"}
            assert previews[0][2]["trusted_context"].transport == "http_mcp"
        finally:
            getattr(httpd, "shutdown")()


    def test_mcp_http_nao_aceita_auth_token_estatico_do_mcpserver(self):
        """O auth_token do MCPServer pertence ao socket e não autentica HTTP OAuth."""
        mcp = MCPServer(_make_executor(), auth_token="secret")
        httpd = MCP_HTTPServer(
            mcp,
            host="127.0.0.1",
            port=0,
            oauth=OAuthConfig(enabled=True),
        )
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}).encode()
            denied = _send_http_request(httpd.host, httpd.port, "POST", "/mcp", body=body, headers={"Content-Type": "application/json"})
            assert denied.status == 401
            static_bearer = _send_http_request(httpd.host, httpd.port, "POST", "/mcp", body=body, headers={"Content-Type": "application/json", "Authorization": "Bearer secret"})
            assert static_bearer.status == 401
        finally:
            httpd.shutdown()

    def test_mcp_http_nao_aceita_header_estatico_legado(self):
        """X-Quimera-MCP-Token não deve contornar OAuth."""
        mcp = MCPServer(_make_executor(), auth_token="secret")
        httpd = MCP_HTTPServer(
            mcp,
            host="127.0.0.1",
            port=0,
            oauth=OAuthConfig(enabled=True),
        )
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode()
            via_legacy_header = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json", "X-Quimera-MCP-Token": "secret"},
            )
            assert via_legacy_header.status == 401
        finally:
            httpd.shutdown()

class TestHTTPTrustedSessions:
    def test_message_without_session_does_not_grow_http_sessions(self):
        """Verifica que Test message without session does not grow http sessions."""
        result = ToolResult(ok=True, tool_name="read_file", content="ok")
        executor = _make_executor(call_result=result)
        httpd = _start_http_server(_make_mcp_server(executor))
        try:
            before = len(httpd._http_sessions)
            body = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "foo.py"}},
            }).encode("utf-8")
            for _ in range(5):
                resp = _send_http_request(
                    httpd.host, httpd.port, "POST", "/message",
                    body=body,
                    headers={"Content-Type": "application/json"},
                )
                assert resp.status == 200
            assert len(httpd._http_sessions) == before
        finally:
            httpd.shutdown()

    def test_mcp_rejects_unknown_session_id(self):
        """Verifica que Test mcp rejects unknown session id."""
        httpd = _start_http_server(_make_mcp_server())
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode()
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/mcp",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "MCP-Session-Id": "attacker-session",
                    "MCP-Protocol-Version": "2025-11-25",
                },
            )
            assert resp.status == 404
            assert b"Unknown MCP-Session-Id" in resp.data
        finally:
            httpd.shutdown()

    def test_message_rejects_unknown_session_id(self):
        """Verifica que Test message rejects unknown session id."""
        httpd = _start_http_server(_make_mcp_server())
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode()
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message?sessionId=attacker-session",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 400
            assert b"Unknown sessionId" in resp.data
        finally:
            httpd.shutdown()

    def test_initialize_rejects_client_supplied_session_id(self):
        """Verifica que Test initialize rejects client supplied session id."""
        httpd = _start_http_server(_make_mcp_server())
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/mcp",
                body=body,
                headers={"Content-Type": "application/json", "MCP-Session-Id": "chosen-by-client"},
            )
            assert resp.status == 400
            assert b"must not be sent" in resp.data
        finally:
            httpd.shutdown()


# ---------------------------------------------------------------------------
# OAuth metadata endpoints (OpenAI Secure MCP Tunnel compatibility)
# ---------------------------------------------------------------------------

class TestOAuthMetadata:
    """Testa os endpoints de discovery OAuth exigidos pelo tunnel-client da OpenAI."""

    def test_oauth_protected_resource_returns_200(self):
        """Verifica que Test oauth protected resource returns 200."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-protected-resource/mcp",
            )
            assert resp.status == 200
        finally:
            httpd.shutdown()

    def test_oauth_protected_resource_content_type_is_json(self):
        """Verifica que Test oauth protected resource content type is json."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-protected-resource/mcp",
            )
            ct = resp.header("content-type") or ""
            assert "application/json" in ct
        finally:
            httpd.shutdown()

    def test_oauth_protected_resource_body_has_required_fields(self):
        """Verifica que Test oauth protected resource body has required fields."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-protected-resource/mcp",
                headers={"Host": f"{httpd.host}:{httpd.port}"},
            )
            data = json.loads(resp.data)
            assert "resource" in data
            # authorization_servers é omitido intencionalmente: o Quimera usa
            # Bearer tokens pré-configurados, sem fluxo OAuth.
            assert "authorization_servers" not in data
            assert "bearer_methods_supported" in data
            assert "header" in data["bearer_methods_supported"]
        finally:
            httpd.shutdown()

    def test_oauth_protected_resource_resource_url_ends_with_mcp(self):
        """Verifica que Test oauth protected resource resource url ends with mcp."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-protected-resource/mcp",
                headers={"Host": f"{httpd.host}:{httpd.port}"},
            )
            data = json.loads(resp.data)
            assert data["resource"].endswith("/mcp")
        finally:
            httpd.shutdown()

    def test_oauth_protected_resource_does_not_expose_sensitive_data(self):
        """Verifica que Test oauth protected resource does not expose sensitive data."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-protected-resource/mcp",
            )
            raw = resp.data.decode("utf-8")
            assert "token" not in raw.lower() or "bearer_methods" in raw
            assert "socket" not in raw
            assert "QUIMERA" not in raw
        finally:
            httpd.shutdown()

    def test_oauth_protected_resource_has_cors_headers(self):
        """Verifica que Test oauth protected resource has cors headers."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-protected-resource/mcp",
            )
            assert resp.header("access-control-allow-origin") == "*"
        finally:
            httpd.shutdown()

    def test_oauth_protected_resource_requires_no_auth(self):
        """Discovery endpoints são públicos — não exigem Authorization."""
        mcp = _make_mcp_server()
        mcp._auth_token = "supersecret"
        httpd = MCP_HTTPServer(mcp, host="127.0.0.1", port=0)
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-protected-resource/mcp",
            )
            assert resp.status == 200
        finally:
            httpd.shutdown()

    def test_oauth_authorization_server_returns_200(self):
        """Verifica que Test oauth authorization server returns 200."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-authorization-server",
            )
            assert resp.status == 200
        finally:
            httpd.shutdown()

    def test_oauth_authorization_server_content_type_is_json(self):
        """Verifica que Test oauth authorization server content type is json."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-authorization-server",
            )
            ct = resp.header("content-type") or ""
            assert "application/json" in ct
        finally:
            httpd.shutdown()

    def test_oauth_authorization_server_body_has_required_fields(self):
        """Verifica que Test oauth authorization server body has required fields."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-authorization-server",
                headers={"Host": f"{httpd.host}:{httpd.port}"},
            )
            data = json.loads(resp.data)
            assert "issuer" in data
            # Endpoints OAuth omitidos: Quimera usa Bearer token pré-configurado.
            # Anunciá-los causaria 404 em clientes que tentam auto-seguir o fluxo.
            assert "authorization_endpoint" not in data
            assert "token_endpoint" not in data
            assert "grant_types_supported" not in data
        finally:
            httpd.shutdown()

    def test_oauth_authorization_server_issuer_matches_host(self):
        """Verifica que Test oauth authorization server issuer matches host."""
        httpd = _start_http_server()
        try:
            host_header = f"{httpd.host}:{httpd.port}"
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-authorization-server",
                headers={"Host": host_header},
            )
            data = json.loads(resp.data)
            assert data["issuer"] == f"http://{host_header}"
            assert "authorization_endpoint" not in data
            assert "token_endpoint" not in data
        finally:
            httpd.shutdown()

    def test_oauth_authorization_server_has_cors_headers(self):
        """Verifica que Test oauth authorization server has cors headers."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-authorization-server",
            )
            assert resp.header("access-control-allow-origin") == "*"
        finally:
            httpd.shutdown()

    def test_oauth_authorization_server_requires_no_auth(self):
        """Discovery endpoints são públicos — não exigem Authorization."""
        mcp = _make_mcp_server()
        mcp._auth_token = "supersecret"
        httpd = MCP_HTTPServer(mcp, host="127.0.0.1", port=0)
        httpd.start_background()
        _wait_for_server(httpd.host, httpd.port)
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-authorization-server",
            )
            assert resp.status == 200
        finally:
            httpd.shutdown()

    def test_oauth_authorization_server_does_not_expose_sensitive_data(self):
        """Verifica que Test oauth authorization server does not expose sensitive data."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-authorization-server",
            )
            raw = resp.data.decode("utf-8")
            assert "socket" not in raw
            assert "QUIMERA" not in raw
            data = json.loads(raw)
            # Apenas issuer é publicado; endpoints OAuth omitidos.
            assert "secret" not in data.get("issuer", "")
            assert "Bearer" not in data.get("issuer", "")
        finally:
            httpd.shutdown()

    def test_unknown_wellknown_returns_404(self):
        """Verifica que Test unknown wellknown returns 404."""
        httpd = _start_http_server()
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "GET",
                "/.well-known/oauth-protected-resource/other",
            )
            assert resp.status == 404
        finally:
            httpd.shutdown()


class TestToolSearchDeferralHTTP:
    """tool_deferral=all sobre HTTP: resposta JSON pura deve ser um único objeto.

    Regressão: a notificação ``list_changed`` pós-search_tools era escrita no
    mesmo buffer da resposta em POSTs sem canal SSE, produzindo NDJSON num
    body ``application/json`` (quebra cliente estrito).
    """

    def _real_executor(self, tmp_path) -> ToolExecutor:
        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        config.tool_deferral = "all"
        return ToolExecutor(config, MagicMock())

    def _search_tools_body(self, msg_id: int) -> bytes:
        return json.dumps({
            "jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
            "params": {"name": "search_tools", "arguments": {"names": ["get_host_memory"]}},
        }).encode("utf-8")

    def test_search_tools_sem_sse_devolve_json_unico_sem_notificacao(self, tmp_path):
        """POST /message sem sessão: nada de list_changed concatenado no body."""
        httpd = _start_http_server(MCPServer(self._real_executor(tmp_path)))
        try:
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=self._search_tools_body(1),
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
            assert b"list_changed" not in resp.data
            # json.loads rejeita "Extra data": NDJSON concatenado falharia aqui.
            result_data = json.loads(resp.data)
            assert result_data["id"] == 1
            assert result_data["result"]["isError"] is False
        finally:
            httpd.shutdown()

    def test_search_tools_streamable_mcp_persiste_habilitacao_na_sessao(self, tmp_path):
        """POST /mcp com sessão: body único por request e habilitação durável."""
        httpd = _start_http_server(MCPServer(self._real_executor(tmp_path)))
        try:
            init = _send_http_request(
                httpd.host, httpd.port, "POST", "/mcp",
                body=json.dumps({
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "test"},
                    },
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            assert init.status == 200
            session_headers = {
                "Content-Type": "application/json",
                "MCP-Session-Id": init.header("MCP-Session-Id"),
                "MCP-Protocol-Version": "2025-11-25",
            }

            before = _send_http_request(
                httpd.host, httpd.port, "POST", "/mcp",
                body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode("utf-8"),
                headers=session_headers,
            )
            names = {t["name"] for t in json.loads(before.data)["result"]["tools"]}
            assert "search_tools" in names
            assert "get_host_memory" not in names

            call = _send_http_request(
                httpd.host, httpd.port, "POST", "/mcp",
                body=self._search_tools_body(3),
                headers=session_headers,
            )
            assert call.status == 200
            assert b"list_changed" not in call.data
            call_data = json.loads(call.data)
            assert call_data["result"]["isError"] is False

            # A habilitação fica no estado da sessão: o tools/list seguinte
            # (request HTTP separado) já expõe a tool diferida.
            after = _send_http_request(
                httpd.host, httpd.port, "POST", "/mcp",
                body=json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}).encode("utf-8"),
                headers=session_headers,
            )
            names = {t["name"] for t in json.loads(after.data)["result"]["tools"]}
            assert "get_host_memory" in names
        finally:
            httpd.shutdown()

    def test_progress_token_sem_sse_nao_concatena_notificacao_no_body(self, tmp_path):
        """POST /message com _meta.progressToken: progress é suprimido sem SSE."""
        executor = _make_executor()

        def _execute_with_progress(tool_call, progress_cb=None):
            if progress_cb:
                progress_cb("working")
                progress_cb("almost done")
            return ToolResult(ok=True, tool_name="read_file", content="done")

        executor.execute.side_effect = _execute_with_progress
        httpd = _start_http_server(_make_mcp_server(executor))
        try:
            body = json.dumps({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {
                    "name": "read_file",
                    "arguments": {"path": "foo.py"},
                    "_meta": {"progressToken": "tok-http"},
                },
            }).encode("utf-8")
            resp = _send_http_request(
                httpd.host, httpd.port, "POST", "/message",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
            assert b"notifications/progress" not in resp.data
            result_data = json.loads(resp.data)
            assert result_data["id"] == 7
            assert result_data["result"]["isError"] is False
        finally:
            httpd.shutdown()
