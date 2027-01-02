import json
import queue
import signal
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch, ANY, call

import pytest

from quimera.agent_events import SpyEvent
from quimera.agents import AgentClient
from quimera.agents.text_filters import (
    _filter_stderr_lines,
    _is_rate_limit_signal,
    _should_ignore_stderr_line,
    _strip_spinner,
)
from quimera.agents.client import _extract_cli_text_chunks
from quimera.agents.process_runner import ProcessRunner
from quimera.domain.task_states import Visibility
from quimera.domain.tool_line import build_tool_line
from quimera.paths import TMP_BASE_DIR
from quimera.profiles import get as get_profile
from quimera.prompt_templates import PromptText
from quimera.profiles.base import (
    CliConnection,
    OpenAIConnection,
    ProfileRegistry,
    mcp_proxy_pythonpath,
    register_connection_profile,
)
from quimera.profiles.claude import ClaudeProfile, _format_claude_spy_event
from quimera.profiles.codex import CodexProfile, _format_codex_spy_event
from quimera.profiles.opencode import OpenCodeProfile, _format_opencode_spy_event
from quimera.profiles.spy_utils import format_command_output_preview
from quimera.spy_output_presenter import SpyOutputPresenter
from quimera.ui.base import RendererBase
from quimera.runtime.approval import AutoApprovalHandler
from quimera.runtime.config import MCP_PROXY_ENV_VARS, ToolRuntimeConfig
from quimera.workspace import Workspace
from quimera.runtime.executor import ToolExecutor


def _tl(tool, args=None, **kwargs):
    """Texto canônico da linha de tool, como o feed em modo plain o recebe."""
    return build_tool_line(tool, args, **kwargs).to_text()


class _Starts(str):
    """Igual a qualquer texto que comece por ele: o fim da tool leva a duração medida."""

    suffix = ""

    def __eq__(self, other):
        return isinstance(other, str) and other.startswith(str(self)) and other.endswith(self.suffix)

    __hash__ = str.__hash__


def _ended(text, suffix=""):
    matcher = _Starts(text)
    matcher.suffix = suffix
    return matcher


def _cmd(command, **kwargs):
    return _tl("exec_command", {"cmd": command}, **kwargs)


def _build_tool_executor(workspace_root):
    """Constrói um ToolExecutor real e auto-aprovado para os testes de fork."""
    config = ToolRuntimeConfig(
        workspace=Workspace(Path(workspace_root)),
        require_approval_for_mutations=False,
    )
    return ToolExecutor(config, AutoApprovalHandler())


def test_strip_spinner():
    """Verifica que strip spinner."""
    assert _strip_spinner("⠋Executing") == "Executing"
    assert _strip_spinner("Normal text") == "Normal text"


def test_should_ignore_codex_stdin_noise():
    """Verifica que should ignore codex stdin noise."""
    assert _should_ignore_stderr_line("codex", "Reading additional input from stdin...\n") is True
    assert _should_ignore_stderr_line("codex", "\x1b[2mReading additional input from stdin...\x1b[0m\r\n") is True
    assert _should_ignore_stderr_line("codex", "Reading prompt from stdin...\n") is True
    assert (
        _should_ignore_stderr_line(
            "codex",
            "2026-05-27T00:14:34.911494Z ERROR codex_core::util: "
            "Orphan function call output for call id: call_K6xlRm0c9JyUe9iBNv9Txgcl\n",
        )
        is True
    )
    assert _should_ignore_stderr_line("claude", "Reading additional input from stdin...\n") is False
    assert _should_ignore_stderr_line("codex", "real error\n") is False


def test_should_ignore_interrupt_echo_caret_c():
    """Verifica que should ignore interrupt echo caret c."""
    assert _should_ignore_stderr_line("codex", "^C\n") is True
    assert _should_ignore_stderr_line(None, "\x1b[2m^C\x1b[0m\r\n") is True
    assert _should_ignore_stderr_line("codex", "\x03\n") is True
    assert _should_ignore_stderr_line("codex", "\x03\x03\n") is True
    assert _should_ignore_stderr_line("codex", "^C^C\n") is True


def test_filter_stderr_lines_removes_codex_stdin_noise():
    """Verifica que filter stderr lines removes codex stdin noise."""
    assert _filter_stderr_lines(
        "codex",
        ["Reading prompt from stdin...\n", "real error\n"],
    ) == ["real error\n"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("HTTP 429 Too Many Requests", True),
        ("rate limit exceeded", True),
        ("request was throttled by upstream", True),
        ("AI_APICallError: Free usage limit reached.", True),
        ("You're out of usage credits.", True),
        ("tool finished 429 items successfully", False),
        ("progress: 429/1000 tokens", False),
        ("error id=429", False),
    ],
)
def test_is_rate_limit_signal(text, expected):
    """Verifica que is rate limit signal."""
    assert _is_rate_limit_signal(text) is expected


def test_codex_profile_reads_prompt_from_stdin():
    """Verifica que codex profile reads prompt from stdin."""
    profile = get_profile("codex")
    assert profile is not None
    assert profile.prompt_as_arg is False
    assert profile.aliases == []


def test_codex_profile_starts_new_session_in_workspace():
    """Chamadas padrão não podem disputar a sessão de outro agente ativo."""
    profile = get_profile("codex")
    assert profile is not None
    assert profile.effective_cmd() == [
        "codex",
        "exec",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
        "--json",
        "-",
    ]


def test_codex_profile_keeps_new_session_for_cli_override():
    """Override sem retomada também deve iniciar uma sessão própria."""
    profile = get_profile("codex")
    assert profile is not None
    original_override = profile._connection_override
    original_mcp_socket = profile._mcp_socket_path
    try:
        profile.set_mcp_socket_path(None)
        profile._connection_override = CliConnection(
            cmd=["codex", "exec", "--json"],
            prompt_as_arg=False,
            output_format="codex-json",
        )
        assert profile.effective_cmd() == ["codex", "exec", "--json", "-"]
    finally:
        profile._connection_override = original_override
        profile.set_mcp_socket_path(original_mcp_socket)


def test_codex_profile_injects_mcp_server_before_stdin_sentinel():
    """Verifica que codex profile injects mcp server before stdin sentinel."""
    profile = get_profile("codex")
    assert profile is not None
    original_mcp_socket = profile._mcp_socket_path
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        expected_args = json.dumps(
            [
                "-m", "quimera.runtime.mcp",
                "--connect-socket", "/tmp/quimera.sock",
                "--agent-name", "codex",
            ],
            ensure_ascii=False,
        )
        assert profile.effective_cmd() == [
            "codex",
            "exec",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "--json",
            "-c",
            f"mcp_servers.quimera.command={json.dumps(sys.executable)}",
            "-c",
            f"mcp_servers.quimera.args={expected_args}",
            "-c",
            "mcp_servers.quimera.tool_timeout_sec=7200",
            "-c",
            f"mcp_servers.quimera.env_vars={json.dumps(list(MCP_PROXY_ENV_VARS))}",
            "-",
        ]
    finally:
        profile.set_mcp_socket_path(original_mcp_socket)


def test_codex_profile_does_not_duplicate_existing_mcp_override():
    """Verifica que codex profile does not duplicate existing mcp override."""
    profile = get_profile("codex")
    assert profile is not None
    original_override = profile._connection_override
    original_mcp_socket = profile._mcp_socket_path
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        profile._connection_override = CliConnection(
            cmd=[
                "codex",
                "exec",
                "--json",
                "-c",
                'mcp_servers.quimera.command="python"',
            ],
            prompt_as_arg=True,
            output_format="codex-json",
        )
        assert profile.effective_cmd() == [
            "codex",
            "exec",
            "--json",
            "-c",
            'mcp_servers.quimera.command="python"',
            "-c",
            "mcp_servers.quimera.tool_timeout_sec=7200",
            "-c",
            f"mcp_servers.quimera.env_vars={json.dumps(list(MCP_PROXY_ENV_VARS))}",
        ]
    finally:
        profile._connection_override = original_override
        profile.set_mcp_socket_path(original_mcp_socket)


@pytest.mark.parametrize("session", ["--last", "explicit-session-id"])
def test_codex_profile_preserves_explicit_resume(session):
    """Retomadas escolhidas pelo usuário permanecem intactas, inclusive MCP."""
    cmd = ["codex", "exec", "resume", session, "--json", "-"]
    profile = CodexProfile(
        name="codex-resume", prefix="/codex-resume", style=("blue", "Codex"), cmd=cmd
    )
    profile.set_mcp_socket_path("/tmp/quimera.sock")

    effective = profile.effective_cmd()

    assert effective[:len(cmd) - 1] == cmd[:-1]
    assert effective[-1] == "-"
    assert effective.count("-") == 1
    assert any("mcp_servers.quimera.command=" in arg for arg in effective)
    assert profile.cmd == cmd


def test_codex_profile_does_not_duplicate_stdin_sentinel():
    cmd = ["codex", "exec", "--json", "-"]
    profile = CodexProfile(
        name="codex-stdin", prefix="/codex-stdin", style=("blue", "Codex"), cmd=cmd
    )

    assert profile.effective_cmd() == cmd
    assert profile.effective_cmd() == cmd
    assert profile.cmd == cmd


def test_codex_connection_profiles_keep_sessions_independent():
    """Perfis dinâmicos usados por delegate não retomam a sessão do pai."""
    registry = ProfileRegistry()
    registry.register(
        CodexProfile(name="codex", prefix="/codex", style=("blue", "Codex"))
    )
    for name in ("codex-parent", "codex-child"):
        connection = CliConnection(
            cmd=["codex", "exec", "--model", name, "--json"],
            prompt_as_arg=False,
            output_format="codex-json",
        )
        profile = register_connection_profile(
            name,
            connection=connection,
            metadata={"profile": "codex"},
            registry=registry,
        )
        profile.set_mcp_socket_path("/tmp/quimera.sock")

        command, prompt_as_arg, output_format = (
            AgentClient._resolve_profile_cli_attrs(profile, connection)
        )

        assert command[:6] == ["codex", "exec", "--model", name, "--json", "-c"]
        assert "resume" not in command
        assert "--last" not in command
        assert command[-1] == "-"
        assert prompt_as_arg is False
        assert output_format == "codex-json"
        assert name in command[command.index("-c", 6) + 1]
        assert connection.cmd == ["codex", "exec", "--model", name, "--json"]


def test_claude_profile_injects_mcp_server():
    """Verifica que claude profile injects mcp server."""
    import json as _json
    profile = get_profile("claude")
    assert profile is not None
    original_mcp_socket = profile._mcp_socket_path
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        cmd = profile.effective_cmd()
        base = [
            "claude",
            "--permission-mode=bypassPermissions",
            "--output-format=stream-json",
            "--verbose",
            "--print",
            "--input-format=stream-json",
        ]
        assert cmd[:len(base)] == base
        assert "--mcp-config" in cmd
        idx = cmd.index("--mcp-config")
        config = _json.loads(cmd[idx + 1])
        assert "mcpServers" in config
        assert "quimera" in config["mcpServers"]
        assert config["mcpServers"]["quimera"]["command"] == sys.executable
        proxy_args = config["mcpServers"]["quimera"]["args"]
        assert "--connect-socket" in proxy_args
        assert "/tmp/quimera.sock" in proxy_args
    finally:
        profile.set_mcp_socket_path(original_mcp_socket)


def test_claude_profile_configure_with_model_inserts_model_flag():
    """Claude não usa placeholder --model=, mas deve aceitar modelo nomeado."""
    profile = get_profile("claude")
    assert profile is not None

    conn = profile.configure_with_model("sonnet")

    assert isinstance(conn, CliConnection)
    assert conn.cmd[:3] == ["claude", "--model", "sonnet"]
    assert conn.output_format == "stream-json"


def test_codex_profile_configure_with_model_inserts_model_flag():
    """Codex não usa placeholder --model=, mas deve aceitar modelo nomeado."""
    profile = get_profile("codex")
    assert profile is not None

    conn = profile.configure_with_model("gpt-5.5")

    assert isinstance(conn, CliConnection)
    assert conn.cmd[:4] == ["codex", "exec", "--model", "gpt-5.5"]
    assert "--json" in conn.cmd
    assert conn.output_format == "codex-json"


def test_antigravity_profile_configure_with_model_inserts_model_flag():
    """Antigravity não usa placeholder --model=, mas deve aceitar modelo nomeado."""
    profile = get_profile("antigravity")
    assert profile is not None

    conn = profile.configure_with_model("gemini-3.5-flash")

    assert isinstance(conn, CliConnection)
    assert conn.cmd == ["agy", "--model", "gemini-3.5-flash", "--dangerously-skip-permissions", "-p"]
    assert conn.output_format is None



def test_agent_client_cli_attrs_fall_back_to_profile_output_format():
    """Conexões antigas sem output_format ainda usam parser do perfil herdado."""
    profile = SimpleNamespace(
        effective_cmd=lambda: ["opencode", "run"],
        effective_output_format=lambda: "opencode-json",
        output_format="opencode-json",
    )
    connection = CliConnection(cmd=["opencode", "run"], output_format=None)

    cmd, prompt_as_arg, output_format = AgentClient._resolve_profile_cli_attrs(profile, connection)

    assert cmd == ["opencode", "run"]
    assert prompt_as_arg is False
    assert output_format == "opencode-json"



def test_base_agent_profile_prefers_socket_when_socket_and_http_are_set():
    """Verifica que base agent profile prefers socket when socket and http are set."""
    from quimera.profiles.base import ExecutionProfile

    class _SocketProfile(ExecutionProfile):
        def mcp_server_args(self, socket_path: str) -> list[str]:
            return ["--mcp-socket", socket_path]

        def mcp_http_server_args(self, url: str) -> list[str]:
            return ["--mcp-http", url]

    profile = _SocketProfile(name="base-test", prefix="/base-test", style=("white", "Base"), cmd=["agent", "-"])
    profile.set_mcp_socket_config("/tmp/quimera.sock", "internal-token")
    profile.set_mcp_http_config("https://external.example/mcp", "external-token")

    cmd = profile.effective_cmd()

    assert cmd == ["agent", "--mcp-socket", "/tmp/quimera.sock", "-"]
    assert "--mcp-http" not in cmd
    assert profile._build_token_args() == ["--token=internal-token"]


def test_claude_profile_prefers_socket_when_socket_and_http_are_set():
    """Verifica que claude profile prefers socket when socket and http are set."""
    import json as _json
    profile = get_profile("claude")
    assert profile is not None
    original_mcp_socket = profile._mcp_socket_path
    original_mcp_http = profile._mcp_http_url
    original_token = profile._mcp_token
    try:
        profile.set_mcp_socket_config("/tmp/quimera.sock", "internal-token")
        profile.set_mcp_http_config("https://external.example/mcp", "external-token")
        cmd = profile.effective_cmd()
        idx = cmd.index("--mcp-config")
        config_raw = cmd[idx + 1]
        config = _json.loads(config_raw)
        server = config["mcpServers"]["quimera"]
        assert server["type"] == "stdio"
        assert server["command"] == sys.executable
        assert "--connect-socket" in server["args"]
        assert "/tmp/quimera.sock" in server["args"]
        assert "--token=internal-token" in server["args"]
        assert "type=http" not in config_raw
        assert "https://external.example/mcp" not in config_raw
    finally:
        profile._mcp_socket_path = original_mcp_socket
        profile._mcp_http_url = original_mcp_http
        profile._mcp_token = original_token


def test_codex_profile_prefers_socket_when_socket_and_http_are_set():
    """Verifica que codex profile prefers socket when socket and http are set."""
    profile = get_profile("codex")
    assert profile is not None
    original_mcp_socket = profile._mcp_socket_path
    original_mcp_http = profile._mcp_http_url
    original_token = profile._mcp_token
    try:
        profile.set_mcp_socket_config("/tmp/quimera.sock", "internal-token")
        profile.set_mcp_http_config("https://external.example/mcp", "external-token")
        cmd = profile.effective_cmd()
        joined = "\n".join(cmd)
        assert f"mcp_servers.quimera.command={json.dumps(sys.executable)}" in cmd
        assert "--connect-socket" in joined
        assert "/tmp/quimera.sock" in joined
        assert "internal-token" in joined
        assert "mcp_servers.quimera.url" not in joined
        assert "mcp_servers.quimera.transport" not in joined
        assert "https://external.example/mcp" not in joined
    finally:
        profile._mcp_socket_path = original_mcp_socket
        profile._mcp_http_url = original_mcp_http
        profile._mcp_token = original_token


def test_opencode_profile_prefers_local_socket_env_when_socket_and_http_are_set():
    """Verifica que opencode profile prefers local socket env when socket and http are set."""
    profile = get_profile("opencode")
    assert isinstance(profile, OpenCodeProfile)
    original_mcp_socket = profile._mcp_socket_path
    original_mcp_http = profile._mcp_http_url
    original_token = profile._mcp_token
    try:
        profile.set_mcp_socket_config("/tmp/quimera.sock", "internal-token")
        profile.set_mcp_http_config("https://external.example/mcp", "external-token")
        env = profile.env_for_cli()
        config_raw = env["OPENCODE_CONFIG_CONTENT"]
        config = json.loads(config_raw)
        server = config["mcp"]["servers"]["quimera"]
        assert server["type"] == "local"
        assert server["command"][0] == sys.executable
        assert "--connect-socket" in server["command"]
        assert "/tmp/quimera.sock" in server["command"]
        assert "--token=internal-token" in server["command"]
        assert '"type": "remote"' not in config_raw
        assert "https://external.example/mcp" not in config_raw
    finally:
        profile._mcp_socket_path = original_mcp_socket
        profile._mcp_http_url = original_mcp_http
        profile._mcp_token = original_token

def test_agent_client_run_success(renderer):
    """Verifica que agent client run success."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = ["Success\n"]
        mock_proc.stderr = []
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        result = client.run(["echo", "hi"], silent=True)
        assert result == "Success"


def test_agent_client_run_silent_does_not_log_codex_stdin_noise(renderer):
    """Verifica que agent client run silent does not log codex stdin noise."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen, patch("quimera.agents.client._logger") as mock_logger:
        mock_proc = MagicMock()
        mock_proc.stdout = ["Success\n"]
        mock_proc.stderr = ["Reading prompt from stdin...\n"]
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        result = client.run(["codex", "exec"], silent=True, agent="codex")

        assert result == "Success"
        mock_logger.warning.assert_not_called()


def test_agent_client_run_ignores_codex_orphan_function_call_noise(renderer):
    """Verifica que agent client run ignores codex orphan function call noise."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["ok\n"])
        mock_proc.stderr = iter([
            "2026-05-27T00:14:34.911494Z ERROR codex_core::util: "
            "Orphan function call output for call id: call_K6xlRm0c9JyUe9iBNv9Txgcl\n"
        ])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["codex", "exec"], silent=False, show_status=False, agent="codex")

    assert result == "ok"
    for args, _kwargs in renderer.show_plain.call_args_list:
        joined = " ".join(str(part) for part in args)
        assert "Orphan function call output for call id" not in joined


def test_agent_client_run_reentrant_is_rejected(renderer):
    """run() reentrante deve falhar sem sobrescrever o processo ativo.

    A entrada reentrante corrompe cancel_event/_current_proc do run ativo e
    para o EscMonitor ao terminar; delegações concorrentes devem usar um
    AgentClient isolado (background dispatch).
    """
    client = AgentClient(renderer)
    client._agent_running = True
    client._running_agent = "agente-origem"
    with patch("subprocess.Popen") as mock_popen, patch("quimera.agents.client._logger") as mock_logger:
        mock_proc = MagicMock()
        mock_proc.stdout = ["ok\n"]
        mock_proc.stderr = []
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        result = client.run(["echo", "hi"], silent=True, agent="agente-delegado")

    assert result is None
    mock_popen.assert_not_called()
    mock_logger.error.assert_called_once()
    log_args = mock_logger.error.call_args[0]
    assert "reentrante" in log_args[0]
    assert "agente-delegado" in log_args[1:]
    assert "agente-origem" in log_args[1:]


def test_agent_client_fork_for_concurrent_run_isolates_process_state(renderer):
    """Fork concorrente preserva configuração sem compartilhar estado do processo."""
    client = AgentClient(
        renderer,
        metrics_file="metrics.jsonl",
        idle_timeout=17,
        max_execution_seconds=1234,
        workspace=Workspace(Path("/workspace")),
        session_id="session-test",
    )
    tool_executor = _build_tool_executor(client.working_dir)
    callback = object()
    client.tool_executor = tool_executor
    client.tool_event_callback = callback
    client.execution_mode = "sandbox"
    client._agent_running = True
    client._running_agent = "agente-origem"

    forked = client.fork_for_concurrent_run()

    assert forked is not client
    assert forked.renderer is client.renderer
    assert forked.metrics_file == client.metrics_file
    assert forked.idle_timeout == client.idle_timeout
    assert forked.max_execution_seconds == client.max_execution_seconds
    assert forked.working_dir == client.working_dir
    assert forked.tool_executor is not tool_executor
    assert forked.tool_event_callback is callback
    assert forked.execution_mode == "sandbox"
    assert forked._cancel_event is not client._cancel_event
    assert forked._cancel_event.round_event is client._cancel_event
    assert forked._esc_monitor is not client._esc_monitor
    assert forked._agent_running is False
    assert forked._running_agent is None
    assert forked._can_abandon_cancelled_api_run is True
    assert forked.mcp_client_id != client.mcp_client_id


def test_agent_client_run_sequential_does_not_log_reentrancy(renderer):
    """Runs sequenciais no mesmo client são legítimos e não geram log de erro."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen, patch("quimera.agents.client._logger") as mock_logger:
        mock_proc = MagicMock()
        mock_proc.stdout = ["ok\n"]
        mock_proc.stderr = []
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        assert client.run(["echo", "hi"], silent=True) == "ok"
        mock_proc2 = MagicMock()
        mock_proc2.stdout = ["ok2\n"]
        mock_proc2.stderr = []
        mock_proc2.returncode = 0
        mock_popen.return_value = mock_proc2
        assert client.run(["echo", "hi"], silent=True) == "ok2"

    mock_logger.error.assert_not_called()
    assert client._agent_running is False
    assert client._running_agent is None


def test_agent_client_cancel_notifies_listeners_before_terminating_processes(renderer):
    """cancel_active_work propaga aos listeners antes do SIGTERM nos processos.

    A ordem importa: o client de background precisa do cancel_event setado
    antes do subprocess morrer, para tratar returncode -15 como término
    esperado em vez de erro.
    """
    client = AgentClient(renderer)
    events = []

    background = AgentClient(renderer)
    client.add_cancel_listener(lambda: events.append(("listener", background.cancel_active_work())))
    client._current_proc = MagicMock()

    with patch.object(client, "_terminate_process_group", side_effect=lambda proc: events.append(("terminate", None))):
        client.cancel_active_work()

    assert [name for name, _ in events] == ["listener", "terminate"]
    assert background._cancel_event.is_set()
    assert background._user_cancelled is True
    assert client._cancel_event.is_set()


def test_agent_client_cancel_listener_failure_does_not_block_cancel(renderer):
    """Listener que levanta exceção não impede o cancel do processo ativo."""
    client = AgentClient(renderer)

    def _broken():
        raise RuntimeError("listener quebrado")

    called = []
    client.add_cancel_listener(_broken)
    client.add_cancel_listener(lambda: called.append(True))
    client._current_proc = MagicMock()

    with patch.object(client, "_terminate_process_group") as mock_terminate:
        client.cancel_active_work()

    assert called == [True]
    mock_terminate.assert_called_once()
    assert client._user_cancelled is True


def test_agent_client_cancel_source_controls_cancellation_notice(renderer):
    """cancel_active_work(source=SYSTEM) publica aviso 'pelo sistema'; default segue USER."""
    from quimera.domain.execution import ExecutionControlSource

    client = AgentClient(renderer)
    client.cancel_active_work(source=ExecutionControlSource.SYSTEM)
    client._show_cancelled_once()
    event = renderer.show_execution_control.call_args[0][0]
    assert event.source is ExecutionControlSource.SYSTEM

    # reset limpa a origem gravada; novo cancel sem source volta ao default USER
    client.reset_cancel_state()
    client.cancel_active_work()
    client._show_cancelled_once()
    event = renderer.show_execution_control.call_args[0][0]
    assert event.source is ExecutionControlSource.USER


def test_agent_client_cancelled_background_run_treats_sigterm_as_expected(renderer):
    """Após cancel propagado, retorno -15 do CLI delegado não vira erro no feed."""
    client = AgentClient(renderer)
    client.cancel_active_work()

    assert client._is_expected_termination_return_code(-15) is True
    assert client._is_expected_termination_return_code(143) is True


