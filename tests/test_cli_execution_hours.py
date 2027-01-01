"""Testes da fatia de --max-execution-hours/--idle-timeout na CLI."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import quimera.cli as cli
from quimera.config import DEFAULT_IDLE_TIMEOUT_SECONDS


class _Workspace:
    last = None

    def __init__(self, cwd):
        self.cwd = cwd
        root = Path(cwd)
        self.config_file = root / "config.json"
        self.mcp_connections_file = root / "mcp-connections.json"
        self.global_mcp_connections_file = root / "global-mcp.json"
        self.mcp_server_settings_file = root / "mcp-server.json"
        self.global_mcp_server_settings_file = root / "global-mcp-server.json"
        self.runtime_secret_files = ()
        _Workspace.last = self


class _Config:
    last = None

    def __init__(self, path):
        from quimera.config import ConfigManager

        self._cm = ConfigManager(path)
        _Config.last = self

    def __getattr__(self, name):
        return getattr(self._cm, name)


class _App:
    last = None

    def __init__(self, cwd, **kwargs):
        self.cwd = cwd
        self.kwargs = kwargs
        self.ran = False
        self.tool_executor = object()
        self.workspace = kwargs.get("workspace")
        self.session_paths = type("P", (), {"mcp_socket_path": lambda self, s: Path(f"/tmp/mcp-{s}.sock")})()
        _App.last = self

    def run(self):
        self.ran = True

    def configure_mcp_socket(self, *a, **k):
        pass

    def configure_mcp_http(self, *a, **k):
        pass


def _patch_basics(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "Workspace", _Workspace)
    monkeypatch.setattr(cli, "ConfigManager", _Config)
    monkeypatch.setattr(cli, "QuimeraApp", _App)
    monkeypatch.setattr(cli._profiles, "all_names", lambda: ["fake-openai"])
    monkeypatch.setattr(cli._profiles, "TEST_PROFILE_NAMES", ())
    monkeypatch.setattr(cli, "load_connections", lambda: {"fake-openai": {"type": "cli", "cmd": ["fake-openai"]}})
    monkeypatch.setattr(cli, "_ensure_required_runtime_dependencies", lambda: None)
    monkeypatch.setattr(cli._themes, "names", lambda: ["default"])
    monkeypatch.setattr(cli, "start_mcp_clients", lambda **kwargs: None)
    monkeypatch.setattr(cli, "connect_mcp_clients_in_background", lambda *a, **k: [])
    monkeypatch.setattr(cli, "start_embedded_mcp", lambda *a, **k: None)


def test_help_shows_real_defaults_and_no_none(monkeypatch, capsys):
    parser = cli._build_parser()
    help_text = parser.format_help()
    normalized = " ".join(help_text.split())
    # idle mostra 360 (não 180) e nenhuma flag nova mostra "None"
    assert str(DEFAULT_IDLE_TIMEOUT_SECONDS) in help_text
    assert "360" in help_text
    # as linhas das flags novas não devem conter 'None'
    for line in help_text.splitlines():
        if "--max-execution-hours" in line or "--set-max-execution-hours" in line or "--idle-timeout" in line:
            assert "None" not in line, line
    # valor default real do max execution hours aparece no help do override
    assert "--max-execution-hours" in help_text
    assert "--set-max-execution-hours" in help_text
    assert "valor salvo via --set-max-execution-hours" in normalized
    # set é comando simples de persistência (sem semântica de "combinar com --max-execution-hours")
    assert "Se usado junto com --set-max-execution-hours" not in help_text
    assert "Persiste o tempo máximo de execução do agente em horas" in normalized
    assert "na config e encerra." in normalized


def test_set_max_execution_hours_persists(monkeypatch, tmp_path, capsys):
    _patch_basics(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys, "argv", ["quimera", "--set-max-execution-hours", "2"])

    cli.main()

    data = json.loads((tmp_path / "config.json").read_text())
    assert data["max_agent_execution_hours"] == 2
    out = capsys.readouterr().out
    assert "2" in out


@pytest.mark.parametrize("raw", ["0", "-1", "169", "999", "nan", "inf", "-inf", "1e305", "abc", "", "0.0001"])
def test_set_max_execution_hours_rejects_invalid(monkeypatch, tmp_path, raw):
    _patch_basics(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys, "argv", ["quimera", "--set-max-execution-hours", raw])

    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2


def test_set_max_execution_hours_accepts_comma_decimal(monkeypatch, tmp_path, capsys):
    _patch_basics(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys, "argv", ["quimera", "--set-max-execution-hours", "1,5"])

    cli.main()

    data = json.loads((tmp_path / "config.json").read_text())
    assert data["max_agent_execution_hours"] == 1.5
    assert "1.5" in capsys.readouterr().out


@pytest.mark.parametrize("raw", ["0", "-1", "169", "nan", "inf", "1e305", "abc", "0.0001"])
def test_max_execution_hours_override_rejects_invalid(monkeypatch, tmp_path, raw):
    _patch_basics(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys, "argv", ["quimera", "--max-execution-hours", raw, "--agents", "fake-openai"])

    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2


def test_max_execution_hours_override_propagates_to_app(monkeypatch, tmp_path):
    _patch_basics(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli.sys,
        "argv",
        ["quimera", "--agents", "fake-openai", "--max-execution-hours", "1,5", "--no-mcp"],
    )

    cli.main()

    app = _App.last
    assert app is not None
    assert app.kwargs["max_execution_hours"] == 1.5
    assert app.ran is True


def test_max_execution_hours_override_propagates_headless(monkeypatch, tmp_path):
    """Caminho headless (--prompt) também recebe o override."""
    _patch_basics(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli.sys,
        "argv",
        [
            "quimera",
            "--prompt",
            "ola",
            "--agents",
            "fake-openai",
            "--max-execution-hours",
            "2",
            "--no-mcp",
        ],
    )

    # run_headless_prompt retorna objeto com exit_code; evitar execução real
    result = type("R", (), {"exit_code": 0, "ok": True, "response": "ok", "to_dict": lambda self: {}, "error": None, "attempts": []})()
    with patch.object(cli, "run_headless_prompt", return_value=result) as run_headless:
        with pytest.raises(SystemExit) as exc:
            cli.main()
    assert exc.value.code == 0
    app = _App.last
    assert app is not None
    assert app.kwargs["max_execution_hours"] == 2.0
    run_headless.assert_called_once()


def test_set_max_execution_hours_with_session_override_persists_and_exits(
    monkeypatch, tmp_path, capsys
):
    """Com --max-execution-hours junto, --set-* persiste, imprime e encerra (paridade)."""
    _patch_basics(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_App, "last", None)
    monkeypatch.setattr(
        cli.sys,
        "argv",
        ["quimera", "--set-max-execution-hours", "2", "--max-execution-hours", "3"],
    )

    with patch.object(cli, "_run_session") as run_session, patch.object(
        cli, "run_headless_prompt"
    ) as run_headless:
        cli.main()

    data = json.loads((tmp_path / "config.json").read_text())
    assert data["max_agent_execution_hours"] == 2
    assert "Tempo máximo de execução definido: 2h" in capsys.readouterr().out
    assert _App.last is None
    run_session.assert_not_called()
    run_headless.assert_not_called()


def test_set_max_execution_hours_rejects_with_prompt(monkeypatch, tmp_path):
    """--set-max-execution-hours é comando de persistência e não combina com --prompt."""
    _patch_basics(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli.sys,
        "argv",
        [
            "quimera",
            "--prompt",
            "ola",
            "--agents",
            "fake-openai",
            "--set-max-execution-hours",
            "2",
            "--no-mcp",
        ],
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