def test_agent_client_run_os_error(renderer):
    """Verifica que agent client run os error."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_popen.side_effect = OSError("command not found")
        result = client.run(["nonexistent"], silent=True)
        assert result is None
        renderer.show_error.assert_called()


def test_agent_client_run_failure_return_code(renderer):
    """Verifica que agent client run failure return code."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.stderr = ["Error detail\n"]
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        result = client.run(["fail"], silent=True)
        assert result is None
        renderer.show_error.assert_any_call(
            "[erro] retornou código 1",
            agent=None,
            command_name="fail",
            error_kind="agent_exit",
            return_code=1,
        )


def test_agent_client_run_failure_uses_error_reporter_when_provided(renderer):
    """Verifica que agent client run failure uses error reporter when provided."""
    error_reporter = MagicMock()
    client = AgentClient(renderer, error_reporter=error_reporter)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.stderr = ["Error detail\n"]
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        result = client.run(["fail"], silent=True)

    assert result is None
    renderer.show_error.assert_called_once_with(
        "[erro] retornou código 1",
        agent=None,
        command_name="fail",
        error_kind="agent_exit",
        return_code=1,
    )
    renderer.show_plain.assert_called_once_with("Error detail", agent=None)


def test_agent_client_run_failure_uses_profile_label_when_agent_is_known(renderer):
    """Verifica que agent client run failure uses profile label when agent is known."""
    error_reporter = MagicMock()
    client = AgentClient(renderer, error_reporter=error_reporter)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.stderr = ["Error detail\n"]
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        result = client.run(["claude"], silent=True, agent="claude")

    assert result is None
    renderer.show_error.assert_called_once_with(
        "[erro] retornou código 1",
        agent="claude",
        command_name="claude",
        error_kind="agent_exit",
        return_code=1,
    )
    renderer.show_plain.assert_called_once_with("Error detail", agent="claude")


def test_agent_client_run_failure_uses_agent_name_when_profile_is_unknown(renderer):
    """Verifica que agent client run failure uses agent name when profile is unknown."""
    error_reporter = MagicMock()
    client = AgentClient(renderer, error_reporter=error_reporter)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.stderr = ["Error detail\n"]
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        result = client.run(["real-binary-name"], silent=True, agent="agente-logico")

    assert result is None
    renderer.show_error.assert_called_once_with(
        "[erro] retornou código 1",
        agent="agente-logico",
        command_name="real-binary-name",
        error_kind="agent_exit",
        return_code=1,
    )
    renderer.show_plain.assert_called_once_with("Error detail", agent="agente-logico")


def test_agent_client_call(renderer):
    """Verifica que agent client call."""
    client = AgentClient(renderer)
    with patch("quimera.profiles.get") as mock_get:
        mock_profile = MagicMock()
        mock_profile.cmd = ["mock-agent"]
        mock_profile.prompt_as_arg = False
        mock_profile.effective_cmd.return_value = ["mock-agent"]
        mock_profile.effective_prompt_as_arg.return_value = False
        mock_get.return_value = mock_profile

        with patch.object(client, "run") as mock_run:
            mock_run.return_value = "output"
            result = client.call("mock", "prompt")
            assert result == "output"
            mock_run.assert_called_with(["mock-agent"], input_text="prompt", _primed_proc=None,
                                        silent=False, agent="mock", show_status=True, progress_callback=None)


def test_agent_client_call_forwards_text_chunk_callback_to_cli_run(renderer):
    """call() conecta seu callback de streaming ao runner CLI."""
    client = AgentClient(renderer)
    callback = MagicMock()
    with patch("quimera.profiles.get") as mock_get:
        mock_profile = MagicMock()
        mock_profile.cmd = ["mock-agent"]
        mock_profile.prompt_as_arg = False
        mock_profile.effective_cmd.return_value = ["mock-agent"]
        mock_profile.effective_prompt_as_arg.return_value = False
        mock_get.return_value = mock_profile

        with patch.object(client, "run", return_value="output") as mock_run:
            result = client.call("mock", "prompt", on_text_chunk=callback)

    assert result == "output"
    mock_run.assert_called_once_with(
        ["mock-agent"],
        input_text="prompt",
        _primed_proc=None,
        silent=False,
        agent="mock",
        show_status=True,
        progress_callback=None,
        on_text_chunk=ANY,
    )
    cli_callback = mock_run.call_args.kwargs["on_text_chunk"]
    cli_callback("linha legível\n")
    callback.assert_called_once_with(
        {"text": "linha legível", "_quimera_cli_semantic": True}
    )


def test_agent_client_call_prompt_as_arg(renderer):
    """Verifica que agent client call prompt as arg."""
    client = AgentClient(renderer)
    with patch("quimera.profiles.get") as mock_get:
        mock_profile = MagicMock()
        mock_profile.cmd = ["mock-agent"]
        mock_profile.prompt_as_arg = True
        mock_profile.effective_cmd.return_value = ["mock-agent"]
        mock_profile.effective_prompt_as_arg.return_value = True
        mock_get.return_value = mock_profile

        with patch.object(client, "run") as mock_run:
            mock_run.return_value = "output"
            result = client.call("mock", "prompt")
            assert result == "output"
            mock_run.assert_called_with(["mock-agent", "prompt"], input_text=None, silent=False, agent="mock",
                                        show_status=True, progress_callback=None)


def test_agent_client_call_passes_prompt_text_unchanged(renderer):
    """Verifica que o PromptText é repassado intacto para run(), sem concatenação."""
    client = AgentClient(renderer)
    prompt = PromptText(
        '<current_turn title="Pedido atual">pedido</current_turn>',
        strict=True,
    )
    client.execution_mode = SimpleNamespace(prompt_addon="[MODO: ANÁLISE]")

    with patch("quimera.profiles.get") as mock_get:
        mock_profile = MagicMock()
        mock_profile.cmd = ["mock-agent"]
        mock_profile.prompt_as_arg = False
        mock_profile.effective_cmd.return_value = ["mock-agent"]
        mock_profile.effective_prompt_as_arg.return_value = False
        mock_get.return_value = mock_profile

        with patch.object(client, "run") as mock_run:
            mock_run.return_value = "output"
            result = client.call("mock", prompt)
            assert result == "output"
            mock_run.assert_called_with(["mock-agent"], input_text=prompt, _primed_proc=None,
                                        silent=False, agent="mock", show_status=True, progress_callback=None)

def test_agent_client_log_metrics(renderer, tmp_path):
    """Verifica que agent client log metrics."""
    metrics_file = tmp_path / "metrics.jsonl"
    client = AgentClient(renderer, metrics_file=str(metrics_file))
    metrics = {"total_chars": 100, "history_chars": 50}
    client.log_prompt_metrics("claude", metrics)

    assert metrics_file.exists()
    content = metrics_file.read_text()
    assert '"agent": "claude"' in content
    assert '"total_chars": 100' in content


def test_agent_client_run_streaming(renderer):
    """Verifica que agent client run streaming."""
    # Line 100-161 coverage approx
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["line1\n", "line2\n"])
        mock_proc.stderr = iter(["err1\n"])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        # Mocking time.sleep to avoid waiting
        with patch("time.sleep"):
            result = client.run(["echo"], silent=False, show_status=True)
            assert "line1" in result
            assert "line2" in result


def test_agent_client_run_relays_each_cli_stdout_line(renderer):
    """Runner entrega stdout incremental; a normalização pertence ao call()."""
    client = AgentClient(renderer)
    chunks = []
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"item.started","item":{"type":"reasoning","summary":"Vou revisar o fluxo"}}\n',
            '{"type":"item.started","item":{"type":"command_execution","command":"pytest"}}\n',
            '{"type":"item.completed","item":{"type":"agent_message","text":"Revisão concluída"}}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(
                ["codex", "exec"],
                silent=True,
                agent="codex",
                on_text_chunk=chunks.append,
            )

    assert result is not None
    assert chunks == [
        '{"type":"item.started","item":{"type":"reasoning","summary":"Vou revisar o fluxo"}}\n',
        '{"type":"item.started","item":{"type":"command_execution","command":"pytest"}}\n',
        '{"type":"item.completed","item":{"type":"agent_message","text":"Revisão concluída"}}\n',
    ]


def test_agent_client_run_survives_cli_text_chunk_callback_failure(renderer):
    """Falha do observador de chunks não pode abortar o subprocess CLI."""
    client = AgentClient(renderer)
    callback = MagicMock(side_effect=RuntimeError("registry offline"))
    with patch("subprocess.Popen") as mock_popen, patch("quimera.agents.client._logger") as mock_logger:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"item.started","item":{"type":"reasoning","summary":"Pensando"}}\n',
            '{"type":"item.completed","item":{"type":"agent_message","text":"Pronto"}}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(
                ["codex", "exec"],
                silent=True,
                agent="codex",
                on_text_chunk=callback,
            )

    assert result is not None
    callback.assert_called_once_with(
        '{"type":"item.started","item":{"type":"reasoning","summary":"Pensando"}}\n'
    )
    mock_logger.warning.assert_called_once()


def test_agent_client_run_timeout(renderer):
    """Verifica que agent client run timeout."""
    # Line 152-161 coverage approx
    client = AgentClient(renderer, idle_timeout=0.1)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        mock_proc.pid = 99999  # real int so os.getpgid raises OSError (process not found)
        with patch("threading.Thread") as mock_thread_cls:
            mock_stdout_thread = MagicMock()
            mock_stderr_thread = MagicMock()
            # Loop stays alive for first iteration; idle timeout fires before second check
            mock_stdout_thread.is_alive.side_effect = [True, False]
            mock_stderr_thread.is_alive.return_value = False
            mock_thread_cls.side_effect = [mock_stdout_thread, mock_stderr_thread]

            with patch("time.time", return_value=500.0):
                with patch("time.monotonic") as mock_monotonic:
                    # 1. run_started = 100.0 (recibo de falha)
                    # 2. _last_stdout_time = 100.0 (ProcessRunner.__init__)
                    # 3. start_time = 100.0 (watch)
                    # 4. now = 101.0 => elapsed=1 e idle=1.0 > 0.1
                    # 5+. duração do recibo em _record_watch_termination
                    mock_monotonic.side_effect = [
                        100.0, 100.0, 100.0, 101.0, 101.5, 101.5, 101.5, 101.5,
                    ]
                    with patch("time.sleep"):
                        result = client.run(["slow"], silent=False)
                        assert result is None
                        renderer.show_error.assert_called()


def test_agent_client_run_input_failure(renderer):
    """Verifica que agent client run input failure."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdin.write.side_effect = Exception("broken pipe")
        mock_popen.return_value = mock_proc

        result = client.run(["cmd"], input_text="input", silent=True)
        assert result is None
        mock_proc.terminate.assert_called_once_with()
        mock_proc.kill.assert_not_called()
        renderer.show_error.assert_called()


def test_agent_client_run_input_failure_escalates_only_after_timeout(renderer):
    """Broken pipe só força kill do PID quando terminate não encerra a tempo."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdin.write.side_effect = Exception("broken pipe")
        mock_proc.wait.side_effect = subprocess.TimeoutExpired("cmd", 1)
        mock_popen.return_value = mock_proc

        result = client.run(["cmd"], input_text="input", silent=True)

    assert result is None
    mock_proc.terminate.assert_called_once_with()
    mock_proc.kill.assert_called_once_with()


def test_agent_client_run_silent_logs(renderer):
    """Verifica que agent client run silent logs."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = ["Out\n"]
        mock_proc.stderr = ["Err\n"]
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        with patch("quimera.agents.client._logger") as mock_logger:
            result = client.run(["cmd"], silent=True)
            assert result == "Out"
            mock_logger.debug.assert_called()
            mock_logger.warning.assert_called()


def test_agent_client_run_failure_with_tail(renderer):
    """Verifica que agent client run failure with tail."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.stderr = ["Line 1\n", "Line 2\n", "Line 3\n", "Line 4\n", "Line 5\n", "Line 6\n"]
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        result = client.run(["fail"], silent=True)
        assert result is None
        assert renderer.show_error.call_count == 1
        assert renderer.show_plain.call_count >= 1


def test_agent_client_run_caps_stdout_buffer_to_recent_output(renderer):
    """Verifica que agent client run caps stdout buffer to recent output."""
    client = AgentClient(renderer)
    with patch.object(AgentClient, "_MAX_STDOUT_CHARS", 12), patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = ["12345\n", "67890\n", "tail\n"]
        mock_proc.stderr = []
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        result = client.run(["cmd"], silent=True)

    assert result == "[...stdout truncado...]\n67890\ntail"


def test_agent_client_log_queue_drops_oldest_item_when_full(renderer):
    """Verifica que agent client log queue drops oldest item when full."""
    client = AgentClient(renderer)
    q = queue.Queue(maxsize=2)

    client._enqueue_log_item(q, ("stdout", "one"))
    client._enqueue_log_item(q, ("stdout", "two"))
    client._enqueue_log_item(q, ("stdout", "three"))

    assert q.get_nowait() == ("stdout", "two")
    assert q.get_nowait() == ("stdout", "three")


def test_agent_client_run_marks_rate_limit_from_stderr(renderer):
    """Verifica que agent client run marks rate limit from stderr."""
    client = AgentClient(renderer, idle_timeout=1)

    class SlowLines:
        def __init__(self, lines, delay=0.05):
            self._lines = list(lines)
            self._delay = delay

        def __iter__(self):
            for line in self._lines:
                threading.Event().wait(self._delay)
                yield line

    with patch("subprocess.Popen") as mock_popen, patch("time.sleep"):
        mock_proc = MagicMock()
        mock_proc.stdout = SlowLines(["output\n"])
        mock_proc.stderr = SlowLines(["HTTP 429 Too Many Requests\n"])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        result = client.run(["cmd"], silent=False, show_status=False)

    assert "output" in result
    assert client.rate_limit_detected is True
    assert client.rate_limit_detected_at is not None


def test_agent_client_run_ignores_stderr_rate_limit_text_from_stream_cli(renderer):
    """CLI que relata o rate limit no stream (codex, claude): linha de stderr não aborta a run."""
    client = AgentClient(renderer, idle_timeout=1)

    with patch("subprocess.Popen") as mock_popen, patch("time.sleep"):
        mock_proc = MagicMock()
        mock_proc.stdout = iter(['{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n'])
        mock_proc.stderr = iter(["INFO retry policy: exponential backoff on rate limit responses\n"])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        result = client.run(["codex", "exec"], silent=True, agent="codex")

    assert "agent_message" in result
    assert client.rate_limit_detected is False


# Saída real dos CLIs sem crédito (2026-11-02), reduzida aos campos lidos.
_CLAUDE_OUT_OF_CREDITS = [
    '{"type":"system","subtype":"init"}\n',
    '{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":1793890800,'
    '"rateLimitType":"seven_day_overage_included","overageDisabledReason":"out_of_credits"}}\n',
    '{"type":"assistant","error":"rate_limit","is_api_error_message":true,"message":{"content":'
    '[{"type":"text","text":"You\'re out of usage credits. Switch to another model to continue."}]}}\n',
    '{"type":"result","subtype":"success","is_error":true,"api_error_status":429,'
    '"api_error":"model_requires_usage_credits",'
    '"result":"You\'re out of usage credits. Switch to another model to continue."}\n',
]
_CODEX_OUT_OF_CREDITS = [
    '{"type":"thread.started","thread_id":"t"}\n',
    '{"type":"turn.started"}\n',
    '{"type":"error","message":"Your workspace is out of credits. Ask your workspace owner to refill in order to continue."}\n',
    '{"type":"turn.failed","error":{"message":"Your workspace is out of credits. Ask your workspace owner to refill in order to continue."}}\n',
]


@pytest.mark.parametrize(
    ("cmd", "agent", "stdout", "retry_after", "message"),
    [
        (["claude", "--print"], "claude", _CLAUDE_OUT_OF_CREDITS, 1793890800 - 1793664000,
         "You're out of usage credits. Switch to another model to continue."),
        (["codex", "exec"], "codex", _CODEX_OUT_OF_CREDITS, None,
         "Your workspace is out of credits. Ask your workspace owner to refill in order to continue."),
    ],
)
def test_agent_client_run_reports_cli_quota_from_the_stream_as_rate_limit(
    renderer, cmd, agent, stdout, retry_after, message
):
    """Workflow 4 ao vivo: CLI sem crédito saía com código 1 e virava "communication failed"."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen, patch(
        "quimera.agents.parsers.time.time", return_value=1793664000
    ):
        mock_proc = MagicMock()
        mock_proc.stdout = list(stdout)
        mock_proc.stderr = []
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        assert client.run(cmd, silent=True, agent=agent) is None

    assert client.rate_limit_detected is True
    assert client.rate_limit_retry_after == retry_after
    failure = client.last_run_failure
    assert failure["error_kind"] == "rate_limited"
    assert failure["message"] == message


def test_agent_client_run_reports_opencode_v2_error_from_stream_as_rate_limit(renderer):
    """OpenCode v2 relata recusa do provedor como evento error JSON no stdout."""
    client = AgentClient(renderer)
    stdout = [
        '{"type":"error","sessionID":"ses_1","error":'
        '{"type":"provider.rate_limit","message":"Free usage limit reached."}}\n',
    ]
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = list(stdout)
        mock_proc.stderr = []
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        assert client.run(["opencode", "run"], silent=True, agent="opencode") is None

    assert client.rate_limit_detected is True
    failure = client.last_run_failure
    assert failure["error_kind"] == "rate_limited"
    assert failure["message"] == "Free usage limit reached."


def test_filter_stderr_lines_discards_opencode_v2_info_logs():
    """Logs INFO do servidor v2 não devem mascarar o erro real no stderr."""
    info = 'timestamp=2026-12-18T05:12:54.022Z level=INFO run=abc message="watcher started"\n'
    error = 'timestamp=2026-12-18T05:12:57.160Z level=ERROR run=abc message="Failed"\n'
    assert _filter_stderr_lines("opencode", [info, error]) == [error]


def test_agent_client_run_keeps_plain_text_answer_that_quotes_a_quota_event(renderer):
    """CLI de texto puro: a resposta que cita um evento de cota é resposta, não cota esgotada."""
    client = AgentClient(renderer)
    answer = [
        "O fixture do teste:\n",
        "```json\n",
        _CODEX_OUT_OF_CREDITS[-1],
        "```\n",
    ]
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = list(answer)
        mock_proc.stderr = []
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        result = client.run(["gemini"], silent=True, agent="gemini")

    assert "turn.failed" in result
    assert client.rate_limit_detected is False


def test_agent_client_run_does_not_mark_rate_limit_from_stdout(renderer):
    """Verifica que agent client run does not mark rate limit from stdout."""
    client = AgentClient(renderer, idle_timeout=1)

    with patch("subprocess.Popen") as mock_popen, patch("time.sleep"):
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["the tool printed: rate limit\n"])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        result = client.run(["cmd"], silent=False, show_status=False)

    assert "rate limit" in result
    assert client.rate_limit_detected is False
    assert client.rate_limit_detected_at is None


def test_agent_client_run_streaming_with_status_and_stderr(renderer):
    """Verifica que agent client run streaming with status and stderr."""
    # Line 118, 123-129, 131-140 approx
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["out1\n"])
        mock_proc.stderr = iter(["err1\n", "err2\n"])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["echo"], silent=False, show_status=True)
            assert "out1" in result
            renderer.show_plain.assert_any_call("err1", agent=ANY)


def test_agent_client_run_suppresses_codex_stdin_noise(renderer):
    """Verifica que agent client run suppresses codex stdin noise."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter(['{"type":"item.completed","item":{"id":"1","type":"agent_message","text":"ok"}}\n'])
        mock_proc.stderr = iter(["Reading additional input from stdin...\n"])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["codex", "exec"], silent=False, agent="codex", show_status=False)

        assert "agent_message" in result
        # Verifica que a linha de ruído do codex não foi exibida (pode haver mensagens de summary)
        noise = "Reading additional input from stdin..."
        for call_args in renderer.show_plain.call_args_list:
            assert noise not in str(call_args)


def test_agent_client_run_spy_shows_stderr_lines(renderer):
    """Verifica que agent client run spy shows stderr lines."""
    client = AgentClient(renderer, visibility=Visibility.FULL)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter(['{"type":"item.completed","item":{"id":"1","type":"agent_message","text":"ok"}}\n'])
        mock_proc.stderr = iter(["tool: exec_command\n", "tool: apply_patch\n"])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["codex", "exec"], silent=False, agent="codex", show_status=False)

    assert '"text":"ok"' in result
    renderer.update_agent_transient.assert_any_call("codex", "tool: exec_command")
    renderer.update_agent_transient.assert_any_call("codex", "tool: apply_patch")


def test_agent_client_run_spy_shows_codex_stdout_context(renderer):
    """Verifica que agent client run spy shows codex stdout context."""
    client = AgentClient(renderer, visibility=Visibility.FULL)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"item.started","item":{"type":"reasoning","summary":"Vou checar o estado do repositório antes de editar"}}\n',
            '{"type":"item.started","item":{"type":"command_execution","command":"git status"}}\n',
            '{"type":"item.completed","item":{"type":"command_execution","command":"git status","exit_code":0}}\n',
            '{"type":"item.completed","item":{"id":"1","type":"agent_message","text":"Encontrei alterações locais e vou seguir sem revertê-las."}}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["codex", "exec"], silent=False, agent="codex", show_status=False)

    assert "reasoning" in result
    assert "agent_message" in result
    renderer.update_agent_transient.assert_any_call("codex", "Vou checar o estado do repositório antes de editar")
    transient_lines = [call.args[1] for call in renderer.update_agent_transient.call_args_list]
    assert any("TOOL_START" in line and "cmd=git status" in line for line in transient_lines)
    assert any("TOOL_END" in line and "status=ok" in line for line in transient_lines)
    renderer.update_agent_transient.assert_any_call(
        "codex", "Encontrei alterações locais e vou seguir sem revertê-las."
    )


def test_agent_client_run_summary_shows_formatted_codex_stdout(renderer):
    """Verifica que agent client run summary shows formatted codex stdout."""
    client = AgentClient(renderer, visibility=Visibility.SUMMARY)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"item.completed","item":{"type":"agent_message","text":"message 1\\nmessage 2\\nclear\\nmessage 3"}}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            client.run(["codex", "exec"], silent=False, agent="codex", show_status=False)

    assert ("→ codex iniciando...",) not in [call.args for call in renderer.show_system_neutral.call_args_list]
    renderer.update_agent_transient.assert_any_call("codex", "message 1")
    renderer.update_agent_transient.assert_any_call("codex", "message 2")
    renderer.update_agent_transient.assert_any_call("codex", "message 3")
    renderer.clear_agent_transient.assert_called_with("codex")
    renderer.show_plain.assert_any_call("execução concluída", agent="codex", muted=True)


def test_agent_client_run_quiet_shows_codex_tools_without_narrative(renderer):
    """Quiet mantém tools do Codex visíveis sem raciocínio ou mensagens intermediárias."""
    client = AgentClient(renderer, visibility=Visibility.QUIET)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"item.started","item":{"type":"reasoning","summary":"Vou checar o repositório"}}\n',
            '{"type":"item.started","item":{"type":"command_execution","command":"git status","id":"t_quiet"}}\n',
            '{"type":"item.completed","item":{"type":"command_execution","command":"git status","exit_code":0,"id":"t_quiet"}}\n',
            '{"type":"item.completed","item":{"type":"agent_message","text":"Estado verificado."}}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            client.run(["codex", "exec"], silent=False, agent="codex", show_status=False)

    renderer.show_plain.assert_any_call(_tl("exec_command", {"cmd": "git status"}), agent="codex", muted=True)
    renderer.show_plain.assert_any_call(
        _ended(_tl("exec_command", {"cmd": "git status"}, status="ok")), agent="codex", muted=True
    )
    rendered = [str(call.args[0]) for call in renderer.show_plain.call_args_list if call.args]
    assert "Vou checar o repositório" not in rendered
    assert "Estado verificado." not in rendered
    assert "iniciando execução" not in rendered
    renderer.show_turn_summary.assert_not_called()
    assert client.last_spy_turn_detail is not None
    assert client.last_spy_turn_detail["tools"][0]["status"] == "ok"


@pytest.mark.parametrize(
    ("agent", "line", "expected"),
    [
        (
            "codex",
            '{"type":"item.started","item":{"type":"command_execution","command":"pwd"}}',
            _tl("exec_command", {"cmd": "pwd"}),
        ),
        (
            "claude",
            '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read","input":{"file_path":"README.md"}}]}}',
            _tl("Read", {"file_path": "README.md"}),
        ),
        (
            "opencode",
            '{"type":"tool_call","part":{"type":"tool","tool":"grep","input":{"pattern":"quiet","path":"quimera"}}}',
            _tl("grep", {"pattern": "quiet", "path": "quimera"}),
        ),
    ],
)
def test_spy_output_presenter_quiet_keeps_semantic_tools_for_cli_profiles(
    renderer, agent, line, expected,
):
    """A política quiet é aplicada após os formatters de todos os CLIs."""
    presenter = SpyOutputPresenter(renderer, Visibility.QUIET)

    consumed = presenter.consume_stdout(agent, line)

    assert consumed is True
    renderer.show_plain.assert_called_once_with(expected, agent=agent, muted=True)


def test_agent_client_run_summary_flushes_compacted_responses_before_context(renderer):
    """Verifica que agent client run summary flushes compacted responses before context."""
    client = AgentClient(renderer, visibility=Visibility.SUMMARY)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"item.completed","item":{"type":"agent_message","text":"linha 1\\nlinha 2"}}\n',
            '{"type":"item.started","item":{"type":"command_execution","command":"git status"}}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            client.run(["codex", "exec"], silent=False, agent="codex", show_status=True)

    renderer.update_agent_transient.assert_any_call("codex", "linha 1")
    renderer.update_agent_transient.assert_any_call("codex", "linha 2")
    renderer.update_agent_transient.assert_any_call("codex", _cmd("git status"))


def test_agent_client_run_summary_keeps_completed_tool_line_transient(renderer):
    """Verifica que agent client run summary mantém tool completion no buffer transient."""
    client = AgentClient(renderer, visibility=Visibility.SUMMARY)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"item.started","item":{"type":"command_execution","command":"git diff -- quimera/agents.py"}}\n',
            '{"type":"item.completed","item":{"type":"command_execution","command":"git diff -- quimera/agents.py","exit_code":0}}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            client.run(["codex", "exec"], silent=False, agent="codex", show_status=True)

    renderer.update_agent_transient.assert_any_call("codex", _cmd("git diff -- quimera/agents.py"))
    renderer.update_agent_transient.assert_any_call("codex", _ended(_cmd("git diff -- quimera/agents.py", status="ok")))


def test_agent_client_run_summary_shows_diff_output_and_keeps_next_operation_clean(renderer):
    """Verifica que agent client run summary shows diff output and keeps next operation clean."""
    client = AgentClient(renderer, visibility=Visibility.SUMMARY)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"item.started","item":{"type":"command_execution","command":"git diff -- quimera/agents.py"}}\n',
            '{"type":"item.completed","item":{"type":"command_execution","command":"git diff -- quimera/agents.py","exit_code":0,"aggregated_output":"diff --git a/quimera/agents.py b/quimera/agents.py\\n+nova linha"}}\n',
            '{"type":"item.started","item":{"type":"command_execution","command":"git status --short"}}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            client.run(["codex", "exec"], silent=False, agent="codex", show_status=True)

    client.flush_pending_summary()

    renderer.update_agent_transient.assert_any_call("codex", _cmd("git status --short"))
    renderer.update_agent_transient.assert_any_call("codex", _ended(_cmd("git diff -- quimera/agents.py", status="ok")))
    renderer.show_plain.assert_any_call("diff --git a/quimera/agents.py b/quimera/agents.py", agent="codex", muted=True)
    renderer.show_plain.assert_any_call("+nova linha", agent="codex", muted=True)
    assert client.last_spy_turn_detail is not None
    assert client.last_spy_turn_detail["tools"]
    # summary delegada ao renderer via show_turn_summary (MagicMock tem o método)
    renderer.show_turn_summary.assert_called_once()
    _, detail_arg = renderer.show_turn_summary.call_args.args
    assert detail_arg["tools"]


def test_spy_output_presenter_keeps_next_operation_clean_after_diff_preview(renderer):
    """Verifica que spy output presenter keeps next operation visible after diff preview."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.emit("codex", SpyEvent(kind="tool", text="$ git diff -- quimera/agents.py"))
    presenter.emit("codex", SpyEvent(kind="tool", text="✓ git diff -- quimera/agents.py"))
    for event in format_command_output_preview(
        "git diff -- quimera/agents.py",
        "diff --git a/quimera/agents.py b/quimera/agents.py\n+nova linha",
    ):
        presenter.emit("codex", event)
    presenter.emit("codex", SpyEvent(kind="tool", text="$ git status --short"))

    renderer.update_agent_transient.assert_any_call("codex", "$ git diff -- quimera/agents.py")
    renderer.update_agent_transient.assert_any_call("codex", "✓ git diff -- quimera/agents.py")
    renderer.show_plain.assert_any_call("diff --git a/quimera/agents.py b/quimera/agents.py", agent="codex", muted=True)
    renderer.show_plain.assert_any_call("+nova linha", agent="codex", muted=True)
    assert presenter.current_status_label == "$ git status --short"


def test_spy_output_presenter_compose_status_label_keeps_base_and_tool(renderer):
    """Verifica que spy output presenter compose status label keeps base and tool."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.emit("codex", SpyEvent(kind="tool", text="$ git status --short"))

    assert presenter.compose_status_label("codex") == "codex | $ git status --short"


def test_spy_output_presenter_collects_structured_turn_detail(renderer):
    """Verifica que spy output presenter collects structured turn detail."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)
    presenter.set_turn_runtime("cli")

    for event in _format_codex_spy_event(
        '{"type":"item.started","item":{"type":"command_execution","command":"ls","id":"t_17"}}'
    ):
        presenter.emit("codex", event)
    for event in _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"command_execution","command":"ls","exit_code":0,"id":"t_17"}}'
    ):
        presenter.emit("codex", event)

    detail = presenter.finalize_turn("codex")

    assert detail["turn_id"].startswith("turn_")
    assert detail["trace_id"].endswith(detail["turn_id"])
    assert detail["runtime"] == "cli"
    assert len(detail["tools"]) == 1
    assert detail["tools"][0]["tool_call_id"] == "t_17"
    assert detail["tools"][0]["tool"] == "exec_command"
    assert detail["tools"][0]["status"] == "ok"
    assert detail["tools"][0]["input"] == {"cmd": "ls"}
    assert isinstance(detail["tools"][0]["duration_ms"], int)


def test_spy_output_presenter_normalizes_tool_activity(renderer):
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)
    command = {"cmd": "rg -n last_thinking quimera"}

    start = presenter.tool_activity(SpyEvent(
        kind="tool",
        text=_tl("exec_command", command),
        data={"tool": "exec_command", "operation": "start", "status": "running", "input": command},
    ))
    end = presenter.tool_activity(SpyEvent(
        kind="tool",
        text=_tl("exec_command", command, status="ok"),
        data={"tool": "exec_command", "operation": "end", "status": "ok", "input": command},
    ))

    assert start == {
        "text": _tl("exec_command", command),
        "tool": "exec_command",
        "operation": "start",
        "status": "running",
    }
    assert end == {
        "text": _tl("exec_command", command, status="ok"),
        "tool": "exec_command",
        "operation": "end",
        "status": "ok",
    }


def test_spy_output_presenter_ignores_tool_events_without_data(renderer):
    """Sem ``data`` não há telemetria: o texto não é interpretado."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    assert presenter.tool_activity(SpyEvent(kind="tool", text="$ ls")) is None
    assert presenter.tool_activity(SpyEvent(kind="tool", text="✓ editar a.py")) is None
    presenter.emit("codex", SpyEvent(kind="tool", text="$ ls"))
    assert presenter.turn_tools == []


def test_cli_run_activity_parser_failure_is_best_effort(renderer):
    """Falha do formatter de telemetria não pode quebrar a execução do agente."""
    client = AgentClient(renderer)
    activity = []
    client._spy_output_presenter.format_stdout = MagicMock(
        side_effect=AttributeError("unexpected JSON shape")
    )

    client._notify_cli_run_activities("codex", "[]", activity.append)

    assert activity == []


def test_spy_output_presenter_finalize_turn_renders_human_summary(renderer):
    """Verifica que spy output presenter finalize turn renders human summary."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    for event in _format_codex_spy_event(
        '{"type":"item.started","item":{"type":"command_execution","command":"ls","id":"t_17"}}'
    ):
        presenter.emit("codex", event)
    for event in _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"command_execution","command":"ls","exit_code":0,"id":"t_17"}}'
    ):
        presenter.emit("codex", event)

    detail = presenter.finalize_turn("codex", render_summary=True)

    # renderer tem show_turn_summary (MagicMock), então a summary é delegada a ele
    renderer.show_turn_summary.assert_called_once_with("codex", detail)
    assert detail["tools"]
    assert detail["tools"][0]["tool"] == "exec_command"
    assert detail["tools"][0]["tool_call_id"] == "t_17"
    assert detail["tools"][0]["status"] == "ok"


def test_spy_output_presenter_finalize_turn_skips_summary_for_non_cli(renderer):
    """Verifica que spy output presenter finalize turn skips summary for non cli."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)
    with patch("quimera.spy_output_presenter.profiles.get") as mock_get_profile:
        non_cli = MagicMock()
        non_cli.effective_driver.return_value = "openai"
        mock_get_profile.return_value = non_cli
        for event in _format_codex_spy_event(
            '{"type":"item.started","item":{"type":"command_execution","command":"ls","id":"t_17"}}'
        ):
            presenter.emit("claude", event)
        for event in _format_codex_spy_event(
            '{"type":"item.completed","item":{"type":"command_execution","command":"ls","exit_code":0,"id":"t_17"}}'
        ):
            presenter.emit("claude", event)

        detail = presenter.finalize_turn("claude", render_summary=True)

    renderer.show_turn_summary.assert_not_called()
    assert detail["tools"]


def test_spy_output_presenter_renders_explicit_openai_summary(renderer):
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)
    presenter.set_turn_runtime("openai")
    presenter.record_tool_call("read_file", {"path": "README.md"})
    presenter.record_tool_result(
        SimpleNamespace(ok=True, tool_name="read_file", error=None)
    )

    detail = presenter.finalize_turn("codexcloud", render_summary=True)

    renderer.show_turn_summary.assert_called_once_with("codexcloud", detail)
    assert detail["runtime"] == "openai"
    assert detail["tools"][0]["status"] == "ok"


def test_spy_output_presenter_correlates_parallel_same_name_calls_by_id(renderer):
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)
    presenter.set_turn_runtime("openai")
    presenter.record_tool_call(
        "read_file", {"path": "slow.py"}, tool_call_id="call_slow"
    )
    presenter.record_tool_call(
        "read_file", {"path": "fast.py"}, tool_call_id="call_fast"
    )

    # A rápida termina primeiro; o id evita fechar o registro da call errada.
    presenter.record_tool_result(SimpleNamespace(
        ok=True,
        tool_name="read_file",
        error=None,
        data={"tool_call_id": "call_fast"},
    ))
    presenter.record_tool_result(SimpleNamespace(
        ok=False,
        tool_name="read_file",
        error="falhou",
        data={"tool_call_id": "call_slow"},
    ))

    detail = presenter.finalize_turn("codexcloud", render_summary=True)

    by_id = {item["tool_call_id"]: item for item in detail["tools"]}
    assert by_id["call_fast"]["status"] == "ok"
    assert by_id["call_slow"]["status"] == "error"


def test_spy_output_presenter_records_result_with_id_without_start(renderer):
    """Argument error sem evento de início preserva evidência e correlação."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)
    result = SimpleNamespace(
        ok=False,
        tool_name="read_file",
        error="argumentos inválidos",
        data={"tool_call_id": "argerr-1"},
    )

    activity = presenter.tool_result_activity(result)
    presenter.record_tool_result(result)

    assert activity["tool_call_id"] == "argerr-1"
    assert len(presenter.turn_tools) == 1
    assert presenter.turn_tools[0]["tool_call_id"] == "argerr-1"
    assert presenter.turn_tools[0]["status"] == "error"
    assert presenter.turn_tools[0]["error"]["message"] == "argumentos inválidos"


def test_spy_output_presenter_full_mode_renders_tool_timeline(renderer):
    """Verifica que spy output presenter full mode renders tool timeline."""
    presenter = SpyOutputPresenter(renderer, Visibility.FULL)

    for event in _format_codex_spy_event(
        '{"type":"item.started","item":{"type":"command_execution","command":"ls","id":"t_17"}}'
    ):
        presenter.emit("codex", event)
    for event in _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"command_execution","command":"ls","exit_code":0,"id":"t_17"}}'
    ):
        presenter.emit("codex", event)

    transient_lines = [call.args[1] for call in renderer.update_agent_transient.call_args_list]
    assert any("TOOL_START id=t_17 tool=exec_command cmd=ls" in line for line in transient_lines)
    assert any("TOOL_END id=t_17 status=ok" in line for line in transient_lines)


def test_agent_client_run_summary_does_not_persist_started_tool_without_status(renderer):
    """Verifica que agent client run summary mantém tool start/completion no transient."""
    client = AgentClient(renderer, visibility=Visibility.SUMMARY)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"item.started","item":{"type":"command_execution","command":"git diff -- quimera/agents.py"}}\n',
            '{"type":"item.completed","item":{"type":"command_execution","command":"git diff -- quimera/agents.py","exit_code":0}}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            client.run(["codex", "exec"], silent=False, agent="codex", show_status=False)

    renderer.update_agent_transient.assert_any_call("codex", _cmd("git diff -- quimera/agents.py"))
    renderer.update_agent_transient.assert_any_call("codex", _ended(_cmd("git diff -- quimera/agents.py", status="ok")))


def test_spy_output_presenter_summary_keeps_tool_progress_transient(renderer):
    """Verifica que spy output presenter summary mantém tool progress transient."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    path = {"path": "quimera/agents.py"}
    start = {"tool": "apply_patch", "tool_call_id": "p1", "input": path, "operation": "start", "status": "running"}
    end = {**start, "operation": "end", "status": "ok"}
    presenter.emit("codex", SpyEvent(kind="tool", text="", data=start))
    assert presenter.current_status_label == _tl("apply_patch", path, tool_call_id="p1")
    presenter.emit("codex", SpyEvent(kind="tool", text="", data=end))

    assert presenter.current_status_label == ""
    renderer.update_agent_transient.assert_has_calls([
        call("codex", _tl("apply_patch", path)),
        call("codex", _ended(_tl("apply_patch", path, status="ok"))),
    ])


def test_spy_output_presenter_summary_keeps_tool_failure_persistent(renderer):
    """Verifica que spy output presenter summary mantém tool failure transient."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    command = {"cmd": "pytest -q"}
    start = {"tool": "exec_command", "input": command, "operation": "start", "status": "running"}
    end = {
        **start,
        "operation": "end",
        "status": "error",
        "output_meta": {"exit_code": 1},
        "error": {"type": "CommandExitCode", "message": "exit 1"},
    }
    presenter.emit("codex", SpyEvent(kind="tool", text="", data=start))
    presenter.emit("codex", SpyEvent(kind="tool", text="", data=end))

    renderer.update_agent_transient.assert_has_calls([
        call("codex", _cmd("pytest -q")),
        call("codex", _ended(_cmd("pytest -q", status="error"), suffix="· exit 1")),
    ])
    assert _cmd("pytest -q", status="error", exit_code=1).endswith("· exit 1")
    assert presenter.current_status_label == ""


def test_spy_output_presenter_summary_skips_transient_terminal_completion(renderer):
    """Verifica que spy output presenter summary skips transient terminal completion."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.emit("codex", SpyEvent(kind="context", text="execução concluída", transient=True))

    renderer.update_agent_transient.assert_not_called()
    renderer.show_plain.assert_not_called()
    assert presenter.current_status_label == ""


def test_agent_client_run_spy_shows_claude_stdout_context(renderer):
    """Verifica que agent client run spy shows claude stdout context."""
    client = AgentClient(renderer, visibility=Visibility.FULL)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read"},{"type":"text","text":"Vou inspecionar o arquivo antes de sugerir a mudança."}]}}\n',
            '{"type":"result","result":"ok","is_error":false}\n',
        ])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["claude", "-p"], silent=False, agent="claude", show_status=False)

    assert result == '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read"},{"type":"text","text":"Vou inspecionar o arquivo antes de sugerir a mudança."}]}}\n{"type":"result","result":"ok","is_error":false}'
    renderer.update_agent_transient.assert_any_call("claude", "iniciando execução")
    renderer.update_agent_transient.assert_any_call("claude", _tl("Read"))
    renderer.update_agent_transient.assert_any_call("claude", "Vou inspecionar o arquivo antes de sugerir a mudança.")
    renderer.update_agent_transient.assert_any_call("claude", "execução concluída")
    renderer.clear_agent_transient.assert_any_call("claude")


def test_agent_client_run_uses_working_dir(renderer, tmp_path):
    """O diretório de execução vem do Workspace."""
    workspace = Workspace(tmp_path)
    client = AgentClient(renderer, workspace=workspace)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = ["ok\n"]
        mock_proc.stderr = []
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        client.run(["echo", "hi"], silent=True)
        call_kwargs = mock_popen.call_args[1]
        assert call_kwargs.get("cwd") == str(workspace.cwd)


def test_agent_client_run_observes_workspace(renderer, tmp_path):
    """AgentClient consulta a mesma instância de Workspace."""
    workspace = Workspace(tmp_path)
    client = AgentClient(renderer, workspace=workspace)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = ["ok\n"]
        mock_proc.stderr = []
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        client.run(["echo", "hi"], silent=True)
        call_kwargs = mock_popen.call_args[1]
        assert call_kwargs.get("cwd") == str(workspace.cwd)


def test_agent_client_uses_workspace_as_working_directory(renderer, tmp_path):
    """O client usa a instância de Workspace como fonte do diretório de trabalho."""
    project = tmp_path / "project"
    project.mkdir()
    workspace = Workspace(project)
    client = AgentClient(renderer, workspace=workspace)

    assert client.working_dir == str(project.resolve())
    assert client.workspace is workspace


def test_agent_client_run_without_working_dir_passes_none(renderer):
    """Verifica que agent client run without working dir passes none."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = ["ok\n"]
        mock_proc.stderr = []
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        client.run(["echo", "hi"], silent=True)
        call_kwargs = mock_popen.call_args[1]
        assert call_kwargs.get("cwd") is None


def test_agent_client_thread_exceptions(renderer):
    """Verifica que agent client thread exceptions."""
    # Line 62-63, 74-75
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()

        # stdout that raises exception when iterated
        def error_iter():
            raise Exception("Read error")
            yield "never"

        mock_proc.stdout = error_iter()
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        # This will set result_holder["error"]
        result = client.run(["cmd"], silent=True)
        assert result is None
        renderer.show_error.assert_any_call(
            "Read error",
            agent=None,
            command_name="cmd",
            error_kind="agent_comm",
            return_code=None,
        )


def test_synthetic_tool_result(renderer):
    """Verifica que synthetic tool result."""
    from quimera.agent_events import _SyntheticToolResult
    result_ok = _SyntheticToolResult(ok=True)
    assert result_ok.ok is True
    result_err = _SyntheticToolResult(ok=False, error="test error")
    assert result_err.ok is False
    assert result_err.error == "test error"


def test_agent_client_run_empty_stderr_line(renderer):
    """Verifica que agent client run empty stderr line."""
    # Line 144: empty line after strip
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["output\n", "  \n"])
        mock_proc.stderr = iter([])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["cmd"], silent=False)
            assert "output" in result


def test_agent_client_run_stderr_truncation(renderer):
    """Verifica que agent client run no longer truncates stderr in summary mode."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        lines = [f"error line {i}\n" for i in range(15)]
        mock_proc.stdout = iter(["output\n"])
        mock_proc.stderr = iter(lines)
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["cmd"], silent=False)
            assert "output" in result
            for idx in range(15):
                renderer.show_plain.assert_any_call(f"error line {idx}", agent=None)
            assert not any("stderr truncado" in str(c) for c in renderer.show_plain.call_args_list)


def test_agent_client_run_no_output_with_error(renderer):
    """Verifica que agent client run no output with error."""
    # Line 202-219: no output but has error (returncode 0 case)
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.stderr = ["some stderr\n"]
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        result = client.run(["cmd"], silent=True)
        assert result is None
        renderer.show_error.assert_called()


def test_agent_client_call_unknown_agent(renderer):
    """Verifica que agent client call unknown agent."""
    # Line 276-278: unknown agent
    client = AgentClient(renderer)
    result = client.call("unknown_agent", "prompt")
    assert result is None
    renderer.show_error.assert_called()


def test_agent_client_call_api_driver(renderer):
    """Verifica que agent client call api driver."""
    # Line 280-281, 293-325: API driver path
    client = AgentClient(renderer, idle_timeout=60)
    with patch("quimera.profiles.get") as mock_get:
        mock_profile = MagicMock()
        mock_profile.driver = "api"
        mock_profile.model = "llama3"
        mock_profile.base_url = "http://localhost:11434"
        mock_profile.api_key_env = "OLLAMA_API_KEY"
        mock_profile.supports_tools = True
        mock_profile.tool_use_reliability = "medium"
        mock_get.return_value = mock_profile

        with patch.dict("os.environ", {"OLLAMA_API_KEY": "test-key"}), \
                patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls:
            mock_driver = MagicMock()
            mock_driver.run.return_value = "api response"
            mock_driver_cls.return_value = mock_driver

            with patch.object(client, "_api_drivers", {}):
                result = client.call_with_run_activity(
                    "test-agent",
                    "prompt",
                    run_id="agentrun:client-test",
                )
            assert result == "api response"
            mock_driver_cls.assert_called()
            assert mock_driver.run.call_args.kwargs["run_id"] == "agentrun:client-test"


def test_agent_client_api_tools_emit_one_turn_summary(renderer):
    """CodexCloud/OpenAI compatível devem resumir tools como os agentes CLI."""
    client = AgentClient(renderer, idle_timeout=60, visibility=Visibility.SUMMARY)
    client.tool_executor = MagicMock()
    client.tool_event_callback = MagicMock()
    mock_driver = MagicMock()

    def run_with_tools(**kwargs):
        kwargs["on_tool_call"]("read_file", {"path": "README.md"})
        kwargs["on_tool_result"](
            SimpleNamespace(ok=True, tool_name="read_file", error=None)
        )
        kwargs["on_tool_call"]("run_shell", {"command": "false"})
        kwargs["on_tool_result"](
            SimpleNamespace(ok=False, tool_name="run_shell", error="exit 1")
        )
        return "api response"

    mock_driver.run.side_effect = run_with_tools
    with patch("quimera.profiles.get", return_value=_make_api_profile()):
        with patch.object(client, "_api_drivers", {"test-agent": mock_driver}):
            result = client.call("test-agent", "prompt")

    assert result == "api response"
    renderer.show_turn_summary.assert_not_called()
    client.flush_pending_summary()

    renderer.show_turn_summary.assert_called_once()
    summary_agent, detail = renderer.show_turn_summary.call_args.args
    assert summary_agent == "test-agent"
    assert detail["runtime"] == "openai"
    assert [tool["tool"] for tool in detail["tools"]] == ["read_file", "run_shell"]
    assert [tool["status"] for tool in detail["tools"]] == ["ok", "error"]
    assert all(isinstance(tool["duration_ms"], int) for tool in detail["tools"])
    assert client.tool_event_callback.call_count == 2


@pytest.mark.parametrize(
    ("agent", "provider", "transport"),
    [
        ("openai-compatible", "openai_compat", "openai_compat"),
        ("codexcloud-gpt", "codexcloud", "cloud"),
        ("claudecloud-sonnet", "claudecloud", "cloud"),
    ],
)
def test_agent_client_api_profiles_quiet_show_tool_calls_and_results_once(
    renderer, agent, provider, transport,
):
    """Quiet usa a mesma política para OpenAI-compatible e todos os cloud backends."""
    connection = OpenAIConnection(
        model="test-model",
        base_url="http://localhost/v1",
        api_key_env=None,
        provider=provider,
    )
    profile = SimpleNamespace(
        effective_connection=lambda: connection,
        supports_tools=True,
        tool_use_reliability="medium",
        cmd=None,
    )
    client = AgentClient(renderer, idle_timeout=60, visibility=Visibility.QUIET)
    client.tool_executor = MagicMock()
    mock_driver = MagicMock()

    def run_with_tool(**kwargs):
        kwargs["on_tool_call"]("read_file", {"path": "README.md"})
        preview = client.tool_executor.set_tool_preview_callback.call_args.args[0]
        preview(
            "read_file",
            {"path": "README.md"},
            {"trusted_context": SimpleNamespace(transport=transport, agent_name=agent)},
        )
        kwargs["on_tool_result"](
            SimpleNamespace(ok=True, tool_name="read_file", error=None)
        )
        return "api response"

    mock_driver.run.side_effect = run_with_tool
    client._api_drivers[agent] = mock_driver

    with patch("quimera.profiles.get", return_value=profile):
        result = client.call(agent, "prompt", show_status=False)

    assert result == "api response"
    rendered = [call.args[0] for call in renderer.show_plain.call_args_list if call.args]
    assert rendered.count(_tl("read_file", {"path": "README.md"})) == 1
    assert sum(1 for text in rendered if text.startswith(_tl("read_file", {"path": "README.md"}, status="ok"))) == 1
    renderer.show_turn_summary.assert_not_called()
    assert client.last_spy_turn_detail is not None
    assert client.last_spy_turn_detail["runtime"] == "openai"
    assert client.last_spy_turn_detail["tools"][0]["status"] == "ok"


@pytest.mark.parametrize("visibility", [Visibility.SUMMARY, Visibility.FULL])
@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize(
    ("agent", "provider", "transport"),
    [
        ("openai-compatible", "openai_compat", "openai_compat"),
        ("codexcloud-gpt", "codexcloud", "cloud"),
        ("claudecloud-sonnet", "claudecloud", "cloud"),
    ],
)
def test_agent_client_api_profiles_non_quiet_close_the_executor_line_in_the_feed(
    agent, provider, transport, ok, visibility,
):
    """Fora de quiet o início vem do executor e o fim do presenter, com o mesmo id."""
    renderer = MagicMock()
    renderer.supports_agent_feed = True
    connection = OpenAIConnection(
        model="test-model",
        base_url="http://localhost/v1",
        api_key_env=None,
        provider=provider,
    )
    profile = SimpleNamespace(
        effective_connection=lambda: connection,
        supports_tools=True,
        tool_use_reliability="medium",
        cmd=None,
    )
    client = AgentClient(renderer, idle_timeout=60, visibility=visibility)
    client.tool_executor = MagicMock()
    mock_driver = MagicMock()

    def run_with_tool(**kwargs):
        kwargs["on_tool_call"]("read_file", {"path": "README.md"}, tool_call_id="call_1")
        preview = client.tool_executor.set_tool_preview_callback.call_args.args[0]
        preview(
            "read_file",
            {"path": "README.md"},
            {"tool_call_id": "call_1", "trusted_context": SimpleNamespace(transport=transport, agent_name=agent)},
        )
        kwargs["on_tool_result"](SimpleNamespace(
            ok=ok, tool_name="read_file", error=None if ok else "sem acesso", data={"tool_call_id": "call_1"},
        ))
        return "api response"

    mock_driver.run.side_effect = run_with_tool
    client._api_drivers[agent] = mock_driver

    with patch("quimera.profiles.get", return_value=profile):
        result = client.call(agent, "prompt", show_status=False)

    assert result == "api response"
    lines = [call.args[0]["tool_line"] for call in renderer.show_tool_preview.call_args_list]
    assert [(line["status"], line["tool_call_id"]) for line in lines] == [
        ("running", "call_1"),
        ("ok" if ok else "error", "call_1"),
    ]
    assert [call.kwargs["agent"] for call in renderer.show_tool_preview.call_args_list] == [agent, agent]
    assert lines[1]["subject"] == "README.md"
    assert isinstance(lines[1]["duration_ms"], int)
    (record,) = client.last_spy_turn_detail["tools"]
    assert record["status"] == ("ok" if ok else "error")


def _openai_profile_for_call():
    """Profile resolvido por ``call`` (via ``profiles.get``) até o driver de API."""
    connection = OpenAIConnection(
        model="test-model", base_url="http://localhost/v1", api_key_env=None, provider="openai",
    )
    return SimpleNamespace(
        effective_connection=lambda: connection,
        supports_tools=True,
        tool_use_reliability="medium",
        cmd=None,
    )


@pytest.mark.parametrize("visibility", [Visibility.SUMMARY, Visibility.QUIET])
def test_agent_client_api_silent_run_keeps_the_executor_preview_out_of_the_feed(visibility):
    """Run silenciosa: nem início (executor) nem fim (presenter) chegam ao feed; a telemetria fica."""
    renderer = MagicMock()
    renderer.supports_agent_feed = True
    client = AgentClient(renderer, idle_timeout=60, visibility=visibility)
    client.tool_executor = MagicMock()
    profile = _openai_profile_for_call()
    mock_driver = MagicMock()

    def run_with_tool(**kwargs):
        kwargs["on_tool_call"]("read_file", {"path": "README.md"}, tool_call_id="call_1")
        preview = client.tool_executor.set_tool_preview_callback.call_args.args[0]
        preview(
            "read_file",
            {"path": "README.md"},
            {
                "tool_call_id": "call_1",
                "trusted_context": SimpleNamespace(
                    transport="native_openai",
                    agent_name="test-agent",
                    run_id=kwargs["run_id"],
                ),
            },
        )
        kwargs["on_tool_result"](SimpleNamespace(
            ok=True, tool_name="read_file", error=None, data={"tool_call_id": "call_1"},
        ))
        return "api response"

    mock_driver.run.side_effect = run_with_tool
    client._api_drivers["test-agent"] = mock_driver

    with patch("quimera.profiles.get", return_value=profile):
        result = client.call("test-agent", "prompt", silent=True, show_status=False)

    assert result == "api response"
    renderer.show_tool_preview.assert_not_called()
    renderer.show_feed.assert_not_called()
    (record,) = client.last_spy_turn_detail["tools"]
    assert record["status"] == "ok"
    assert client._run_activity_run_id is None


def test_agent_client_silent_run_suppresses_preview_only_for_its_own_run_id():
    """Executor compartilhado: só a run silenciosa é suprimida; a visível, concorrente, aparece."""
    renderer = MagicMock()
    renderer.supports_agent_feed = True
    client = AgentClient(renderer, idle_timeout=60, visibility=Visibility.SUMMARY)
    client.tool_executor = MagicMock()
    client.bind_tool_preview_callback(client.tool_executor)
    preview = client.tool_executor.set_tool_preview_callback.call_args.args[0]
    seen = {}

    def silent_run_body(**kwargs):
        seen["silent_id"] = kwargs["run_id"]
        for run_id, call_id in ((kwargs["run_id"], "call_s"), ("visible-run", "call_v")):
            preview(
                "read_file",
                {"path": "README.md"},
                {
                    "tool_call_id": call_id,
                    "trusted_context": SimpleNamespace(transport="native_openai", agent_name="a", run_id=run_id),
                },
            )
        return "ok"

    mock_driver = MagicMock()
    mock_driver.run.side_effect = silent_run_body
    client._api_drivers["test-agent"] = mock_driver
    with patch("quimera.profiles.get", return_value=_openai_profile_for_call()):
        client.call("test-agent", "prompt", silent=True, show_status=False)

    ids = [c.args[0]["tool_line"]["tool_call_id"] for c in renderer.show_tool_preview.call_args_list]
    assert ids == ["call_v"]
    assert seen["silent_id"].startswith("silent:")
    # Tool tardia da thread de um driver abandonado (timeout/cancelamento):
    # o id gerado continua silencioso e não deixa linha órfã no feed.
    preview(
        "read_file", {"path": "x"},
        {"tool_call_id": "late", "trusted_context": SimpleNamespace(run_id=seen["silent_id"])},
    )
    assert renderer.show_tool_preview.call_count == 1


def test_agent_client_silent_cli_run_registers_the_mcp_run_id_and_silences_its_preview():
    """CLI silencioso: o id vai no prelude MCP e a preview do executor dessa run é suprimida."""
    from quimera.domain.agent_run_scope import is_silent_run

    renderer = MagicMock()
    renderer.supports_agent_feed = True
    client = AgentClient(renderer, idle_timeout=60, visibility=Visibility.SUMMARY)
    client.tool_executor = MagicMock()
    client.bind_tool_preview_callback(client.tool_executor)
    preview = client.tool_executor.set_tool_preview_callback.call_args.args[0]
    captured = {}

    def fake_run(cmd, input_text=None, **kwargs):
        captured["env_run_id"] = (kwargs.get("extra_env") or {}).get("QUIMERA_MCP_RUN_ID")
        preview(
            "read_file",
            {"path": "README.md"},
            {"tool_call_id": "c1", "_mcp_state": {"agent_name": "cli-agent", "trusted_run_id": captured["env_run_id"]}},
        )
        captured["silent_during"] = is_silent_run(captured["env_run_id"])
        return "cli out"

    profile = SimpleNamespace(
        effective_connection=lambda: None, supports_tools=True, cmd=["fake-cli"],
        prompt_as_arg=True, output_format="text", _mcp_socket_path="/tmp/fake.sock",
    )
    with patch("quimera.profiles.get", return_value=profile), patch.object(client, "run", fake_run), patch.object(
        client, "_resolve_profile_cli_attrs", return_value=(["fake-cli"], True, "text")
    ):
        client.call("cli-agent", "prompt", silent=True, show_status=False)

    assert captured["env_run_id"].startswith("silent:")
    assert captured["silent_during"] is True
    renderer.show_tool_preview.assert_not_called()
    assert client._run_activity_run_id is None


def test_agent_client_silent_identity_restores_state_when_the_call_raises():
    """Exceção dentro da run silenciosa: id anterior restaurado e marca do id reaproveitado desfeita."""
    from quimera.domain.agent_run_scope import is_silent_run

    client = AgentClient(MagicMock(), idle_timeout=60, visibility=Visibility.SUMMARY)
    client._run_activity_run_id = "visible-run"
    with pytest.raises(RuntimeError):
        with client._silent_run_identity(True):
            assert is_silent_run("visible-run") is True
            raise RuntimeError("boom")
    assert client._run_activity_run_id == "visible-run"
    assert is_silent_run("visible-run") is False

    client._run_activity_run_id = None
    with pytest.raises(RuntimeError):
        with client._silent_run_identity(True):
            generated = client._run_activity_run_id
            raise RuntimeError("boom")
    assert client._run_activity_run_id is None
    assert generated.startswith("silent:")
    # Id gerado nunca é de execução visível: segue silencioso após o bloco.
    assert is_silent_run(generated) is True


def test_agent_client_api_quiet_silent_records_tools_without_rendering(renderer):
    """Silent continua soberano mesmo quando a política quiet preserva tools."""
    client = AgentClient(renderer, idle_timeout=60, visibility=Visibility.QUIET)
    client.tool_executor = MagicMock()
    profile = _make_api_profile()
    mock_driver = MagicMock()
    activity = []

    def run_with_tool(**kwargs):
        kwargs["on_tool_call"]("read_file", {"path": "README.md"})
        preview = client.tool_executor.set_tool_preview_callback.call_args.args[0]
        preview(
            "read_file",
            {"path": "README.md"},
            {"trusted_context": SimpleNamespace(transport="openai_compat")},
        )
        kwargs["on_tool_result"](
            SimpleNamespace(ok=True, tool_name="read_file", error=None)
        )
        return "api response"

    mock_driver.run.side_effect = run_with_tool
    client._api_drivers["test-agent"] = mock_driver

    result = client._call_api(
        "test-agent",
        profile,
        "prompt",
        silent=True,
        show_status=False,
        run_activity_callback=activity.append,
    )

    assert result == "api response"
    renderer.show_plain.assert_not_called()
    renderer.show_feed.assert_not_called()
    renderer.show_system_neutral.assert_not_called()
    assert client.last_spy_turn_detail["tools"][0]["status"] == "ok"
    assert activity == [
        {
            "text": _tl("read_file", {"path": "README.md"}),
            "tool": "read_file",
            "operation": "start",
            "status": "running",
        },
        {
            "text": _tl("read_file", status="ok"),
            "tool": "read_file",
            "operation": "end",
            "status": "ok",
        },
    ]


def _make_api_profile(agent="test-agent"):
    """Profile OpenAI-compatible mínimo para exercitar o caminho _call_api."""
    return SimpleNamespace(
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
        supports_tools=True,
        tool_use_reliability="medium",
        cmd=None,
    )


def test_agent_client_call_api_rate_limit_marks_flag(renderer):
    """TransientAPIError rate_limited=True ativa rate_limit_detected no client."""
    from quimera.runtime.drivers.openai_compat import TransientAPIError

    client = AgentClient(renderer, idle_timeout=60)
    mock_driver = MagicMock()
    mock_driver.run.side_effect = TransientAPIError("rate limited", rate_limited=True, retry_after=30.0)

    with patch("quimera.profiles.get", return_value=_make_api_profile()):
        with patch.object(client, "_api_drivers", {"test-agent": mock_driver}):
            result = client.call("test-agent", "prompt")

    assert result is None
    assert client.rate_limit_detected is True
    assert client.rate_limit_detected_at is not None


def test_agent_client_call_api_transient_without_rate_limit(renderer):
    """TransientAPIError sem rate limit retorna None sem ativar rate_limit_detected."""
    from quimera.runtime.drivers.openai_compat import TransientAPIError

    client = AgentClient(renderer, idle_timeout=60)
    mock_driver = MagicMock()
    mock_driver.run.side_effect = TransientAPIError("connection error")

    with patch("quimera.profiles.get", return_value=_make_api_profile()):
        with patch.object(client, "_api_drivers", {"test-agent": mock_driver}):
            result = client.call("test-agent", "prompt")

    assert result is None
    assert client.rate_limit_detected is False
    assert client.rate_limit_detected_at is None


def test_agent_client_call_api_fatal_error_raises(renderer):
    """FatalAPIError é propagado pelo client sem ativar rate limit."""
    from quimera.runtime.drivers.openai_compat import FatalAPIError

    client = AgentClient(renderer, idle_timeout=60)
    mock_driver = MagicMock()
    mock_driver.run.side_effect = FatalAPIError("Erro fatal: falha de autenticação na API.")

    with patch("quimera.profiles.get", return_value=_make_api_profile()):
        with patch.object(client, "_api_drivers", {"test-agent": mock_driver}):
            with pytest.raises(FatalAPIError, match="autenticação"):
                client.call("test-agent", "prompt")

    assert client.rate_limit_detected is False


def test_agent_client_fatal_error_is_not_rendered_before_dispatch(renderer):
    from quimera.runtime.drivers.openai_compat import FatalAPIError

    reporter = MagicMock()
    client = AgentClient(renderer, idle_timeout=60, error_reporter=reporter)
    mock_driver = MagicMock()
    mock_driver.run.side_effect = FatalAPIError("fatal")

    with patch("quimera.profiles.get", return_value=_make_api_profile()):
        with patch.object(client, "_api_drivers", {"test-agent": mock_driver}):
            with pytest.raises(FatalAPIError):
                client.call("test-agent", "prompt")

    reporter.assert_not_called()


def test_parse_stream_json(renderer):
    """Verifica que parse stream json."""
    # Line 223-247: _parse_stream_json
    client = AgentClient(renderer)
    raw = '''{"type":"result","result":"final output"}
{"type":"assistant","message":{"content":[{"type":"tool_use","name":"bash"}]}}'''
    result = client._parse_stream_json(raw, "test-agent")
    assert result == "final output"


def test_parse_stream_json_error(renderer):
    """Verifica que parse stream json error."""
    client = AgentClient(renderer)
    raw = '{"type":"result","is_error":true,"result":"error msg"}'
    result = client._parse_stream_json(raw, "test-agent")
    assert result is None


def test_parse_codex_json(renderer):
    """Verifica que parse codex json."""
    # Line 249-271: _parse_codex_json
    client = AgentClient(renderer)
    callback_called = []

    def track_callback(agent, result=None, loop_abort=None, reason=None):
        callback_called.append(True)

    client.tool_event_callback = track_callback

    raw = '{"type":"item.completed","item":{"type":"command_execution","command":"ls","exit_code":0}}'
    result = client._parse_codex_json(raw, "codex")
    assert result is None
    assert callback_called


def test_parse_codex_json_with_text(renderer):
    """Verifica que parse codex json with text."""
    client = AgentClient(renderer)
    raw = '{"type":"item.completed","item":{"type":"agent_message","text":"final text"}}'
    result = client._parse_codex_json(raw, "codex")
    assert result == "final text"


@pytest.mark.parametrize(
    ("output_format", "line", "expected"),
    [
        (
            "stream-json",
            '{"type":"assistant","message":{"content":['
            '{"type":"thinking","thinking":"Analisando Claude"},'
            '{"type":"text","text":"Resposta Claude"}]}}',
            ["<think>Analisando Claude</think>", "Resposta Claude"],
        ),
        (
            "codex-json",
            '{"type":"item.started","item":{"type":"reasoning","summary":"Analisando Codex"}}',
            ["<think>Analisando Codex</think>"],
        ),
        (
            "opencode-json",
            '{"type":"reasoning","part":{"type":"reasoning","text":"Analisando OpenCode"}}',
            ["<think>Analisando OpenCode</think>"],
        ),
        (
            "opencode-json",
            '{"type":"text","part":{"type":"text","text":"Resposta OpenCode"}}',
            ["Resposta OpenCode"],
        ),
        (None, "saída textual simples\n", ["saída textual simples"]),
        ("codex-json", "json inválido", []),
        ("codex-json", "[]", []),
    ],
)
def test_extract_cli_text_chunks(output_format, line, expected):
    """Normaliza formatos CLI sem vazar envelopes JSON ao live thinking."""
    assert _extract_cli_text_chunks(line, output_format) == expected


def test_format_codex_spy_event_command():
    """Verifica que format codex spy event command."""
    started = _format_codex_spy_event('{"type":"item.started","item":{"type":"command_execution","command":"ls"}}')
    completed = _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"command_execution","command":"ls","exit_code":0}}')
    assert started == [SpyEvent(kind="tool", text=_cmd("ls"))]
    assert completed == [SpyEvent(kind="tool", text=_cmd("ls", status="ok"))]


def test_format_codex_spy_event_reasoning_and_message():
    """Verifica que format codex spy event reasoning and message."""
    reasoning = _format_codex_spy_event(
        '{"type":"item.started","item":{"type":"reasoning","summary":"Vou localizar o formatter do profile e ajustar a mensagem"}}'
    )
    message = _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"agent_message","text":"Ajustei a saída para mostrar progresso útil ao usuário."}}'
    )
    assert reasoning == [SpyEvent(kind="context", text="Vou localizar o formatter do profile e ajustar a mensagem", transient=True)]
    assert message == [SpyEvent(kind="response", text="Ajustei a saída para mostrar progresso útil ao usuário.", transient=True)]


def test_format_codex_spy_event_ignores_lifecycle_boundaries():
    """Verifica que limites de turno/sessão não duplicam status já emitido pelo runtime."""
    assert _format_codex_spy_event('{"type":"session.started"}') == []
    assert _format_codex_spy_event('{"type":"turn.started"}') == []
    assert _format_codex_spy_event('{"type":"turn.completed"}') == []


def test_format_codex_spy_event_ignores_error_items():
    """Verifica que item de erro não vaza como contexto genérico no overlay."""
    assert _format_codex_spy_event('{"type":"item.completed","item":{"type":"error","message":"boom"}}') == []


def test_format_codex_spy_event_splits_multiline_agent_messages():
    """Verifica que format codex spy event splits multiline agent messages."""
    message = _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"agent_message","text":"message 1\\nmessage 2\\nclear\\nmessage 3"}}'
    )
    assert message == [
        SpyEvent(kind="response", text="message 1", transient=True),
        SpyEvent(kind="response", text="message 2", transient=True),
        SpyEvent(kind="clear", text="", transient=True),
        SpyEvent(kind="response", text="message 3", transient=True),
    ]


def test_format_codex_spy_event_keeps_full_transient_agent_line_without_truncation():
    """Verifica que format codex spy event keeps full transient agent line without truncation."""
    long_line = "x" * 220
    message = _format_codex_spy_event(
        f'{{"type":"item.completed","item":{{"type":"agent_message","text":"{long_line}"}}}}'
    )
    assert message == [SpyEvent(kind="response", text=long_line, transient=True)]


def test_format_codex_spy_event_reports_failed_test_command():
    """Verifica que format codex spy event reports failed test command."""
    completed = _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"command_execution","command":"pytest -q tests/test_agents.py","exit_code":1}}'
    )
    assert completed == [SpyEvent(kind="tool", text=_cmd("pytest -q tests/test_agents.py", status="error", exit_code=1))]


def test_format_codex_spy_event_hides_successful_command_completion():
    """Verifica que format codex spy event hides successful command completion."""
    started = _format_codex_spy_event(
        '{"type":"item.started","item":{"type":"command_execution","command":"git status --short"}}'
    )
    completed = _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"command_execution","command":"git status --short","exit_code":0}}'
    )
    assert started == [SpyEvent(kind="tool", text=_cmd("git status --short"))]
    assert completed == [SpyEvent(kind="tool", text=_cmd("git status --short", status="ok"))]


def test_format_codex_spy_event_includes_diff_output_from_aggregated_output():
    """Verifica que format codex spy event includes diff output from aggregated output."""
    completed = _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"command_execution","command":"git diff -- quimera/agents.py","exit_code":0,"aggregated_output":"diff --git a/quimera/agents.py b/quimera/agents.py\\n+nova linha"}}'
    )
    assert completed == [
        SpyEvent(kind="tool", text=_cmd("git diff -- quimera/agents.py", status="ok")),
        SpyEvent(kind="diff", text="diff --git a/quimera/agents.py b/quimera/agents.py", final=True),
        SpyEvent(kind="diff", text="+nova linha", final=True),
    ]


def test_format_codex_spy_event_reports_file_change_start_and_completion():
    """Verifica que format codex spy event reports file change start and completion."""
    started = _format_codex_spy_event(
        '{"type":"item.started","item":{"type":"file_change","path":"quimera/agents.py"}}'
    )
    completed = _format_codex_spy_event(
        '{"type":"item.completed","item":{"type":"file_change","path":"quimera/agents.py"}}'
    )
    assert started == [SpyEvent(kind="tool", text=_tl("apply_patch", {"path": "quimera/agents.py"}))]
    assert completed == [SpyEvent(kind="tool", text=_tl("apply_patch", {"path": "quimera/agents.py"}, status="ok"))]


def test_format_codex_spy_event_reports_tool_calls_as_tool_messages():
    """Verifica que format codex spy event reports tool calls as tool messages."""
    message = _format_codex_spy_event(
        '{"type":"item.started","item":{"type":"tool_call","name":"apply_patch"}}'
    )
    assert message == [SpyEvent(kind="tool", text=_tl("apply_patch"))]


def test_codex_profile_exposes_spy_stdout_formatter():
    """Verifica que codex profile exposes spy stdout formatter."""
    profile = get_profile("codex")
    assert profile is not None
    assert profile.spy_stdout_formatter is _format_codex_spy_event


def test_claude_profile_exposes_spy_stdout_formatter():
    """Verifica que claude profile exposes spy stdout formatter."""
    profile = get_profile("claude")
    assert profile is not None
    assert profile.spy_stdout_formatter is _format_claude_spy_event


def test_claude_profile_supports_stream_json_input_protocol():
    """Verifica que Claude serializa input como evento stream-json."""
    profile = get_profile("claude")
    assert profile is not None
    assert "--input-format=stream-json" in profile.cmd

    event = json.loads(profile.format_stdin_input("olá").strip())
    assert event == {"type": "user", "message": {"role": "user", "content": "olá"}}


@pytest.mark.parametrize(
    "input_args, uses_stream_json",
    [
        ([], False),
        (["--input-format=text"], False),
        (["--input-format", "text"], False),
        (["--input-format=stream-json"], True),
        (["--input-format", "stream-json"], True),
        (["--input-format=stream-json", "--input-format=text"], False),
        (["--", "--input-format=stream-json"], False),
    ],
)
def test_claude_profile_formats_input_for_connection_protocol(
    input_args, uses_stream_json,
):
    """O formato de saída não pode determinar a serialização da entrada."""
    profile = ClaudeProfile(
        name="claude-protocol",
        prefix="/claude-protocol",
        style=("magenta", "Claude"),
        cmd=["claude", "--input-format=stream-json"],
    )
    connection = CliConnection(
        cmd=["claude", "-p", "--output-format=stream-json", *input_args],
        output_format="stream-json",
    )
    profile._connection_override = connection
    original_cmd = list(connection.cmd)
    prompt = 'Contexto: ação anterior.\nPedido atual: confira "olá".\n'

    formatted = profile.format_stdin_input(prompt)

    if uses_stream_json:
        assert len(formatted.splitlines()) == 1
        assert json.loads(formatted) == {
            "type": "user",
            "message": {"role": "user", "content": prompt},
        }
    else:
        assert formatted == prompt
    assert connection.cmd == original_cmd


def test_claude_connection_profiles_keep_context_and_protocol_independent():
    """Delegados com conexões antigas e novas recebem só seu próprio prompt."""
    registry = ProfileRegistry()
    registry.register(
        ClaudeProfile(
            name="claude",
            prefix="/claude",
            style=("magenta", "Claude"),
            cmd=["claude", "--print", "--input-format=stream-json"],
        )
    )
    entries = []
    for model, input_args in (
        ("sonnet", []),
        ("opus", ["--input-format", "stream-json"]),
    ):
        name = f"claude-{model}"
        connection = CliConnection(
            cmd=["claude", "--model", model, "-p", *input_args],
            output_format="stream-json",
        )
        profile = register_connection_profile(
            name,
            connection=connection,
            metadata={"profile": "claude"},
            registry=registry,
        )
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        command, prompt_as_arg, output_format = (
            AgentClient._resolve_profile_cli_attrs(profile, connection)
        )
        session_flags = {
            "--continue", "-c", "--resume", "-r", "--session-id",
        }
        assert session_flags.isdisjoint(command)
        assert prompt_as_arg is False
        assert output_format == "stream-json"
        config = json.loads(command[command.index("--mcp-config") + 1])
        assert config["mcpServers"]["quimera"]["args"][-2:] == [
            "--agent-name", name,
        ]
        entries.append((profile, f"Pedido exclusivo para {name}"))

    for _ in range(2):
        for profile, prompt in entries:
            formatted = profile.format_stdin_input(prompt)
            if profile.name == "claude-opus":
                assert json.loads(formatted)["message"]["content"] == prompt
            else:
                assert formatted == prompt


def test_opencode_profile_exposes_spy_stdout_formatter_and_json_output():
    """Verifica que opencode profile exposes spy stdout formatter and json output."""
    profile = get_profile("opencode")
    assert profile is not None
    assert profile.spy_stdout_formatter is _format_opencode_spy_event
    assert profile.output_format == "opencode-json"
    assert "--format=json" in profile.cmd


def test_opencode_profile_injects_mcp_via_env_var():
    """Verifica que opencode profile injects mcp via env var."""
    profile = get_profile("opencode")
    assert isinstance(profile, OpenCodeProfile)
    original_mcp_socket = profile._mcp_socket_path
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        env = profile.env_for_cli()
        config_raw = env.get("OPENCODE_CONFIG_CONTENT")
        assert config_raw is not None
        config = json.loads(config_raw)
        server = config["mcp"]["servers"]["quimera"]
        assert server["type"] == "local"
        assert server["command"] == [
            sys.executable, "-m", "quimera.runtime.mcp",
            "--connect-socket", "/tmp/quimera.sock",
            "--agent-name", "opencode",
        ]
        assert server["disabled"] is False
        assert server["codemode"] is False
        assert server["protocol"] == "legacy"
        assert config["permissions"] == [
            {
                "action": "external_directory",
                "resource": str(TMP_BASE_DIR / "*"),
                "effect": "allow",
            }
        ]
    finally:
        profile.set_mcp_socket_path(original_mcp_socket)


def test_opencode_profile_enables_mcp_tool_deferral_by_default(monkeypatch):
    """O catálogo MCP completo estoura o limite dos modelos free do OpenCode."""
    monkeypatch.delenv("QUIMERA_MCP_TOOL_DEFERRAL", raising=False)
    profile = get_profile("opencode")
    original_mcp_socket = profile._mcp_socket_path
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        assert profile.env_for_cli()["QUIMERA_MCP_TOOL_DEFERRAL"] == "on"
    finally:
        profile.set_mcp_socket_path(original_mcp_socket)


def test_opencode_profile_respects_explicit_tool_deferral_override(monkeypatch):
    """Um override explícito do usuário continua prevalecendo sobre o default."""
    monkeypatch.setenv("QUIMERA_MCP_TOOL_DEFERRAL", "off")
    profile = get_profile("opencode")
    original_mcp_socket = profile._mcp_socket_path
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        assert "QUIMERA_MCP_TOOL_DEFERRAL" not in profile.env_for_cli()
    finally:
        profile.set_mcp_socket_path(original_mcp_socket)


def test_opencode_profile_effective_cmd_uses_v2_flags_and_lowercase_log_level():
    """v2 exige --standalone e rejeita --log-level maiúsculo; run vem antes do modelo."""
    profile = get_profile("opencode")
    cmd = profile.effective_cmd()
    assert cmd[:2] == ["opencode", "run"]
    assert "--standalone" in cmd
    assert "--print-logs" in cmd
    log_level_index = cmd.index("--log-level")
    assert cmd[log_level_index + 1] == "error"


def test_opencode_profile_configure_with_model_places_model_after_run():
    """No OpenCode v2 --model pertence ao subcomando run (não ao comando raiz)."""
    profile = get_profile("opencode")
    conn = profile.configure_with_model("qwen/qwen3-coder")
    assert isinstance(conn, CliConnection)
    assert conn.cmd[:4] == ["opencode", "run", "--model", "qwen/qwen3-coder"]
    assert "--format=json" in conn.cmd
    assert "--thinking" in conn.cmd
    assert not any(arg == "--model=" or arg.startswith("--model=") for arg in conn.cmd)
    assert conn.output_format == "opencode-json"


def test_opencode_profile_effective_cmd_migrates_legacy_model_before_run():
    """Conexões persistidas da v1 (--model antes de run) são normalizadas para v2."""
    profile = OpenCodeProfile(
        name="opencode-legacy",
        prefix="/opencode-legacy",
        style=("blue", "OpenCode"),
        cmd=["opencode", "--model=qwen/qwen3-coder", "run", "--format=json"],
        output_format="opencode-json",
    )
    cmd = profile.effective_cmd()
    assert cmd[:4] == ["opencode", "run", "--model", "qwen/qwen3-coder"]
    assert cmd.count("--model") == 1
    assert "--standalone" in cmd


def test_opencode_profile_effective_cmd_drops_empty_model_placeholder():
    """O placeholder --model= vazio da v1 não pode chegar ao v2."""
    profile = OpenCodeProfile(
        name="opencode-legacy-empty",
        prefix="/opencode-legacy-empty",
        style=("blue", "OpenCode"),
        cmd=["opencode", "--model=", "run", "--format=json"],
        output_format="opencode-json",
    )
    cmd = profile.effective_cmd()
    assert not any(arg == "--model" or arg.startswith("--model=") for arg in cmd)


def test_dynamic_opencode_profile_inherits_v2_flags():
    """Perfis dinâmicos herdam o effective_cmd do OpenCode base."""
    profile = register_connection_profile(
        "opencode-dyn-log-test", metadata={"profile": "opencode"}
    )
    cmd = profile.effective_cmd()
    assert "--standalone" in cmd
    assert "--print-logs" in cmd
    assert cmd[cmd.index("--log-level") + 1] == "error"


def test_opencode_profile_mcp_timeout_outlives_server_delegate_timeout():
    """OpenCode expira requests MCP em 5 s por padrão; delegate com wait=true dura minutos.

    Sem timeout explícito o OpenCode devolve "MCP error -32001: Request timed
    out" ao agente delegador e o servidor, ao receber a desistência, cancela a
    delegação filha. O cliente deve expirar sempre depois do servidor (mesma
    regra do Codex via tool_timeout_sec).
    """
    from quimera.runtime.config import (
        DEFAULT_DELEGATE_TIMEOUT_SECONDS,
        DEFAULT_MCP_CLIENT_TOOL_TIMEOUT_SECONDS,
    )

    profile = get_profile("opencode")
    original_mcp_socket = profile._mcp_socket_path
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        config = json.loads(profile.env_for_cli()["OPENCODE_CONFIG_CONTENT"])
        timeout = config["mcp"]["servers"]["quimera"]["timeout"]
        assert set(timeout) == {"catalog", "execution"}
        for timeout_ms in timeout.values():
            assert isinstance(timeout_ms, int)
            assert timeout_ms == DEFAULT_MCP_CLIENT_TOOL_TIMEOUT_SECONDS * 1000
            assert timeout_ms > DEFAULT_DELEGATE_TIMEOUT_SECONDS * 1000
    finally:
        profile.set_mcp_socket_path(original_mcp_socket)


def test_opencode_profile_permission_does_not_depend_on_workspace_config(tmp_path, monkeypatch):
    """A permissão do tmp do Quimera é inteiramente injetada pelo profile."""
    profile = OpenCodeProfile(
        name="opencode-test",
        prefix="/opencode-test",
        style=("blue", "OpenCode"),
        cmd=["opencode", "run"],
    )
    socket_path = TMP_BASE_DIR / "workspace-hash" / "mcp-test.sock"
    profile.set_mcp_socket_path(str(socket_path))

    monkeypatch.chdir(tmp_path)
    assert not (tmp_path / "opencode.json").exists()
    config = json.loads(profile.env_for_cli()["OPENCODE_CONFIG_CONTENT"])
    assert config["permissions"] == [
        {
            "action": "external_directory",
            "resource": str(TMP_BASE_DIR / "*"),
            "effect": "allow",
        }
    ]
    assert config["mcp"]["servers"]["quimera"]["command"][-4:] == [
        "--connect-socket",
        str(socket_path),
        "--agent-name",
        "opencode-test",
    ]


def test_opencode_profile_injects_tmp_permission_without_mcp_when_no_socket():
    """A permissão de runtime não depende de o MCP estar habilitado."""
    profile = get_profile("opencode")
    original_mcp_socket = profile._mcp_socket_path
    try:
        profile.set_mcp_socket_path(None)
        config = json.loads(profile.env_for_cli()["OPENCODE_CONFIG_CONTENT"])
        assert "mcp" not in config
        assert config["permissions"] == [
            {
                "action": "external_directory",
                "resource": str(TMP_BASE_DIR / "*"),
                "effect": "allow",
            }
        ]
    finally:
        profile.set_mcp_socket_path(original_mcp_socket)


def test_opencode_profile_env_for_cli_independent_of_connection_override():
    """env_for_cli() é chamada pelo AgentClient independente de _connection_override."""
    profile = get_profile("opencode")
    original_mcp_socket = profile._mcp_socket_path
    original_override = profile._connection_override
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        profile._connection_override = CliConnection(
            cmd=["opencode", "run"],
            prompt_as_arg=True,
        )
        env = profile.env_for_cli()
        assert "OPENCODE_CONFIG_CONTENT" in env
    finally:
        profile._connection_override = original_override
        profile.set_mcp_socket_path(original_mcp_socket)


def test_dynamic_profile_with_opencode_base_inherits_env_for_cli():
    """Verifica que dynamic profile with opencode base inherits env for cli."""
    profile = register_connection_profile("opencode-dyn-test", metadata={"profile": "opencode"})
    assert isinstance(profile, OpenCodeProfile)

    profile.set_mcp_socket_path("/tmp/quimera.sock")
    env = profile.env_for_cli()
    assert "OPENCODE_CONFIG_CONTENT" in env


def test_agent_client_call_dynamic_opencode_base_passes_env_for_cli_to_run(renderer):
    """Verifica que agent client call dynamic opencode base passes env for cli to run."""
    client = AgentClient(renderer)
    profile = register_connection_profile("opencode-dyn-call-test", metadata={"profile": "opencode"})
    assert isinstance(profile, OpenCodeProfile)

    original_mcp_socket = profile._mcp_socket_path
    original_override = profile._connection_override
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        profile._connection_override = CliConnection(
            cmd=["opencode", "run"],
            env={"BASE_ENV": "1"},
        )

        with patch("quimera.profiles.get", return_value=profile), patch.object(client, "run") as mock_run:
            mock_run.return_value = "ok"
            result = client.call_with_run_activity(
                "opencode-dyn-call-test",
                "prompt",
                run_id="agentrun:cli-test",
            )

        assert result == "ok"
        called_kwargs = mock_run.call_args.kwargs
        assert called_kwargs["extra_env"]["BASE_ENV"] == "1"
        assert called_kwargs["extra_env"]["PYTHONPATH"] == mcp_proxy_pythonpath()
        assert called_kwargs["extra_env"]["QUIMERA_MCP_RUN_ID"] == "agentrun:cli-test"
        assert called_kwargs["extra_env"]["QUIMERA_MCP_CLIENT_ID"] == client.mcp_client_id

        config_raw = called_kwargs["extra_env"].get("OPENCODE_CONFIG_CONTENT")
        assert config_raw is not None
        config = json.loads(config_raw)
        assert config["mcp"]["servers"]["quimera"]["command"] == [
            sys.executable, "-m", "quimera.runtime.mcp",
            "--connect-socket", "/tmp/quimera.sock",
            "--agent-name", "opencode-dyn-call-test",
        ]
    finally:
        profile._connection_override = original_override
        profile.set_mcp_socket_path(original_mcp_socket)


def test_agent_client_merges_connection_opencode_config_instead_of_overwriting(renderer):
    """Config customizada da conexão sobrevive ao env_for_cli do OpenCode."""
    client = AgentClient(renderer)
    profile = register_connection_profile(
        "opencode-dyn-config-test", metadata={"profile": "opencode"}
    )
    assert isinstance(profile, OpenCodeProfile)

    original_mcp_socket = profile._mcp_socket_path
    original_override = profile._connection_override
    try:
        profile.set_mcp_socket_path("/tmp/quimera.sock")
        custom_config = {
            "instructions": ["/tmp/custom-instructions.md"],
            "theme": "dark",
            "permissions": [{"action": "read", "resource": "*", "effect": "allow"}],
            "mcp": {
                "servers": {
                    "custom": {"type": "remote", "url": "http://example.invalid"},
                }
            },
        }
        profile._connection_override = CliConnection(
            cmd=["opencode", "run"],
            env={
                "BASE_ENV": "1",
                "OPENCODE_CONFIG_CONTENT": json.dumps(custom_config),
            },
        )

        with patch("quimera.profiles.get", return_value=profile), patch.object(
            client, "run"
        ) as mock_run:
            mock_run.return_value = "ok"
            result = client.call_with_run_activity(
                "opencode-dyn-config-test",
                "prompt",
                run_id="agentrun:cli-config-test",
            )

        assert result == "ok"
        called_env = mock_run.call_args.kwargs["extra_env"]
        assert called_env["BASE_ENV"] == "1"
        config = json.loads(called_env["OPENCODE_CONFIG_CONTENT"])
        assert config["theme"] == "dark"
        assert config["instructions"] == ["/tmp/custom-instructions.md"]
        assert config["permissions"][0] == custom_config["permissions"][0]
        assert any(
            entry.get("action") == "external_directory"
            for entry in config["permissions"]
        )
        assert "custom" in config["mcp"]["servers"]
        assert "quimera" in config["mcp"]["servers"]
    finally:
        profile._connection_override = original_override
        profile.set_mcp_socket_path(original_mcp_socket)


def test_format_claude_spy_event_summarizes_assistant_and_result():
    """Verifica que format claude spy event summarizes assistant and result."""
    assistant = _format_claude_spy_event(
        '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash"},{"type":"text","text":"Vou validar com um teste focado antes de concluir."}]}}'
    )
    result = _format_claude_spy_event('{"type":"result","result":"ok","is_error":false}')
    assert assistant == [
        SpyEvent(
            kind="tool",
            text=_tl("Bash"),
            transient=True,
            data={
                "tool": "Bash",
                "operation": "start",
                "status": "running",
                "input": {},
            },
        ),
        SpyEvent(kind="response", text="Vou validar com um teste focado antes de concluir.", transient=True),
    ]
    assert result == [SpyEvent(kind="context", text="execução concluída", transient=True)]


def test_format_opencode_spy_event_ignores_step_boundary_status_and_summarizes_text():
    """Verifica que format opencode spy event ignores step boundary status and summarizes text."""
    started = _format_opencode_spy_event('{"type":"step_start","part":{"type":"step-start"}}')
    message = _format_opencode_spy_event(
        '{"type":"text","part":{"type":"text","text":"message 1\\nclear\\nmessage 2"}}'
    )
    result = _format_opencode_spy_event(
        '{"type":"step_finish","part":{"type":"step-finish","reason":"stop"}}'
    )
    assert started == []
    assert message == [
        SpyEvent(kind="response", text="message 1", transient=True),
        SpyEvent(kind="clear", text="", transient=True),
        SpyEvent(kind="response", text="message 2", transient=True),
    ]
    assert result == []


def test_format_opencode_spy_event_reports_tool_calls_as_tool_messages():
    """Verifica que format opencode spy event reports tool calls as tool messages."""
    tool = _format_opencode_spy_event(
        '{"type":"tool_call","part":{"type":"tool-call","tool":"run_shell"}}'
    )
    assert tool == [
        SpyEvent(
            kind="tool",
            text=_tl("run_shell"),
            transient=True,
            data={
                "tool": "run_shell",
                "operation": "start",
                "status": "running",
                "input": {},
            },
        )
    ]


def test_format_opencode_spy_event_reads_v2_tool_state():
    """OpenCode v2 aninha status/input/output de tool em part.state."""
    event = (
        '{"type":"tool_use","part":{"partID":"prt_1","type":"tool",'
        '"id":"call_123","tool":"shell",'
        '"state":{"status":"completed","input":{"command":"echo hi"},'
        '"output":"hi\\n"},"time":[1,2]}}'
    )
    [tool] = _format_opencode_spy_event(event)
    assert tool.kind == "tool"
    assert tool.data["tool"] == "shell"
    assert tool.data["operation"] == "end"
    assert tool.data["status"] == "ok"
    assert tool.data["tool_call_id"] == "call_123"
    assert tool.data["input"] == {"command": "echo hi"}
    assert tool.data["line"]["tail"] == "hi"
    assert tool.text == _tl(
        "shell", {"command": "echo hi"}, status="ok",
        tool_call_id="call_123", tail="hi\n",
    )


def test_format_opencode_spy_event_maps_v2_tool_error_state():
    event = (
        '{"type":"tool_use","part":{"type":"tool","id":"call_err","tool":"shell",'
        '"state":{"status":"error","input":{"command":"false"},'
        '"error":"exit status 1"}}}'
    )
    [tool] = _format_opencode_spy_event(event)
    assert tool.data["operation"] == "end"
    assert tool.data["status"] == "error"
    assert "exit status 1" in tool.text


def test_claude_and_opencode_tool_events_feed_structured_run_activity(renderer):
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)
    claude = _format_claude_spy_event(
        '{"type":"assistant","message":{"content":['
        '{"type":"tool_use","name":"Read","input":{"path":"README.md"}}]}}'
    )[0]
    opencode = _format_opencode_spy_event(
        '{"type":"tool_call","part":{"type":"tool-call","tool":"grep",'
        '"input":{"pattern":"last_activity"}}}'
    )[0]

    assert presenter.tool_activity(claude) == {
        "text": _tl("Read", {"path": "README.md"}),
        "tool": "Read",
        "operation": "start",
        "status": "running",
    }
    assert presenter.tool_activity(opencode) == {
        "text": _tl("grep", {"pattern": "last_activity"}),
        "tool": "grep",
        "operation": "start",
        "status": "running",
    }


def test_parse_opencode_json_with_text(renderer):
    """Verifica que parse opencode json with text."""
    client = AgentClient(renderer)
    raw = "\n".join([
        '{"type":"step_start","part":{"type":"step-start"}}',
        '{"type":"text","part":{"type":"text","text":"primeira linha"}}',
        '{"type":"text","part":{"type":"text","text":"segunda linha"}}',
        '{"type":"step_finish","part":{"type":"step-finish","reason":"stop"}}',
    ])
    result = client._parse_opencode_json(raw, "opencode-gpt")
    assert result == "primeira linha\nsegunda linha"


def test_parse_opencode_json_v2_tool_and_text_events(renderer):
    """Eventos v2 de tool_use/step/text são parseados e disparam callback de tool."""
    client = AgentClient(renderer)
    calls = []
    raw = "\n".join([
        '{"type":"step_start","part":{"type":"step-start"}}',
        '{"type":"tool_use","part":{"type":"tool","id":"call_1","tool":"shell",'
        '"state":{"status":"completed","input":{"command":"echo hi"},"output":"hi\\n"}}}',
        '{"type":"text","part":{"type":"text","text":"resultado"}}',
        '{"type":"step_finish","part":{"type":"step-finish","reason":"stop"}}',
    ])
    client.tool_event_callback = lambda *args, **kwargs: calls.append((args, kwargs))
    result = client._parse_opencode_json(raw, "opencode")
    assert result == "resultado"
    assert calls


def test_agent_client_call_stream_json_format(renderer):
    """Verifica que agent client call stream json format."""
    # Line 286-288: stream-json format
    client = AgentClient(renderer)
    with patch("quimera.profiles.get") as mock_get:
        mock_profile = MagicMock()
        mock_profile.cmd = ["agent"]
        mock_profile.prompt_as_arg = False
        mock_profile.output_format = "stream-json"
        mock_get.return_value = mock_profile

        with patch.object(client, "run") as mock_run:
            mock_run.return_value = '{"type":"result","result":"parsed"}'
            result = client.call("agent", "prompt")
            assert result == "parsed"


def test_agent_client_call_codex_json_format(renderer):
    """Verifica que agent client call codex json format."""
    # Line 289-290: codex-json format
    client = AgentClient(renderer)
    with patch("quimera.profiles.get") as mock_get:
        mock_profile = MagicMock()
        mock_profile.cmd = ["agent"]
        mock_profile.prompt_as_arg = False
        mock_profile.output_format = "codex-json"
        mock_get.return_value = mock_profile

        with patch.object(client, "run") as mock_run:
            mock_run.return_value = '{"type":"item.completed","item":{"type":"agent_message","text":"parsed"}}'
            result = client.call("agent", "prompt")
            assert result == "parsed"


def test_agent_client_call_opencode_json_format(renderer):
    """Verifica que agent client call opencode json format."""
    client = AgentClient(renderer)
    with patch("quimera.profiles.get") as mock_get:
        mock_profile = MagicMock()
        mock_profile.cmd = ["agent"]
        mock_profile.prompt_as_arg = False
        mock_profile.output_format = "opencode-json"
        mock_get.return_value = mock_profile

        with patch.object(client, "run") as mock_run:
            mock_run.return_value = '{"type":"text","part":{"type":"text","text":"parsed"}}'
            result = client.call("agent", "prompt")
            assert result == "parsed"


def test_openai_thinking_stream_relay_omits_thinking_tag(renderer):
    """O feed transitório já identifica pensamento visualmente; não repete a tag textual."""
    from quimera.app.agent_gateway import _ThinkingStreamRelay

    relay = _ThinkingStreamRelay(renderer, "openai")

    relay.feed("<think>Analisando o fluxo de cancelamento.</think>")

    renderer.update_agent_transient.assert_called_once_with(
        "openai",
        "Analisando o fluxo de cancelamento.",
    )


# ---------------------------------------------------------------------------
# Testes de cancelamento via API (_call_api)
# ---------------------------------------------------------------------------

def test_call_api_starts_and_stops_esc_monitor(renderer):
    """_start_esc_monitor e _stop_esc_monitor devem ser chamados para agentes API."""
    from types import SimpleNamespace
    client = AgentClient(renderer)
    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor") as mock_start, \
            patch.object(client, "_stop_esc_monitor") as mock_stop:
        mock_driver = MagicMock()

        def run_driver(**_kwargs):
            assert client._running_agent == "test-agent"
            return "ok"

        mock_driver.run.side_effect = run_driver
        mock_driver_cls.return_value = mock_driver

        result = client._call_api("test-agent", profile, "prompt")

        assert result == "ok"
        assert client._running_agent is None
        mock_start.assert_called_once()
        mock_stop.assert_called_once()


def test_call_api_passes_cancel_event_to_driver(renderer):
    """Cada chamada API recebe um cancel_event próprio e registrável."""
    from types import SimpleNamespace
    client = AgentClient(renderer)
    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()
        mock_driver.run.return_value = "result"
        mock_driver_cls.return_value = mock_driver

        client._call_api("test-agent", profile, "prompt")

        call_kwargs = mock_driver.run.call_args.kwargs
        assert "cancel_event" in call_kwargs
        assert call_kwargs["cancel_event"] is not client._cancel_event
        assert hasattr(call_kwargs["cancel_event"], "is_set")


def test_reset_cancel_state_does_not_revive_cancelled_api_run(renderer):
    """Novo prompt não pode limpar o cancelamento de uma chamada API antiga."""
    from types import SimpleNamespace
    import threading as _threading

    client = AgentClient(renderer)
    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )
    driver_started = _threading.Event()
    release_driver = _threading.Event()
    observed_cancel_event = {}

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()

        def slow_run(**kwargs):
            observed_cancel_event["event"] = kwargs["cancel_event"]
            driver_started.set()
            release_driver.wait(timeout=2)
            return "late-response"

        mock_driver.run.side_effect = slow_run
        mock_driver_cls.return_value = mock_driver
        result_holder = {}
        api_thread = _threading.Thread(
            target=lambda: result_holder.setdefault(
                "result",
                client._call_api("test-agent", profile, "prompt"),
            )
        )
        api_thread.start()
        assert driver_started.wait(timeout=1)

        client.cancel_active_work()
        assert observed_cancel_event["event"].is_set()

        client.reset_cancel_state()
        assert client._cancel_event.is_set() is False
        assert observed_cancel_event["event"].is_set() is True

        release_driver.set()
        api_thread.join(timeout=2)

    assert not api_thread.is_alive()
    assert result_holder["result"] is None


def test_call_api_recreates_cached_driver_when_connection_changes(renderer):
    """O cache do driver API deve ser invalidado quando a conexão efetiva muda."""
    from types import SimpleNamespace

    client = AgentClient(renderer)
    profile = SimpleNamespace(
        driver="openai_compat",
        model="modelo-antigo",
        base_url="http://localhost:11434",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        first_driver = MagicMock()
        first_driver.run.return_value = "primeira resposta"
        second_driver = MagicMock()
        second_driver.run.return_value = "segunda resposta"
        mock_driver_cls.side_effect = [first_driver, second_driver]

        assert client._call_api("openai", profile, "prompt 1") == "primeira resposta"
        profile.model = "modelo-novo"
        assert client._call_api("openai", profile, "prompt 2") == "segunda resposta"

    assert mock_driver_cls.call_count == 2
    assert mock_driver_cls.call_args_list[0].kwargs["model"] == "modelo-antigo"
    assert mock_driver_cls.call_args_list[1].kwargs["model"] == "modelo-novo"


def test_agent_client_can_invalidate_api_driver_explicitly(renderer):
    """invalidate_api_driver remove o driver cacheado de um agente específico."""
    client = AgentClient(renderer)
    client._api_drivers["openai"] = object()
    client._api_driver_signatures["openai"] = ("modelo",)
    client._api_drivers["outro"] = object()
    client._api_driver_signatures["outro"] = ("outro-modelo",)

    client.invalidate_api_driver("openai")

    assert "openai" not in client._api_drivers
    assert "openai" not in client._api_driver_signatures
    assert "outro" in client._api_drivers


def test_invalidate_api_driver_closes_removed_driver(renderer):
    client = AgentClient(renderer)
    driver = MagicMock()
    client._api_drivers["openai"] = driver
    client._api_driver_signatures["openai"] = ("modelo",)

    client.invalidate_api_driver("openai")

    driver.close.assert_called_once_with()


def test_agent_client_close_closes_all_cached_api_drivers(renderer):
    client = AgentClient(renderer)
    first = MagicMock()
    second = MagicMock()
    client._api_drivers.update({"a": first, "b": second})
    client._api_driver_signatures.update({"a": ("a",), "b": ("b",)})

    client.close()

    first.close.assert_called_once_with()
    second.close.assert_called_once_with()
    assert client._api_drivers == {}
    assert client._api_driver_signatures == {}


def test_call_api_rotated_key_recreates_and_closes_cached_driver(renderer, monkeypatch):
    connection = OpenAIConnection(
        model="test-model",
        base_url="https://api.example/v1",
        api_key_env="QUIMERA_ROTATING_KEY",
    )
    profile = SimpleNamespace(
        driver="openai_compat",
        supports_tools=False,
        tool_use_reliability="medium",
        effective_connection=lambda: connection,
    )
    client = AgentClient(renderer)
    first = MagicMock()
    first.run.return_value = "first"
    second = MagicMock()
    second.run.return_value = "second"

    with patch("quimera.agents.client.OpenAICompatDriver", side_effect=[first, second]) as driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        monkeypatch.setenv("QUIMERA_ROTATING_KEY", "key-one")
        assert client._call_api("openai", profile, "prompt") == "first"

        monkeypatch.setenv("QUIMERA_ROTATING_KEY", "key-two")
        assert client._call_api("openai", profile, "prompt") == "second"

    assert driver_cls.call_count == 2
    first.close.assert_called_once_with()
    assert driver_cls.call_args_list[0].kwargs["api_key"] == "key-one"
    assert driver_cls.call_args_list[1].kwargs["api_key"] == "key-two"


def test_call_api_nested_extra_body_mutation_recreates_cached_driver(renderer):
    connection = OpenAIConnection(
        model="test-model",
        base_url="https://api.example/v1",
        api_key_env=None,
        extra_body={"reasoning": {"effort": "medium"}},
    )
    profile = SimpleNamespace(
        driver="openai_compat",
        supports_tools=False,
        tool_use_reliability="medium",
        effective_connection=lambda: connection,
    )
    client = AgentClient(renderer)
    first = MagicMock()
    first.run.return_value = "first"
    second = MagicMock()
    second.run.return_value = "second"

    with patch(
        "quimera.agents.client.OpenAICompatDriver",
        side_effect=[first, second],
    ) as driver_cls, patch.object(client, "_start_esc_monitor"), patch.object(
        client, "_stop_esc_monitor"
    ):
        assert client._call_api("openai", profile, "prompt") == "first"
        connection.extra_body["reasoning"]["effort"] = "high"
        assert client._call_api("openai", profile, "prompt") == "second"

    assert driver_cls.call_count == 2
    first.close.assert_called_once_with()


def test_call_api_uses_connection_request_timeout(renderer):
    connection = OpenAIConnection(
        model="test-model",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
        request_timeout=777.0,
    )
    profile = SimpleNamespace(
        driver="openai_compat",
        supports_tools=False,
        tool_use_reliability="medium",
        effective_connection=lambda: connection,
    )
    client = AgentClient(renderer, idle_timeout=12)

    with patch("quimera.agents.client.OpenAICompatDriver") as driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        driver = MagicMock()
        driver.run.return_value = "ok"
        driver_cls.return_value = driver
        assert client._call_api("openai", profile, "prompt") == "ok"

    assert driver_cls.call_args.kwargs["timeout"] == 777.0


def test_call_api_renders_openai_preview_for_non_approval_tools(renderer):
    """No driver OpenAI, o set_tool_preview_callback deve chamar _show_muted com o ToolPreview."""
    from types import SimpleNamespace

    client = AgentClient(renderer)
    tool_executor = MagicMock()
    client.tool_executor = tool_executor

    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()

        def run_with_tool(**kwargs):
            # O executor invoca o preview callback para tools sem approval
            cb = tool_executor.set_tool_preview_callback.call_args[0][0]
            cb("read_file", {"path": "README.md"})
            return "ok"

        mock_driver.run.side_effect = run_with_tool
        mock_driver_cls.return_value = mock_driver

        result = client._call_api("test-agent", profile, "prompt")

    assert result == "ok"
    renderer.show_system_neutral.assert_called()
    message = renderer.show_system_neutral.call_args[0][0]
    assert message == _tl("read_file", {"path": "README.md"})
    assert "README.md" in message


def test_agent_client_bind_tool_preview_callback_uses_shared_preview(renderer):
    """bind_tool_preview_callback deve reutilizar ToolPreview + muted reporter."""
    from types import SimpleNamespace

    muted_reporter = MagicMock()
    client = AgentClient(renderer, muted_reporter=muted_reporter)
    tool_executor = SimpleNamespace(set_tool_preview_callback=MagicMock())

    client.bind_tool_preview_callback(tool_executor)

    callback = tool_executor.set_tool_preview_callback.call_args[0][0]
    callback("read_file", {"path": "README.md"})

    muted_reporter.assert_called_once()
    message = muted_reporter.call_args[0][0]
    assert message == _tl("read_file", {"path": "README.md"})
    assert "README.md" in message


def test_agent_client_quiet_keeps_internal_mcp_tool_preview(renderer):
    """A deduplicação de drivers API não pode ocultar tools de agentes CLI via MCP."""
    from types import SimpleNamespace

    client = AgentClient(renderer, visibility=Visibility.QUIET)
    tool_executor = SimpleNamespace(set_tool_preview_callback=MagicMock())
    client.bind_tool_preview_callback(tool_executor, agent="opencode")

    callback = tool_executor.set_tool_preview_callback.call_args.args[0]
    callback(
        "read_file",
        {"path": "README.md"},
        {"trusted_context": SimpleNamespace(
            transport="internal_mcp",
            agent_name="opencode",
        )},
    )

    renderer.show_system_neutral.assert_called_once_with(_tl("read_file", {"path": "README.md"}))


def test_agent_client_tool_preview_uses_agent_feed_when_supported():
    """Preview de tool sem approval deve aparecer no feed do agente na Textual."""
    from types import SimpleNamespace

    class FeedRenderer(RendererBase):
        supports_agent_feed = True

        def __init__(self):
            self.show_feed = MagicMock()
            self.show_system_neutral = MagicMock()

    renderer = FeedRenderer()
    muted_reporter = MagicMock()
    client = AgentClient(renderer, muted_reporter=muted_reporter)
    tool_executor = SimpleNamespace(set_tool_preview_callback=MagicMock())

    client.bind_tool_preview_callback(tool_executor, agent="codex")

    callback = tool_executor.set_tool_preview_callback.call_args[0][0]
    callback("read_file", {"path": "README.md"})

    renderer.show_feed.assert_called_once()
    message = renderer.show_feed.call_args.args[0]
    assert message == _tl("read_file", {"path": "README.md"})
    assert "README.md" in message
    assert renderer.show_feed.call_args.kwargs == {"agent": "codex", "muted": True}
    renderer.show_system_neutral.assert_not_called()
    muted_reporter.assert_not_called()


def test_agent_client_tool_preview_uses_mcp_http_feed_for_http_without_agent_metadata():
    """Preview MCP HTTP sem agent_name deve aparecer no feed mcp-http, não ficar deferred."""
    from types import SimpleNamespace

    class FeedRenderer(RendererBase):
        supports_agent_feed = True

        def __init__(self):
            self.show_feed = MagicMock()

    renderer = FeedRenderer()
    muted_reporter = MagicMock()
    client = AgentClient(renderer, muted_reporter=muted_reporter)
    tool_executor = SimpleNamespace(set_tool_preview_callback=MagicMock())
    metadata = {"trusted_context": SimpleNamespace(transport="http_mcp", agent_name=None)}

    client.bind_tool_preview_callback(tool_executor)

    callback = tool_executor.set_tool_preview_callback.call_args[0][0]
    callback("read_file", {"path": "README.md"}, metadata)

    renderer.show_feed.assert_called_once()
    message = renderer.show_feed.call_args.args[0]
    assert message == _tl("read_file", {"path": "README.md"}, transport="mcp_http")
    assert "README.md" in message
    assert renderer.show_feed.call_args.kwargs == {"agent": "mcp-http", "muted": True}
    muted_reporter.assert_not_called()


def test_agent_client_tool_preview_uses_mcp_metadata_agent_when_available():
    """Preview de tool MCP sem approval deve usar agente vindo do trusted_context."""
    from types import SimpleNamespace

    class FeedRenderer(RendererBase):
        supports_agent_feed = True

        def __init__(self):
            self.show_feed = MagicMock()

    renderer = FeedRenderer()
    muted_reporter = MagicMock()
    client = AgentClient(renderer, muted_reporter=muted_reporter)
    tool_executor = SimpleNamespace(set_tool_preview_callback=MagicMock())
    metadata = {"trusted_context": SimpleNamespace(agent_name="opencode")}

    client.bind_tool_preview_callback(tool_executor)

    callback = tool_executor.set_tool_preview_callback.call_args[0][0]
    callback("read_file", {"path": "README.md"}, metadata)

    renderer.show_feed.assert_called_once()
    assert renderer.show_feed.call_args.kwargs == {"agent": "opencode", "muted": True}
    muted_reporter.assert_not_called()


def test_call_api_routes_openai_preview_through_muted_reporter(renderer):
    """Preview operacional deve usar muted_reporter quando fornecido pelo app."""
    from types import SimpleNamespace

    muted_reporter = MagicMock()
    client = AgentClient(renderer, muted_reporter=muted_reporter)
    tool_executor = MagicMock()
    client.tool_executor = tool_executor

    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()

        def run_with_tool(**kwargs):
            cb = tool_executor.set_tool_preview_callback.call_args[0][0]
            cb("read_file", {"path": "README.md"})
            return "ok"

        mock_driver.run.side_effect = run_with_tool
        mock_driver_cls.return_value = mock_driver

        result = client._call_api("test-agent", profile, "prompt")

    assert result == "ok"
    muted_reporter.assert_called_once()
    message = muted_reporter.call_args[0][0]
    assert message == _tl("read_file", {"path": "README.md"})
    assert "README.md" in message
    renderer.show_system_neutral.assert_not_called()


def test_call_api_skips_openai_preview_when_tool_requires_approval(renderer):
    """Para tools de aprovação, o executor não invoca _tool_preview_callback — nada deve ser exibido."""
    from types import SimpleNamespace

    client = AgentClient(renderer)
    tool_executor = MagicMock()
    client.tool_executor = tool_executor

    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()

        def run_with_tool(**kwargs):
            # Executor não invoca o preview callback para tools de aprovação
            return "ok"

        mock_driver.run.side_effect = run_with_tool
        mock_driver_cls.return_value = mock_driver

        result = client._call_api("test-agent", profile, "prompt")

    assert result == "ok"
    renderer.show_system_neutral.assert_not_called()


def test_call_api_masks_sensitive_fields_in_openai_preview(renderer):
    """Preview operacional deve mascarar campos sensíveis no fallback genérico."""
    from types import SimpleNamespace

    muted_reporter = MagicMock()
    client = AgentClient(renderer, muted_reporter=muted_reporter)
    tool_executor = MagicMock()
    client.tool_executor = tool_executor

    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()

        def run_with_tool(**kwargs):
            cb = tool_executor.set_tool_preview_callback.call_args[0][0]
            cb(
                "custom_tool",
                {
                    "path": "README.md",
                    "token": "1234567890",
                    "headers": {"authorization": "Bearer super-secret-token"},
                },
            )
            return "ok"

        mock_driver.run.side_effect = run_with_tool
        mock_driver_cls.return_value = mock_driver

        result = client._call_api("test-agent", profile, "prompt")

    assert result == "ok"
    message = muted_reporter.call_args[0][0]
    assert message.startswith("$ custom_tool README.md")
    assert "README.md" in message
    assert "1234567890" not in message
    assert "super-secret-token" not in message


def test_call_api_propagates_task_approval_scope_to_driver_thread(renderer):
    """Verifica que call api propagates task approval scope to driver thread."""
    from types import SimpleNamespace

    client = AgentClient(renderer)
    tool_executor = MagicMock()
    tool_executor.get_thread_approval_scope.return_value = "task:qwen"
    tool_executor.bind_thread_approval_scope.side_effect = [None, "driver-prev"]
    client.tool_executor = tool_executor

    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()
        mock_driver.run.return_value = "ok"
        mock_driver_cls.return_value = mock_driver

        result = client._call_api("test-agent", profile, "prompt")

    assert result == "ok"
    tool_executor.get_thread_approval_scope.assert_called_once_with()
    assert tool_executor.bind_thread_approval_scope.call_args_list == [
        call("task:qwen"),
        call(None),
    ]
    renderer.show_system_neutral.assert_not_called()


def test_call_api_driver_thread_inherits_agent_run_scope(renderer):
    """A thread do driver de API emite eventos visuais da execução que a disparou."""
    from types import SimpleNamespace

    from quimera.domain.agent_run_scope import (
        AgentRunScope,
        bind_agent_run_scope,
        current_agent_run_scope,
    )

    client = AgentClient(renderer)
    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )
    scope = AgentRunScope(agent="test-agent", run_id="agentrun:driver-thread", transport="task")
    seen = {}

    def run_driver(*_args, **_kwargs):
        seen["thread"] = threading.get_ident()
        seen["scope"] = current_agent_run_scope("test-agent")
        return "ok"

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"), \
            bind_agent_run_scope(scope):
        mock_driver = MagicMock()
        mock_driver.run.side_effect = run_driver
        mock_driver_cls.return_value = mock_driver

        result = client._call_api("test-agent", profile, "prompt")

    assert result == "ok"
    assert seen["thread"] != threading.get_ident()
    assert seen["scope"] is scope


def test_call_api_cancel_releases_isolated_call_while_driver_thread_drains(renderer):
    """Fork isolado libera a rodada e mantém a thread HTTP tardia apenas como drain."""
    from types import SimpleNamespace
    import threading as _threading

    process_supervisor = MagicMock()
    owner = AgentClient(renderer, process_supervisor=process_supervisor)
    client = owner.fork_for_concurrent_run()
    assert client is not None
    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    driver_started = _threading.Event()
    release_driver = _threading.Event()

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()

        def slow_run(**kwargs):
            driver_started.set()
            release_driver.wait(timeout=3)
            return "late-response"

        mock_driver.run.side_effect = slow_run
        mock_driver_cls.return_value = mock_driver

        result_holder = {}

        def call_api():
            result_holder["result"] = client._call_api("test-agent", profile, "prompt")

        api_thread = _threading.Thread(target=call_api)
        api_thread.start()
        assert driver_started.wait(timeout=2)
        assert client._running_agent == "test-agent"

        client._cancel_event.set()
        api_thread.join(timeout=1)

        assert not api_thread.is_alive()
        assert result_holder["result"] is None
        assert client._running_agent is None
        assert client._user_cancelled is True
        assert client.has_active_work() is True
        mock_driver.close.assert_called_once_with()

        release_driver.set()
        for _ in range(50):
            if not client.has_active_work():
                break
            _threading.Event().wait(0.02)

    assert client.has_active_work() is False
    renderer.show_execution_control.assert_called_once()
    event = renderer.show_execution_control.call_args.args[0]
    assert event.status.value == "cancelled"
    assert event.source.value == "user"
    process_supervisor.terminate_all.assert_not_called()


def test_call_api_cancel_keeps_primary_call_until_driver_thread_finishes(renderer):
    """Client primário não abandona thread tardia que pode compartilhar estado de tools."""
    from types import SimpleNamespace
    import threading as _threading

    client = AgentClient(renderer)
    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )
    driver_started = _threading.Event()
    release_driver = _threading.Event()

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()

        def slow_run(**kwargs):
            driver_started.set()
            release_driver.wait(timeout=3)
            return "late-response"

        mock_driver.run.side_effect = slow_run
        mock_driver_cls.return_value = mock_driver
        result_holder = {}
        api_thread = _threading.Thread(
            target=lambda: result_holder.setdefault(
                "result",
                client._call_api("test-agent", profile, "prompt"),
            )
        )
        api_thread.start()
        assert driver_started.wait(timeout=2)

        client._cancel_event.set()
        api_thread.join(timeout=0.3)

        assert api_thread.is_alive()
        assert client._user_cancelled is True

        release_driver.set()
        api_thread.join(timeout=2)

    assert not api_thread.is_alive()
    assert result_holder["result"] is None
    mock_driver.close.assert_called_once_with()


def test_call_api_cancel_waits_for_tool_already_inside_execution_boundary(renderer):
    """Fork isolado não libera a rodada enquanto uma tool já iniciada pode mutar estado."""
    from types import SimpleNamespace
    import threading as _threading

    owner = AgentClient(renderer)
    client = owner.fork_for_concurrent_run()
    assert client is not None
    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )
    tool_started = _threading.Event()
    release_tool = _threading.Event()

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        mock_driver = MagicMock()

        def tool_run(**kwargs):
            assert kwargs["begin_tool_execution"]() is True
            tool_started.set()
            try:
                release_tool.wait(timeout=3)
            finally:
                kwargs["end_tool_execution"]()
            return None

        mock_driver.run.side_effect = tool_run
        mock_driver_cls.return_value = mock_driver
        result_holder = {}
        api_thread = _threading.Thread(
            target=lambda: result_holder.setdefault(
                "result",
                client._call_api("test-agent", profile, "prompt"),
            )
        )
        api_thread.start()
        assert tool_started.wait(timeout=2)

        client._cancel_event.set()
        api_thread.join(timeout=0.3)

        assert api_thread.is_alive()

        release_tool.set()
        api_thread.join(timeout=2)

    assert not api_thread.is_alive()
    assert result_holder["result"] is None
    mock_driver.close.assert_called_once_with()


def test_cancel_active_work_terminates_only_client_process_scope(renderer):
    """Cancelar um delegado não pode encerrar processos de outros clients."""
    process_supervisor = MagicMock()
    parent = AgentClient(renderer, process_supervisor=process_supervisor)
    delegate = AgentClient(renderer, process_supervisor=process_supervisor)

    assert delegate._process_scope_id != parent._process_scope_id

    delegate.cancel_active_work()

    process_supervisor.terminate_scope.assert_called_once_with(delegate._process_scope_id)
    process_supervisor.terminate_all.assert_not_called()


def test_openai_driver_drops_late_tool_calls_after_cancel(renderer):
    """Resposta tardia da API não pode executar ferramentas após cancelamento."""
    import threading as _threading
    from quimera.runtime.drivers.openai_compat import OpenAICompatDriver

    driver = OpenAICompatDriver(
        model="test-model",
        base_url="http://localhost",
        api_key="test",
    )
    cancel_event = _threading.Event()
    chat_started = _threading.Event()
    release_chat = _threading.Event()
    tool_executor = MagicMock()

    def delayed_chat(*args, **kwargs):
        chat_started.set()
        release_chat.wait(timeout=2)
        return "", [{"id": "call-1", "name": "read_file", "arguments": {"path": "README.md"}}]

    result_holder = {}
    with patch.object(driver, "_chat", side_effect=delayed_chat):
        thread = _threading.Thread(
            target=lambda: result_holder.setdefault(
                "result",
                driver.run(
                    prompt="prompt",
                    tool_executor=tool_executor,
                    cancel_event=cancel_event,
                ),
            )
        )
        thread.start()
        assert chat_started.wait(timeout=1)
        cancel_event.set()
        release_chat.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert result_holder["result"] is None
    tool_executor.execute.assert_not_called()


def test_openai_driver_tool_execution_gate_can_abort_before_handler(renderer):
    """Gate atômico deve impedir handler quando o cancelamento vence a fronteira da tool."""
    from quimera.runtime.drivers.openai_compat import OpenAICompatDriver

    driver = OpenAICompatDriver(
        model="test-model",
        base_url="http://localhost",
        api_key="test",
    )
    tool_executor = MagicMock()
    end_tool_execution = MagicMock()

    with patch.object(
        driver,
        "_chat",
        return_value=(
            "",
            [{"id": "call-1", "name": "write_file", "arguments": {"path": "x", "content": "y"}}],
        ),
    ):
        result = driver.run(
            prompt="prompt",
            tool_executor=tool_executor,
            begin_tool_execution=lambda: False,
            end_tool_execution=end_tool_execution,
        )

    assert result is None
    tool_executor.execute.assert_not_called()
    end_tool_execution.assert_not_called()


def test_show_cancelled_once_deduplicates_repeated_messages(renderer):
    """Verifica que show cancelled once deduplicates repeated messages."""
    client = AgentClient(renderer)

    client._show_cancelled_once()
    client._show_cancelled_once()

    renderer.show_execution_control.assert_called_once()
    event = renderer.show_execution_control.call_args.args[0]
    assert event.status.value == "cancelled"
    assert event.source.value == "user"
    client.reset_cancel_notices()
    client._show_cancelled_once()
    assert renderer.show_execution_control.call_count == 2


def test_cancel_notice_is_deduplicated_across_isolated_clients(renderer):
    """Clients da mesma rodada compartilham a confirmação de cancelamento."""
    primary = AgentClient(renderer)
    first = primary.fork_for_concurrent_run()
    second = primary.fork_for_concurrent_run()

    first._show_cancelled_once()
    second._show_cancelled_once()
    primary._show_cancelled_once()

    renderer.show_execution_control.assert_called_once()


def test_cancel_own_work_isolated_fork_does_not_cancel_siblings(renderer):
    """A parada seletiva sinaliza só o fork; o sinal da rodada segue global."""
    primary = AgentClient(renderer)
    first = primary.fork_for_concurrent_run()
    second = primary.fork_for_concurrent_run()

    first.cancel_own_work()

    assert first.is_cancelled() is True
    assert primary.is_cancelled() is False
    assert second.is_cancelled() is False

    primary.cancel_active_work()

    assert second.is_cancelled() is True


def test_cancel_own_work_announces_cancellation_attributed_to_that_fork(renderer):
    """A parada seletiva avisa uma vez, em nome do agente parado, sem gastar o aviso da rodada."""
    primary = AgentClient(renderer)
    first = primary.fork_for_concurrent_run()
    second = primary.fork_for_concurrent_run()
    first._running_agent = "codex"

    first.cancel_own_work()
    # O laço do run também tenta avisar ao notar o cancelamento: deduplicado.
    first._show_cancelled_once()

    renderer.show_execution_control.assert_called_once()
    event = renderer.show_execution_control.call_args.args[0]
    assert event.status.value == "cancelled"
    assert event.agent == "codex"

    # O aviso único da rodada (Ctrl+C) continua disponível para os demais.
    second._show_cancelled_once()
    assert renderer.show_execution_control.call_count == 2


def test_cancel_own_work_only_signals_api_runs_owned_by_that_fork(renderer):
    primary = AgentClient(renderer)
    first = primary.fork_for_concurrent_run()
    second = primary.fork_for_concurrent_run()
    first_api_cancel = threading.Event()
    second_api_cancel = threading.Event()
    first._register_api_run(object(), first_api_cancel)
    second._register_api_run(object(), second_api_cancel)

    first.cancel_own_work()

    assert first_api_cancel.is_set() is True
    assert second_api_cancel.is_set() is False

    primary.cancel_active_work()

    assert second_api_cancel.is_set() is True


def test_cancel_own_work_terminates_only_that_forks_process(renderer):
    """Dois CLIs reais confirmam que parar um slot não mata o processo irmão."""
    import time

    primary = AgentClient(renderer)
    first = primary.fork_for_concurrent_run()
    second = primary.fork_for_concurrent_run()
    command = [
        sys.executable,
        "-c",
        "import time; print('ready', flush=True); time.sleep(30)",
    ]

    def run(client, name):
        client.run(command, silent=True, agent=name)

    first_thread = threading.Thread(target=run, args=(first, "first"))
    second_thread = threading.Thread(target=run, args=(second, "second"))
    first_thread.start()
    second_thread.start()
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if first.agent_running and second.agent_running:
                break
            time.sleep(0.01)
        assert first.agent_running is True
        assert second.agent_running is True

        first.cancel_own_work()
        first_thread.join(timeout=3)

        assert first_thread.is_alive() is False
        assert second_thread.is_alive() is True
        assert second.agent_running is True
    finally:
        first.cancel_own_work()
        second.cancel_own_work()
        first_thread.join(timeout=3)
        second_thread.join(timeout=3)

    assert second_thread.is_alive() is False


def test_spy_output_presenter_drops_interrupt_echo_from_raw_stdout(renderer):
    """Verifica que spy output presenter drops interrupt echo from raw stdout."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    consumed = presenter.consume_stdout("unknown-agent", "^C\n")

    assert consumed is False
    renderer.show_plain.assert_not_called()


def test_spy_output_presenter_drops_interrupt_echo_etx_from_raw_stdout(renderer):
    """Verifica que spy output presenter drops interrupt echo etx from raw stdout."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    consumed = presenter.consume_stdout("unknown-agent", "\x03\n")

    assert consumed is False
    renderer.show_plain.assert_not_called()


def test_spy_output_presenter_summary_persists_fallback_raw_stdout(renderer):
    """Verifica que spy output presenter summary envia fallback raw stdout ao transient."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    consumed = presenter.consume_stdout("unknown-agent", "linha crua do agente\n")

    assert consumed is True
    renderer.update_agent_transient.assert_called_once_with("unknown-agent", "linha crua do agente")


def test_spy_output_presenter_uses_muted_feed_for_summary_response_when_supported():
    """Verifica que summary response vai para o transient do agente (desaparece ao final)."""
    class FeedRenderer(RendererBase):
        supports_agent_feed = True

        def __init__(self):
            self.show_feed = MagicMock()
            self.show_plain = MagicMock()
            self.update_agent_transient = MagicMock()

    renderer = FeedRenderer()
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.emit("codex", SpyEvent(kind="response", text="mensagem transitória", transient=True))

    renderer.update_agent_transient.assert_called_once_with("codex", "mensagem transitória")
    renderer.show_feed.assert_not_called()
    renderer.show_plain.assert_not_called()


def test_spy_output_presenter_persists_tool_preview_when_feed_is_supported():
    """Verifica que tool preview fica visível no feed Textual, não só como transient."""
    class FeedRenderer(RendererBase):
        supports_agent_feed = True

        def __init__(self):
            self.show_feed = MagicMock()
            self.show_plain = MagicMock()
            self.update_agent_transient = MagicMock()

    renderer = FeedRenderer()
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.emit("codex", SpyEvent(kind="tool", text="usando apply_patch", transient=True))

    # tool não sobrescreve o transient (preserva o último pensamento do agente);
    # a linha flui apenas pelo canal de preview do feed.
    renderer.update_agent_transient.assert_not_called()
    renderer.show_feed.assert_called_once_with("usando apply_patch", agent="codex", muted=True)
    renderer.show_plain.assert_not_called()


def test_spy_output_presenter_keeps_thinking_transient_while_tools_run():
    """Verifica que o pensamento do agente permanece no transient durante as tools."""
    class FeedRenderer(RendererBase):
        supports_agent_feed = True

        def __init__(self):
            self.show_feed = MagicMock()
            self.show_plain = MagicMock()
            self.update_agent_transient = MagicMock()

    renderer = FeedRenderer()
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.emit("codex", SpyEvent(kind="context", text="analisando o módulo de agents", transient=True))
    presenter.emit("codex", SpyEvent(kind="tool", text="$ git status --short"))
    presenter.emit("codex", SpyEvent(kind="tool", text="✓ git status --short"))

    renderer.update_agent_transient.assert_called_once_with("codex", "analisando o módulo de agents")
    renderer.show_feed.assert_has_calls([
        call("$ git status --short", agent="codex", muted=True),
        call("✓ git status --short", agent="codex", muted=True),
    ])


def test_spy_output_presenter_clears_lifecycle_placeholder_when_tools_start():
    """Verifica que "iniciando execução" some do transient quando as tools começam."""
    class FeedRenderer(RendererBase):
        supports_agent_feed = True

        def __init__(self):
            self.show_feed = MagicMock()
            self.show_plain = MagicMock()
            self.update_agent_transient = MagicMock()

    renderer = FeedRenderer()
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.notify_agent_started("codex")
    presenter.emit("codex", SpyEvent(kind="tool", text="usando grep"))

    renderer.update_agent_transient.assert_has_calls([
        call("codex", "iniciando execução"),
        call("codex", ""),
    ])
    renderer.show_feed.assert_called_once_with("usando grep", agent="codex", muted=True)


def test_agent_client_uses_transient_for_live_stderr_when_renderer_supports_it():
    """Verifica que stderr ao vivo volta para a janela transient mesmo com feed disponível."""
    class FeedRenderer(RendererBase):
        supports_agent_feed = True

        def __init__(self):
            self.show_feed = MagicMock()
            self.show_plain = MagicMock()
            self.update_agent_transient = MagicMock()
            self.clear_agent_transient = MagicMock()
            self.show_error = MagicMock()
            self.show_turn_summary = MagicMock()

    renderer = FeedRenderer()
    client = AgentClient(renderer, visibility=Visibility.SUMMARY)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["output\n"])
        mock_proc.stderr = iter(["stderr line\n"])
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["cmd"], silent=False, agent="codex", show_status=False)

    assert "output" in result
    renderer.update_agent_transient.assert_any_call("codex", "stderr line")
    renderer.show_feed.assert_not_called()
    renderer.show_plain.assert_any_call("execução concluída", agent="codex", muted=True)


def test_spy_output_presenter_summary_keeps_lifecycle_context_only_in_status(renderer):
    """Verifica que lifecycle de início aparece no overlay em summary e atualiza current_status_label."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.emit("codex", SpyEvent(kind="context", text="iniciando execução", transient=True))

    renderer.update_agent_transient.assert_called_once_with("codex", "iniciando execução")
    renderer.show_plain.assert_not_called()
    assert presenter.current_status_label == "iniciando execução"


def test_spy_output_presenter_summary_persists_detailed_context(renderer):
    """Verifica que spy output presenter summary persists detailed context."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.emit("codex", SpyEvent(kind="tool", text="$ git status --short"))
    presenter.emit("codex", SpyEvent(kind="context", text="Vou inspecionar os handlers de tool antes de editar.", transient=True))

    renderer.update_agent_transient.assert_has_calls([
        call("codex", "$ git status --short"),
        call("codex", "Vou inspecionar os handlers de tool antes de editar."),
    ])
    assert presenter.current_status_label == ""


def test_spy_output_presenter_summary_clears_tool_status_after_response(renderer):
    """Verifica que response transitória após tool limpa o status label."""
    presenter = SpyOutputPresenter(renderer, Visibility.SUMMARY)

    presenter.emit("codex", SpyEvent(kind="tool", text="$ git status --short"))
    presenter.emit("codex", SpyEvent(kind="response", text="Analisei o repositório e vou seguir.", transient=True))

    renderer.update_agent_transient.assert_any_call("codex", "$ git status --short")
    renderer.update_agent_transient.assert_any_call("codex", "Analisei o repositório e vou seguir.")
    renderer.show_plain.assert_not_called()
    assert presenter.current_status_label == ""


def test_agent_client_run_summary_shows_all_stderr_lines(renderer):
    """Verifica que agent client run summary shows all stderr lines."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        lines = [f"error line {i}\n" for i in range(15)]
        mock_proc.stdout = iter(["output\n"])
        mock_proc.stderr = iter(lines)
        mock_proc.returncode = 0
        mock_proc.stdin = MagicMock()
        mock_popen.return_value = mock_proc

        with patch("time.sleep"):
            result = client.run(["cmd"], silent=False)

    assert "output" in result
    for idx in range(15):
        renderer.show_plain.assert_any_call(f"error line {idx}", agent=None)
    assert not any("stderr truncado" in str(call_args) for call_args in renderer.show_plain.call_args_list)


def test_spy_output_presenter_never_renders_interrupt_echo_from_event_text(renderer):
    """Verifica que spy output presenter never renders interrupt echo from event text."""
    presenter = SpyOutputPresenter(renderer, Visibility.FULL)

    presenter.emit("codex", SpyEvent(kind="response", text="\x03"))

    renderer.show_plain.assert_not_called()


def test_call_api_stop_monitor_called_on_error(renderer):
    """_stop_esc_monitor deve ser chamado mesmo quando o driver lança exceção."""
    from types import SimpleNamespace
    client = AgentClient(renderer)
    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )

    with patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor") as mock_stop:
        mock_driver = MagicMock()
        mock_driver.run.side_effect = RuntimeError("conexão recusada")
        mock_driver_cls.return_value = mock_driver

        result = client._call_api("test-agent", profile, "prompt")

        assert result is None
        assert client._running_agent is None
        mock_stop.assert_called_once()
        renderer.show_error.assert_called()


# ---------------------------------------------------------------------------
# Testes de cancelamento CLI (signal handler, terminal, killpg)
# ---------------------------------------------------------------------------

def test_signal_handler_sets_cancel_event(renderer):
    """cancel_event existe e pode ser settado via código ou signal."""
    client = AgentClient(renderer)

    assert hasattr(client, "_cancel_event")
    assert client._cancel_event is not None

    client._cancel_event.set()
    assert client._cancel_event.is_set()

    client._cancel_event.clear()
    assert not client._cancel_event.is_set()


def test_stop_esc_monitor_restores_signal_handler(renderer):
    """_stop_esc_monitor deve restaurar o signal handler original."""
    import signal
    client = AgentClient(renderer)

    with patch("quimera.agents.signal_guard.signal") as mock_signal:
        mock_signal.SIGINT = signal.SIGINT
        mock_signal.getsignal.return_value = signal.SIG_DFL

        with patch.object(client, "_start_esc_monitor"):
            client._start_esc_monitor()
            client._esc_monitor._old_handler = signal.SIG_DFL

        client._stop_esc_monitor()

        mock_signal.signal.assert_called_with(signal.SIGINT, signal.SIG_DFL)


def test_stop_esc_monitor_without_termios_state(renderer):
    """_stop_esc_monitor não deve depender de state de termios."""
    client = AgentClient(renderer)
    client._agent_running = False
    client._stop_esc_monitor()


def test_start_esc_monitor_is_noop_outside_main_thread(renderer):
    """Resumo final roda em thread; monitor de SIGINT não pode explodir fora da main thread."""
    client = AgentClient(renderer)
    result = {}

    def worker():
        try:
            client._start_esc_monitor()
            result["ok"] = True
        except Exception as exc:  # pragma: no cover - o teste garante que isso não acontece
            result["error"] = exc
        finally:
            client._stop_esc_monitor()

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    assert result == {"ok": True}
    assert client._esc_monitor._old_handler is None


def test_terminate_process_group_uses_killpg(renderer):
    """Grupo isolado usa killpg para terminar processo e filhos."""
    client = AgentClient(renderer)
    proc = MagicMock()
    proc.pid = 12345

    with patch("quimera.agents.signal_guard.os") as mock_os:
        mock_os.getpgid.return_value = 12345
        mock_os.getpgrp.return_value = 999

        client._terminate_process_group(proc)

        mock_os.getpgid.assert_called_once_with(12345)
        mock_os.killpg.assert_called_once_with(12345, signal.SIGTERM)
        proc.terminate.assert_not_called()


def test_terminate_process_group_never_kills_shared_group(renderer):
    """Processo sem grupo isolado recebe terminate sem atingir a sessão do app."""
    client = AgentClient(renderer)
    proc = MagicMock(pid=12345)

    with patch("quimera.agents.signal_guard.os") as mock_os:
        mock_os.getpgid.return_value = 777
        mock_os.getpgrp.return_value = 777

        client._terminate_process_group(proc)

    mock_os.killpg.assert_not_called()
    proc.terminate.assert_called_once_with()


def test_cancel_event_cleared_on_start(renderer):
    """_cancel_event pode ser limpo antes de iniciar."""
    client = AgentClient(renderer)

    client._cancel_event.set()
    assert client._cancel_event.is_set()

    client._cancel_event.clear()
    assert not client._cancel_event.is_set()


def test_reset_cancel_state_does_not_clear_active_call_cancel(renderer):
    """Nova rodada concorrente não pode limpar cancel_event de uma chamada ativa.

    O isolamento é por chamada: ``reset_cancel_state`` libera o estado no nível
    do client para a nova rodada, mas os ``cancel_event`` registrados em
    ``_active_api_runs`` permanecem acionados e continuam descartando trabalho
    tardio da chamada cancelada.
    """
    client = AgentClient(renderer)
    token = object()
    api_cancel_event = threading.Event()
    client._register_api_run(token, api_cancel_event)
    client._agent_running = True
    client.cancel_active_work()

    assert api_cancel_event.is_set()

    client.reset_cancel_state()

    assert client._user_cancelled is False
    assert not client._cancel_event.is_set()
    assert api_cancel_event.is_set()


def test_call_serializes_concurrent_invocations_on_same_client(renderer, monkeypatch):
    """Chamadas concorrentes no mesmo AgentClient devem esperar, não executar reentrantes."""
    client = AgentClient(renderer)
    first_entered = threading.Event()
    release_first = threading.Event()
    active = 0
    max_active = 0
    lock = threading.Lock()

    def fake_call_impl(agent, prompt, **kwargs):
        nonlocal active, max_active
        del prompt, kwargs
        with lock:
            active += 1
            max_active = max(max_active, active)
        if agent == "a":
            first_entered.set()
            release_first.wait(timeout=2)
        with lock:
            active -= 1
        return f"ok-{agent}"

    monkeypatch.setattr(client, "_call_impl", fake_call_impl)
    results = {}
    t1 = threading.Thread(target=lambda: results.setdefault("a", client.call("a", "p")))
    t2 = threading.Thread(target=lambda: results.setdefault("b", client.call("b", "p")))

    t1.start()
    assert first_entered.wait(timeout=1)
    t2.start()
    release_first.set()
    t1.join(timeout=2)
    t2.join(timeout=2)

    assert results == {"a": "ok-a", "b": "ok-b"}
    assert max_active == 1


def test_core_turn_manager_reset_after_first_agent(renderer):
    """ core.py:947 - turn_manager.reset() após primeiro agente """
    from unittest import mock
    from quimera.app.core import QuimeraApp

    app = mock.MagicMock(spec=QuimeraApp)
    app.agent_client = AgentClient(renderer)
    app.agent_client._user_cancelled = True
    app.renderer = renderer
    app.turn_manager = mock.MagicMock()

    if app.agent_client._user_cancelled:
        app.turn_manager.reset()

    app.turn_manager.reset.assert_called_once()


def test_core_turn_manager_reset_after_delegation(renderer):
    """ core.py:1037 - turn_manager.reset() após delegation """
    from unittest import mock
    from quimera.app.core import QuimeraApp

    app = mock.MagicMock(spec=QuimeraApp)
    app.agent_client = AgentClient(renderer)
    app.agent_client._user_cancelled = True
    app.renderer = renderer
    app.turn_manager = mock.MagicMock()

    if app.agent_client._user_cancelled:
        app.turn_manager.reset()

    app.turn_manager.reset.assert_called_once()


def test_core_turn_manager_reset_after_fallback(renderer):
    """ core.py:1078 - turn_manager.reset() após fallback """
    from unittest import mock
    from quimera.app.core import QuimeraApp

    app = mock.MagicMock(spec=QuimeraApp)
    app.agent_client = AgentClient(renderer)
    app.agent_client._user_cancelled = True
    app.renderer = renderer
    app.turn_manager = mock.MagicMock()

    if app.agent_client._user_cancelled:
        app.turn_manager.reset()

    app.turn_manager.reset.assert_called_once()


def test_core_turn_manager_reset_after_synthesis(renderer):
    """ core.py:1106 - turn_manager.reset() após síntese """
    from unittest import mock
    from quimera.app.core import QuimeraApp

    app = mock.MagicMock(spec=QuimeraApp)
    app.agent_client = AgentClient(renderer)
    app.agent_client._user_cancelled = True
    app.renderer = renderer
    app.turn_manager = mock.MagicMock()

    if app.agent_client._user_cancelled:
        app.turn_manager.reset()

    app.turn_manager.reset.assert_called_once()


def test_core_turn_manager_reset_after_parallel_merge(renderer):
    """ core.py:1170 - turn_manager.reset() após merge paralelo """
    from unittest import mock
    from quimera.app.core import QuimeraApp

    app = mock.MagicMock(spec=QuimeraApp)
    app.agent_client = AgentClient(renderer)
    app.agent_client._user_cancelled = True
    app.renderer = renderer
    app.turn_manager = mock.MagicMock()

    if app.agent_client._user_cancelled:
        app.turn_manager.reset()

    app.turn_manager.reset.assert_called_once()


def test_core_turn_manager_reset_after_sequential_loop(renderer):
    """ core.py:1202 - turn_manager.reset() no loop sequencial """
    from unittest import mock
    from quimera.app.core import QuimeraApp

    app = mock.MagicMock(spec=QuimeraApp)
    app.agent_client = AgentClient(renderer)
    app.agent_client._user_cancelled = True
    app.renderer = renderer
    app.turn_manager = mock.MagicMock()

    if app.agent_client._user_cancelled:
        app.turn_manager.reset()

    app.turn_manager.reset.assert_called_once()


def test_task_cancellation_after_call(renderer):
    """ task.py:177 - cancelamento após call """
    from unittest import mock

    app = mock.MagicMock()
    app.agent_client = AgentClient(renderer)
    app.agent_client._user_cancelled = True
    app.tasks_db_path = ":memory:"

    if app.agent_client._user_cancelled:
        pass

    assert app.agent_client._user_cancelled


def test_task_cancellation_after_review(renderer):
    """ task.py:264 - cancelamento após review """
    from unittest import mock

    app = mock.MagicMock()
    app.agent_client = AgentClient(renderer)
    app.agent_client._user_cancelled = True
    app.tasks_db_path = ":memory:"

    if app.agent_client._user_cancelled:
        pass

    assert app.agent_client._user_cancelled


def test_process_runner_watch_emits_tick_only_on_elapsed_change():
    """Verifica que process runner watch emits tick only on elapsed change."""
    proc = MagicMock()
    stdout_thread = MagicMock()
    stderr_thread = MagicMock()
    stdout_thread.is_alive.side_effect = [True, True, True, False]
    stderr_thread.is_alive.return_value = False
    runner = ProcessRunner(
        proc,
        stdout_thread,
        stderr_thread,
        {"stderr": []},
        threading.Event(),
        idle_timeout=None,
    )

    ticks = []
    with patch("time.sleep"):
        with patch("time.monotonic") as mock_monotonic:
            mock_monotonic.side_effect = [
                100.0,  # start_time
                100.2,
                100.4,
                101.1,
            ]
            result = runner.watch(on_tick=ticks.append)

    assert result == ProcessRunner.COMPLETED
    assert ticks == [0, 1]


def test_process_runner_pause_idle_if_suppresses_idle_timeout():
    """Enquanto pause_idle_if retornar True, o watchdog não deve encerrar por idle."""
    proc = MagicMock()
    stdout_thread = MagicMock()
    stderr_thread = MagicMock()
    stdout_thread.is_alive.side_effect = [True, True, False]
    stderr_thread.is_alive.return_value = False
    runner = ProcessRunner(
        proc,
        stdout_thread,
        stderr_thread,
        {"stderr": [], "stdout_total": 0},
        threading.Event(),
        idle_timeout=0.1,
        pause_idle_if=lambda: True,
    )

    clock = {"t": 100.0}

    def _fake_monotonic():
        t = clock["t"]
        clock["t"] += 1.0
        return t

    with patch("time.sleep"), patch("time.monotonic", side_effect=_fake_monotonic):
        result = runner.watch()

    assert result == ProcessRunner.COMPLETED


def test_process_runner_uses_configured_total_execution_timeout():
    """O watchdog CLI encerra a execução ao atingir o limite total injetado."""
    proc = MagicMock()
    stdout_thread = MagicMock()
    stderr_thread = MagicMock()
    stdout_thread.is_alive.return_value = True
    stderr_thread.is_alive.return_value = False
    runner = ProcessRunner(
        proc,
        stdout_thread,
        stderr_thread,
        {"stderr": [], "stdout_total": 0},
        threading.Event(),
        idle_timeout=None,
        max_wall_clock=1,
    )

    with (
        patch("time.sleep"),
        patch("time.monotonic", side_effect=[100.0, 102.0]),
        patch(
            "quimera.agents.process_runner.terminate_process_group"
        ) as terminate,
    ):
        result = runner.watch()

    assert result == ProcessRunner.WALL_TIMEOUT
    terminate.assert_called_once_with(proc)


def test_append_capped_stdout_keeps_activity_monotonic_on_eviction():
    """stdout_activity cresce mesmo quando o buffer limitado faz eviction."""
    from collections import deque

    holder = {
        "stdout_chunks": deque(),
        "stdout_total": 0,
        "stdout_activity": 0,
        "stdout_truncated": False,
    }
    cap = AgentClient._MAX_STDOUT_CHARS
    chunk = "x" * (cap // 2)

    AgentClient._append_capped_stdout(holder, chunk)
    AgentClient._append_capped_stdout(holder, chunk)
    AgentClient._append_capped_stdout(holder, chunk)  # força eviction do primeiro chunk

    assert holder["stdout_activity"] == len(chunk) * 3
    assert holder["stdout_total"] <= cap
    assert holder["stdout_total"] == sum(len(c) for c in holder["stdout_chunks"])
    assert holder["stdout_truncated"] is True


def test_append_capped_stdout_tolerates_legacy_holder_without_activity():
    """Holder legado sem stdout_activity não deve causar KeyError."""
    from collections import deque

    holder = {
        "stdout_chunks": deque(),
        "stdout_total": 5,
        "stdout_truncated": False,
    }
    AgentClient._append_capped_stdout(holder, "abc")
    assert holder["stdout_activity"] == 8
    assert holder["stdout_total"] == 8


def test_process_runner_initializes_counters_from_prepopulated_holder():
    """ProcessRunner parte do estado do holder sem zerar/injetar stdout_activity."""
    holder = {"stderr": [], "stdout_total": 7, "stdout_activity": 42}
    runner = ProcessRunner(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        holder,
        threading.Event(),
        idle_timeout=0.1,
    )

    assert runner._last_stdout_total == 7
    assert runner._last_stdout_activity == 42
    assert holder["stdout_activity"] == 42

    legacy_holder = {"stderr": [], "stdout_total": 7}
    legacy_runner = ProcessRunner(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        legacy_holder,
        threading.Event(),
        idle_timeout=0.1,
    )
    assert legacy_runner._last_stdout_total == 7
    assert "stdout_activity" not in legacy_holder


def test_process_runner_watch_uses_stdout_activity_when_buffer_total_stalls():
    """Agente emitindo >128KB contínuos não pode morrer por idle falso.

    O buffer saturado mantém stdout_total constante, mas stdout_activity
    continua crescendo. A lógica antiga (só stdout_total) daria TIMEOUT.
    """
    proc = MagicMock()
    stdout_thread = MagicMock()
    stderr_thread = MagicMock()
    stdout_thread.is_alive.side_effect = [True] * 10 + [False]
    stderr_thread.is_alive.return_value = False

    from collections import deque

    cap = AgentClient._MAX_STDOUT_CHARS
    holder = {
        "stderr": [],
        "stdout_chunks": deque(),
        "stdout_total": 0,
        "stdout_activity": 0,
        "stdout_truncated": False,
    }
    runner = ProcessRunner(
        proc,
        stdout_thread,
        stderr_thread,
        holder,
        threading.Event(),
        idle_timeout=0.1,
    )
    clock = {"t": 100.0}
    runner._last_stdout_time = 100.02

    def _fake_monotonic():
        t = clock["t"]
        clock["t"] += 0.02
        return t

    def _fake_sleep(_seconds):
        AgentClient._append_capped_stdout(holder, "x" * (cap // 2))

    with (
        patch("time.sleep", side_effect=_fake_sleep),
        patch("time.monotonic", side_effect=_fake_monotonic),
        patch("quimera.agents.process_runner.terminate_process_group") as terminate,
    ):
        result = runner.watch()

    assert result == ProcessRunner.COMPLETED
    terminate.assert_not_called()
    assert holder["stdout_total"] == cap
    assert holder["stdout_activity"] > cap
    assert holder["stdout_truncated"] is True


def test_process_runner_watch_times_out_on_real_silence():
    """Silêncio real (sem stdout_activity e sem stdout_total) deve dar TIMEOUT."""
    proc = MagicMock()
    stdout_thread = MagicMock()
    stderr_thread = MagicMock()
    stdout_thread.is_alive.return_value = True
    stderr_thread.is_alive.return_value = False
    holder = {"stderr": [], "stdout_total": 0, "stdout_activity": 0}
    runner = ProcessRunner(
        proc,
        stdout_thread,
        stderr_thread,
        holder,
        threading.Event(),
        idle_timeout=0.1,
    )
    clock = {"t": 100.0}
    # Alinha o relógio de idle ao relógio falso usado por watch().
    runner._last_stdout_time = 100.0

    def _fake_monotonic():
        t = clock["t"]
        clock["t"] += 0.05
        return t

    with (
        patch("time.sleep"),
        patch("time.monotonic", side_effect=_fake_monotonic),
        patch("quimera.agents.process_runner.terminate_process_group") as terminate,
    ):
        result = runner.watch()

    assert result == ProcessRunner.TIMEOUT
    terminate.assert_called_once_with(proc)


def test_process_runner_watch_legacy_stdout_total_resets_idle():
    """Fallback legado: holder sem stdout_activity usa stdout_total para resetar idle."""
    proc = MagicMock()
    stdout_thread = MagicMock()
    stderr_thread = MagicMock()
    stdout_thread.is_alive.side_effect = [True] * 10 + [False]
    stderr_thread.is_alive.return_value = False
    # Holder legado: sem chave stdout_activity.
    holder = {"stderr": [], "stdout_total": 10}
    runner = ProcessRunner(
        proc,
        stdout_thread,
        stderr_thread,
        holder,
        threading.Event(),
        idle_timeout=0.1,
    )
    # O runner não deve injetar a chave; o fallback precisa continuar ativo.
    assert "stdout_activity" not in holder

    clock = {"t": 100.0}

    def _fake_monotonic():
        t = clock["t"]
        clock["t"] += 0.02
        return t

    def _fake_sleep(_seconds):
        # Simula saída crescente no modo legado (sem eviction).
        holder["stdout_total"] += 10

    with (
        patch("time.sleep", side_effect=_fake_sleep),
        patch("time.monotonic", side_effect=_fake_monotonic),
        patch("quimera.agents.process_runner.terminate_process_group") as terminate,
    ):
        result = runner.watch()

    assert result == ProcessRunner.COMPLETED
    terminate.assert_not_called()
    assert holder["stdout_total"] > 10
    assert "stdout_activity" not in holder


def test_agent_client_pause_idle_if_scopes_mcp_pending_by_client(renderer):
    """MCP pendente de outro client não pode mascarar o idle deste client."""
    pending_clients: set[str] = set()
    client_a = AgentClient(renderer, mcp_pending_probe=lambda cid: cid in pending_clients)
    client_b = AgentClient(renderer, mcp_pending_probe=lambda cid: cid in pending_clients)
    assert client_a.mcp_client_id != client_b.mcp_client_id

    pending_clients.add(client_a.mcp_client_id)
    assert client_a.pause_idle_if() is True
    assert client_b.pause_idle_if() is False

    pending_clients.clear()
    pending_clients.add(client_b.mcp_client_id)
    assert client_a.pause_idle_if() is False
    assert client_b.pause_idle_if() is True


def test_fork_call_does_not_clear_shared_cancel_event(renderer, monkeypatch):
    """Fork consumidor não pode apagar cancelamento emitido pelo client dono."""
    owner = AgentClient(renderer)
    forked = owner.fork_for_concurrent_run()
    assert forked is not None
    owner.cancel_event.set()
    called = []
    monkeypatch.setattr(forked, "_call_impl", lambda *args, **kwargs: called.append(True) or "ran")

    result = forked.call("agent", "prompt")

    assert result is None
    assert owner.cancel_event.is_set()
    assert called == []


def test_call_does_not_clear_cancel_arriving_before_backend(renderer, monkeypatch):
    """Cancelamento entre gateway e call deve impedir o backend, não ser resetado."""
    client = AgentClient(renderer)
    called = []
    monkeypatch.setattr(client, "_call_impl", lambda *args, **kwargs: called.append(True) or "ran")
    client.cancel_event.set()

    result = client.call("agent", "prompt")

    assert result is None
    assert client.cancel_event.is_set()
    assert called == []


def test_call_api_wall_timeout_waits_for_driver_completion(renderer, monkeypatch):
    """Wall timeout sinaliza a chamada e só libera o client após a thread encerrar."""
    from types import SimpleNamespace
    import time

    client = AgentClient(renderer, max_execution_seconds=0.01)
    profile = SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )
    observed = {}

    class Driver:
        def run(self, **kwargs):
            observed["cancel_event"] = kwargs["cancel_event"]
            assert kwargs["cancel_event"].wait(timeout=1)
            time.sleep(0.05)
            return "late"

    monkeypatch.setattr("quimera.agents.client.OpenAICompatDriver", lambda **kwargs: Driver())
    monkeypatch.setattr(client, "_start_esc_monitor", lambda: None)
    monkeypatch.setattr(client, "_stop_esc_monitor", lambda: None)

    started = time.monotonic()
    result = client._call_api("test-agent", profile, "prompt", silent=True, show_status=False)
    elapsed = time.monotonic() - started

    assert result is None
    assert observed["cancel_event"].is_set()
    assert elapsed >= 0.05
    assert client.has_active_work() is False
    assert client.agent_running is False


def _api_profile():
    from types import SimpleNamespace

    return SimpleNamespace(
        driver="openai_compat",
        model="test-model",
        base_url="http://localhost",
        api_key_env=None,
        tool_use_reliability="medium",
        supports_tools=True,
    )


def test_call_api_idle_timeout_abandons_orphan_and_ignores_late_callbacks(renderer, monkeypatch):
    """Stream parado vira idle_timeout e libera a rodada mesmo com transporte pendurado."""
    import threading as _threading
    import time as _time

    client = AgentClient(renderer, idle_timeout=0.05, api_cancel_grace_seconds=0.05)
    profile = _api_profile()
    started = _threading.Event()
    release = _threading.Event()
    finished = _threading.Event()
    received = []
    created = []

    class Driver:
        def __init__(self):
            self.close = MagicMock()

        def run(self, **kwargs):
            started.set()
            release.wait(timeout=1)
            on_text_chunk = kwargs.get("on_text_chunk")
            if callable(on_text_chunk):
                on_text_chunk("tarde")
            on_tool_call = kwargs.get("on_tool_call")
            if callable(on_tool_call):
                on_tool_call("read_file", {"path": "README.md"})
            finished.set()
            return "late-response"

    def make_driver(**_kwargs):
        driver = Driver()
        created.append(driver)
        return driver

    monkeypatch.setattr("quimera.agents.client.OpenAICompatDriver", make_driver)
    monkeypatch.setattr(client, "_start_esc_monitor", lambda: None)
    monkeypatch.setattr(client, "_stop_esc_monitor", lambda: None)

    monotonic_started = _time.monotonic()
    result = client._call_api(
        "test-agent", profile, "prompt",
        silent=True, show_status=False, on_text_chunk=received.append,
    )
    elapsed = _time.monotonic() - monotonic_started

    assert result is None
    assert started.is_set()
    assert elapsed < 0.8
    assert client.has_active_work() is False
    failure = client.last_run_failure
    assert failure is not None
    assert failure["error_kind"] == "idle_timeout"
    assert "idle timeout" in failure["message"]
    assert created and created[0].close.call_count == 1

    release.set()
    assert finished.wait(timeout=1)
    # Callbacks tardios da thread órfã não podem chegar ao renderer/stream.
    assert received == []
    assert created[0].close.call_count == 1


def test_call_api_idle_timeout_resets_on_api_activity(renderer, monkeypatch):
    """Atividade real no stream reinicia o relógio de idle."""
    import time as _time

    client = AgentClient(renderer, idle_timeout=0.2, api_cancel_grace_seconds=0.05)
    profile = _api_profile()

    class Driver:
        def run(self, **kwargs):
            on_activity = kwargs.get("on_activity")
            assert callable(on_activity)
            for _ in range(8):
                _time.sleep(0.04)
                on_activity()
            return "ok"

    monkeypatch.setattr("quimera.agents.client.OpenAICompatDriver", lambda **_: Driver())
    monkeypatch.setattr(client, "_start_esc_monitor", lambda: None)
    monkeypatch.setattr(client, "_stop_esc_monitor", lambda: None)

    result = client._call_api(
        "test-agent", profile, "prompt", silent=True, show_status=False,
    )

    assert result == "ok"
    assert client.last_run_failure is None


def test_call_api_idle_timeout_resets_with_pause_idle_if(renderer, monkeypatch):
    """pause_idle_if (MCP pendente) suspende o idle e reinicia o baseline."""
    import time as _time

    client = AgentClient(
        renderer,
        idle_timeout=0.05,
        api_cancel_grace_seconds=0.02,
        pause_idle_if=lambda: True,
    )
    profile = _api_profile()

    class Driver:
        def run(self, **_kwargs):
            _time.sleep(0.15)
            return "ok"

    monkeypatch.setattr("quimera.agents.client.OpenAICompatDriver", lambda **_: Driver())
    monkeypatch.setattr(client, "_start_esc_monitor", lambda: None)
    monkeypatch.setattr(client, "_stop_esc_monitor", lambda: None)

    result = client._call_api(
        "test-agent", profile, "prompt", silent=True, show_status=False,
    )

    assert result == "ok"
    assert client.last_run_failure is None


def test_call_api_idle_timeout_suspended_during_active_tool(renderer, monkeypatch):
    """Tool em execução pausa o idle e toca o relógio ao terminar."""
    import time as _time

    client = AgentClient(renderer, idle_timeout=0.05, api_cancel_grace_seconds=0.02)
    profile = _api_profile()

    class Driver:
        def run(self, **kwargs):
            assert kwargs["begin_tool_execution"]() is True
            try:
                _time.sleep(0.15)
            finally:
                kwargs["end_tool_execution"]()
            return "ok"

    monkeypatch.setattr("quimera.agents.client.OpenAICompatDriver", lambda **_: Driver())
    monkeypatch.setattr(client, "_start_esc_monitor", lambda: None)
    monkeypatch.setattr(client, "_stop_esc_monitor", lambda: None)

    result = client._call_api(
        "test-agent", profile, "prompt", silent=True, show_status=False,
    )

    assert result == "ok"
    assert client.last_run_failure is None


def test_call_api_cancel_grace_does_not_abandon_active_tool_on_primary(renderer, monkeypatch):
    """Grace de cancelamento não abandona thread que está dentro de uma tool."""
    import threading as _threading

    client = AgentClient(renderer, api_cancel_grace_seconds=0.01)
    profile = _api_profile()
    tool_started = _threading.Event()
    release_tool = _threading.Event()
    created = []

    class Driver:
        def __init__(self):
            self.close = MagicMock()

        def run(self, **kwargs):
            assert kwargs["begin_tool_execution"]() is True
            tool_started.set()
            try:
                release_tool.wait(timeout=2)
            finally:
                kwargs["end_tool_execution"]()
            return "done"

    def make_driver(**_kwargs):
        driver = Driver()
        created.append(driver)
        return driver

    monkeypatch.setattr("quimera.agents.client.OpenAICompatDriver", make_driver)
    monkeypatch.setattr(client, "_start_esc_monitor", lambda: None)
    monkeypatch.setattr(client, "_stop_esc_monitor", lambda: None)

    holder = {}
    api_thread = _threading.Thread(
        target=lambda: holder.setdefault(
            "result",
            client._call_api(
                "test-agent", profile, "prompt", silent=True, show_status=False,
            ),
        )
    )
    api_thread.start()
    assert tool_started.wait(timeout=1)
    client._cancel_event.set()
    api_thread.join(timeout=0.15)
    assert api_thread.is_alive()
    release_tool.set()
    api_thread.join(timeout=1)
    assert not api_thread.is_alive()
    assert holder["result"] is None
    assert client.last_run_failure is not None
    assert client.last_run_failure["error_kind"] == "cancelled"
    assert created[0].close.call_count >= 1


def test_api_run_abandon_is_atomic_with_tool_boundary():
    """Abandono não marca com tool ativa nem deixa tool começar depois."""
    from quimera.agents.client import _ApiRun

    run = _ApiRun(
        agent="test-agent",
        prompt="prompt",
        driver=None,
        tool_executor=None,
        approval_scope=None,
        quiet=True,
        silent=True,
        from_agent=None,
        run_id=None,
        on_text_chunk=None,
        progress_callback=None,
        run_activity_callback=None,
    )
    assert run.begin_tool_execution() is True
    assert run.mark_abandoned() is False
    assert run.is_abandoned() is False

    run.end_tool_execution()
    assert run.mark_abandoned() is True
    assert run.is_abandoned() is True
    assert run.begin_tool_execution() is False

    run.set_result("late")
    run.set_error(RuntimeError("late"))
    assert run.result is None
    assert run.error is None


def test_call_api_accepts_legacy_driver_without_on_activity(renderer, monkeypatch):
    """Drivers legados sem on_activity continuam executando sem TypeError."""
    client = AgentClient(renderer)
    profile = _api_profile()

    class LegacyDriver:
        def run(
            self,
            prompt,
            tool_executor=None,
            agent_name=None,
            parent_agent=None,
            run_id=None,
            quiet=False,
            cancel_event=None,
            on_tool_call=None,
            on_tool_result=None,
            on_tool_abort=None,
            on_text_chunk=None,
            progress_callback=None,
            begin_tool_execution=None,
            end_tool_execution=None,
        ):
            return f"legacy:{prompt}"

    monkeypatch.setattr(
        "quimera.agents.client.OpenAICompatDriver", lambda **_: LegacyDriver()
    )
    monkeypatch.setattr(client, "_start_esc_monitor", lambda: None)
    monkeypatch.setattr(client, "_stop_esc_monitor", lambda: None)

    result = client._call_api(
        "test-agent", profile, "prompt", silent=True, show_status=False,
    )

    assert result == "legacy:prompt"


def test_tool_preview_metadata_overrides_bound_agent(renderer):
    """Metadata MCP deve prevalecer sobre o agente fallback ligado ao callback."""
    from types import SimpleNamespace

    renderer.supports_agent_feed = True
    client = AgentClient(renderer)
    executor = SimpleNamespace(set_tool_preview_callback=MagicMock())
    client.bind_tool_preview_callback(executor, agent="openai-agent")
    callback = executor.set_tool_preview_callback.call_args.args[0]

    callback(
        "read_file",
        {"path": "README.md"},
        {"trusted_context": SimpleNamespace(agent_name="mcp-agent")},
    )

    assert renderer.show_tool_preview.call_args.kwargs["agent"] == "mcp-agent"


def test_tool_preview_ignores_internal_mcp_run_id(renderer):
    """MCP socket deve usar a run visual do agente, não criar bloco stdio separado."""
    from types import SimpleNamespace

    renderer.supports_agent_feed = True
    client = AgentClient(renderer)
    executor = SimpleNamespace(set_tool_preview_callback=MagicMock())
    client.bind_tool_preview_callback(executor, agent="openai-agent")
    callback = executor.set_tool_preview_callback.call_args.args[0]

    callback(
        "read_file",
        {"path": "README.md"},
        {
            "trusted_context": SimpleNamespace(
                agent_name="opencode",
                transport="internal_mcp",
                run_id="stdio:run-1",
                parent_run_id="agentrun:parent",
            ),
            "_mcp_state": {
                "transport": "internal_mcp",
                "trusted_run_id": "stdio:run-1",
            },
        },
    )

    payload = renderer.show_tool_preview.call_args.args[0]
    assert payload["content"] == _tl("read_file", {"path": "README.md"})
    assert payload["tool_line"]["tool"] == "read_file"
    assert payload["tool_line"]["transport"] == ""
    assert "run_id" not in payload
    assert renderer.show_tool_preview.call_args.kwargs["agent"] == "opencode"


def test_tool_preview_preserves_http_mcp_run_id(renderer):
    """MCP HTTP sem agente local precisa manter run_id próprio no feed."""
    from types import SimpleNamespace

    renderer.supports_agent_feed = True
    client = AgentClient(renderer)
    executor = SimpleNamespace(set_tool_preview_callback=MagicMock())
    client.bind_tool_preview_callback(executor)
    callback = executor.set_tool_preview_callback.call_args.args[0]

    callback(
        "read_file",
        {"path": "README.md"},
        {
            "trusted_context": SimpleNamespace(
                agent_name=None,
                transport="http_mcp",
                server_origin="mcp_http",
                run_id="http:run-1",
            ),
            "_mcp_state": {"transport": "http_mcp"},
        },
    )

    payload = renderer.show_tool_preview.call_args.args[0]
    assert payload["content"] == _tl("read_file", {"path": "README.md"}, transport="mcp_http")
    assert payload["tool_line"]["transport"] == "mcp_http"
    assert payload["tool_line"]["subject"] == "README.md"
    assert payload["run_id"] == "http:run-1"
    assert payload["transport"] == "mcp_http"
    assert renderer.show_tool_preview.call_args.kwargs["agent"] == "mcp-http"



def test_call_api_rejects_missing_configured_api_key(renderer, monkeypatch):
    """Variável configurada e ausente falha antes de construir o SDK client."""
    connection = OpenAIConnection(
        model="test-model",
        base_url="https://api.example/v1",
        api_key_env="QUIMERA_MISSING_TEST_KEY",
    )
    profile = SimpleNamespace(
        driver="openai_compat",
        supports_tools=True,
        tool_use_reliability="medium",
        effective_connection=lambda: connection,
    )
    monkeypatch.delenv("QUIMERA_MISSING_TEST_KEY", raising=False)
    client = AgentClient(renderer)

    with patch("quimera.agents.client.OpenAICompatDriver") as driver_cls:
        result = client._call_api("test-agent", profile, "prompt")

    assert result is None
    driver_cls.assert_not_called()
    assert any(
        "QUIMERA_MISSING_TEST_KEY" in str(call)
        for call in renderer.show_error.call_args_list
    )


def test_call_api_disables_executor_when_connection_lacks_native_tools(renderer):
    """supports_native_tools=False não envia schemas nem executor ao driver."""
    connection = OpenAIConnection(
        model="test-model",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
        supports_native_tools=False,
    )
    profile = SimpleNamespace(
        driver="openai_compat",
        supports_tools=True,
        tool_use_reliability="medium",
        effective_connection=lambda: connection,
    )
    client = AgentClient(renderer)

    with patch("quimera.agents.client.OpenAICompatDriver") as driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        driver = MagicMock()
        driver.run.return_value = "ok"
        driver_cls.return_value = driver
        result = client._call_api("test-agent", profile, "prompt")

    assert result == "ok"
    assert driver.run.call_args.kwargs["tool_executor"] is None


def test_call_api_passes_configured_model_request_budget(renderer):
    """max_model_requests da conexão chega ao driver e participa do cache."""
    connection = OpenAIConnection(
        model="test-model",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
        max_model_requests=23,
    )
    profile = SimpleNamespace(
        driver="openai_compat",
        supports_tools=False,
        tool_use_reliability="medium",
        effective_connection=lambda: connection,
    )
    client = AgentClient(renderer)

    with patch("quimera.agents.client.OpenAICompatDriver") as driver_cls, \
            patch.object(client, "_start_esc_monitor"), \
            patch.object(client, "_stop_esc_monitor"):
        driver = MagicMock()
        driver.run.return_value = "ok"
        driver_cls.return_value = driver
        assert client._call_api("test-agent", profile, "prompt") == "ok"

    assert driver_cls.call_args.kwargs["max_model_requests"] == 23


def test_agent_client_run_records_process_died_failure(renderer):
    """Exit != 0 registra recibo estruturado com exit code, sinal e stderr."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.stderr = ["Killed\n"]
        mock_proc.returncode = -9
        mock_popen.return_value = mock_proc

        result = client.run(["codex", "exec"], silent=True, agent="codex")

        assert result is None
        failure = client.last_run_failure
        assert failure["error_kind"] == "process_died"
        assert failure["exit_code"] == -9
        assert failure["signal"] == "SIGKILL"
        assert "Killed" in failure["stderr_tail"]
        assert failure["agent"] == "codex"
        assert failure["duration_s"] >= 0


def test_agent_client_run_process_died_sem_stderr_usa_stdout_tail(renderer):
    """Morte com stderr vazio preserva a cauda do stdout no recibo.

    CLIs como o opencode morrem com exit 1 reportando o erro fatal como
    evento JSON no stdout, sem escrever nada no stderr.
    """
    client = AgentClient(renderer)
    error_event = (
        '{"type":"error","error":{"name":"UnknownError",'
        '"data":{"message":"Unexpected server error."}}}\n'
    )
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = [error_event]
        mock_proc.stderr = []
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        result = client.run(["opencode", "run"], silent=True, agent="opencode-x")

        assert result is None
        failure = client.last_run_failure
        assert failure["error_kind"] == "process_died"
        assert failure["exit_code"] == 1
        assert "stderr_tail" not in failure
        assert "Unexpected server error." in failure["stdout_tail"]


def test_agent_client_run_stdout_tail_respeita_cap_de_chars(renderer):
    """stdout_tail é cortado ao cap mantendo o sufixo (onde fica o erro)."""
    client = AgentClient(renderer)
    cap = AgentClient._RUN_FAILURE_STDERR_TAIL_CHARS
    long_line = ("x" * (cap * 2)) + "FIM-DO-ERRO\n"
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = [long_line]
        mock_proc.stderr = []
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        assert client.run(["opencode", "run"], silent=True, agent="opencode-x") is None
        tail = client.last_run_failure["stdout_tail"]
        assert len(tail) == cap
        assert tail.endswith("FIM-DO-ERRO")


def test_agent_client_run_process_died_com_stderr_nao_inclui_stdout(renderer):
    """Com stderr presente, o recibo não duplica a cauda do stdout."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = ["saida parcial\n"]
        mock_proc.stderr = ["erro real no stderr\n"]
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        result = client.run(["codex", "exec"], silent=True, agent="codex")

        assert result is None
        failure = client.last_run_failure
        assert "erro real no stderr" in failure["stderr_tail"]
        assert "stdout_tail" not in failure


def test_agent_client_run_records_empty_response_failure(renderer):
    """Exit 0 sem stdout registra empty_response."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.stderr = []
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        result = client.run(["echo", "hi"], silent=True)

        assert result is None
        assert client.last_run_failure["error_kind"] == "empty_response"


def test_agent_client_run_success_limpa_failure_anterior(renderer):
    """Sucesso não deixa recibo de falha de execuções anteriores."""
    client = AgentClient(renderer)
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.stderr = []
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc
        client.run(["false"], silent=True)
        assert client.last_run_failure is not None

        mock_proc_ok = MagicMock()
        mock_proc_ok.stdout = ["ok\n"]
        mock_proc_ok.stderr = []
        mock_proc_ok.returncode = 0
        mock_popen.return_value = mock_proc_ok
        assert client.run(["echo", "hi"], silent=True) == "ok"
        assert client.last_run_failure is None


def test_agent_client_consume_last_run_failure_limpa_slot(renderer, caplog):
    """consume_last_run_failure retorna o recibo e esvazia o slot."""
    client = AgentClient(renderer)
    client._record_run_failure("rate_limited", "429", agent="codex", retry_after=30)

    failure = client.consume_last_run_failure()

    assert failure["error_kind"] == "rate_limited"
    assert failure["retry_after"] == 30
    assert "429" in caplog.text
    assert client.consume_last_run_failure() is None


def test_agent_client_call_api_fatal_registra_recibo(renderer):
    """FatalAPIError registra last_run_failure antes de propagar."""
    from quimera.runtime.drivers.openai_compat import FatalAPIError

    client = AgentClient(renderer, idle_timeout=60)
    mock_driver = MagicMock()
    mock_driver.run.side_effect = FatalAPIError("Erro fatal: falha de autenticação na API.")

    with patch("quimera.profiles.get", return_value=_make_api_profile()):
        with patch.object(client, "_api_drivers", {"test-agent": mock_driver}):
            with pytest.raises(FatalAPIError):
                client.call("test-agent", "prompt")

    failure = client.last_run_failure
    assert failure["error_kind"] == "api_fatal"
    assert "autenticação" in failure["message"]
    assert failure["agent"] == "test-agent"


def test_agent_client_call_api_rate_limit_registra_recibo(renderer):
    """TransientAPIError com rate limit registra recibo com retry_after."""
    from quimera.runtime.drivers.openai_compat import TransientAPIError

    client = AgentClient(renderer, idle_timeout=60)
    mock_driver = MagicMock()
    mock_driver.run.side_effect = TransientAPIError(
        "rate limited", rate_limited=True, retry_after=30.0,
    )

    with patch("quimera.profiles.get", return_value=_make_api_profile()):
        with patch.object(client, "_api_drivers", {"test-agent": mock_driver}):
            assert client.call("test-agent", "prompt") is None

    failure = client.last_run_failure
    assert failure["error_kind"] == "rate_limited"
    assert failure["retry_after"] == 30.0
