"""Tests for the Textual UI bridge/feed model."""

import asyncio
import json
import threading
from unittest.mock import Mock, patch
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from rich.console import Console, Group
from rich.padding import Padding

from quimera.ui.messages import AGENT_EXECUTION_STARTED_MESSAGE
from tests.textual_tool_helpers import tool_msg, tool_texts
from quimera.ui.textual.app import run_textual_quimera_app
from quimera.ui.textual.bridge import TextualUiBridge
from quimera.ui.textual.events import TextualUiEvent
from quimera.ui.textual.feed_model import (
    AgentLifecycleStatus,
    TextualFeedModel,
    _agent_lifecycle_payload,
)
from quimera.ui.textual.input_gate import TextualInputGate
from quimera.ui.textual.prompt_preview_screen import (
    PromptPreviewLog,
    PromptPreviewScreen,
)
from quimera.ui.textual.connection_screen import ConnectionScreen
from quimera.ui.textual.config_screen import ConfigScreen
from quimera.ui.textual.chat_runs_screen import ChatRunsScreen
from quimera.ui.textual.mcp_screen import MCPConnectionsScreen
from quimera.ui.textual.renderer import TextualRenderer, _TextualStatus
from quimera.ui.textual.theme_store import TuiThemeStore
import quimera.ui.textual.renderables as renderables
from quimera.ui.textual.renderables import (
    _build_question_overlay,
    _build_window_overlay_payload,
    _clear_question_overlay_widget,
    _render_event,
)
from quimera.ui.textual.terminal_modes import _external_textual_window
from quimera.ui.textual.widgets import _FeedEntry, _UnifiedFeed


def test_mcp_connections_screen_mounts_and_shows_three_roles(tmp_path):
    import asyncio

    from textual.app import App
    from textual.widgets import Button, DataTable, Label

    from quimera.runtime.mcp.client import MCPClientBridge
    from quimera.runtime.mcp.http_server import ConnectedMCPClient
    from quimera.runtime.tools.mcp_clients import set_bridge

    set_bridge(MCPClientBridge())
    config_file = tmp_path / "mcp-config.json"
    config_file.write_text(
        '{"mcp_clients":["wiki=http://localhost:3100/mcp"]}',
        encoding="utf-8",
    )
    quimera_app = SimpleNamespace(
        workspace=SimpleNamespace(mcp_connections_file=config_file),
        tool_executor=Mock(),
        mcp_socket_path="/tmp/quimera.sock",
        mcp_http_url="http://127.0.0.1:9090/mcp",
        external_mcp_http_server=SimpleNamespace(
            connected_clients=lambda: [
                ConnectedMCPClient(
                    session_id="session-chatgpt",
                    client_id="quimera-client-id",
                    client_name="ChatGPT",
                    scope="mcp:agent",
                    profile="agent",
                    initialized=True,
                )
            ]
        ),
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(120, 34)) as pilot:
            app.push_screen(MCPConnectionsScreen(quimera_app, app))
            await pilot.pause()

            screen = app.screen
            assert isinstance(screen, MCPConnectionsScreen)
            assert "ativo" in str(screen.query_one("#mcp_socket_state", Label).render())
            http_state = screen.query_one("#mcp_http_state", Label).render()
            assert "MCP HTTP OAuth" in str(http_state)
            assert "OAuth obrigatório" not in str(http_state)
            incoming_table = screen.query_one("#mcp_incoming_table", DataTable)
            assert incoming_table.row_count == 1
            # Autorizado no cadastro global, mas ainda não liberado neste workspace.
            assert str(incoming_table.get_row_at(0)[3]) == "inativo"
            assert "1 autorizados · 0 ativos aqui" in str(
                screen.query_one("#mcp_incoming_summary", Label).render()
            )
            assert str(screen.query_one("#mcp_client_toggle", Button).label) == "Ativar"
            table = screen.query_one("#mcp_table", DataTable)
            assert table.row_count == 1
            close_button = screen.query_one("#mcp_close_top", Button)
            assert str(close_button.label) == "×"
            assert screen.query_one("#mcp_clients_panel").display is True
            assert screen.query_one("#mcp_servers_panel").display is False
            assert screen.query_one("#mcp_revoke_client", Button).region.bottom <= app.size.height
            assert screen.query_one("#mcp_revoke_client", Button).disabled is False

            await pilot.resize_terminal(96, 18)
            await pilot.pause()
            assert screen.query_one("#mcp_close_top", Button).region.bottom <= app.size.height
            assert incoming_table.region.height >= 1
            assert screen.query_one("#mcp_revoke_client", Button).region.bottom <= app.size.height

            await pilot.click("#mcp_tab_servers")
            await pilot.pause()
            assert screen.query_one("#mcp_clients_panel").display is False
            assert screen.query_one("#mcp_servers_panel").display is True
            assert screen.query_one("#mcp_new", Button).region.bottom <= app.size.height
            assert table.region.height >= 1
            assert screen.query_one("#mcp_edit", Button).disabled is False
            assert screen.query_one("#mcp_reconnect", Button).disabled is False
            assert screen.query_one("#mcp_disconnect", Button).disabled is False
            assert screen.query_one("#mcp_remove", Button).disabled is False

            await pilot.click("#mcp_close_top")
            await pilot.pause()
            assert not isinstance(app.screen, MCPConnectionsScreen)

    asyncio.run(run_test())


def test_mcp_incoming_summary_counts_authorized_not_connected(tmp_path):
    """O resumo da aba Clientes conta apenas authorized, não connected/initialized."""
    import asyncio

    from textual.app import App
    from textual.widgets import DataTable, Label

    from quimera.runtime.mcp.client import MCPClientBridge
    from quimera.runtime.mcp.http_server import ConnectedMCPClient
    from quimera.runtime.tools.mcp_clients import set_bridge

    set_bridge(MCPClientBridge())
    config_file = tmp_path / "mcp-config.json"
    config_file.write_text('{"mcp_clients":[]}', encoding="utf-8")
    clients = [
        ConnectedMCPClient(
            session_id="",
            client_id="chatgpt",
            client_name="ChatGPT",
            scope="mcp",
            profile="",
            initialized=False,
            connected=False,
            authorized=True,
        ),
        ConnectedMCPClient(
            session_id="",
            client_id="grok",
            client_name="Grok",
            scope="mcp",
            profile="",
            initialized=False,
            connected=False,
            authorized=True,
        ),
        ConnectedMCPClient(
            session_id="sess-pending",
            client_id="pending",
            client_name="Pending",
            scope="mcp",
            profile="",
            initialized=False,
            connected=True,
            authorized=False,
        ),
    ]
    quimera_app = SimpleNamespace(
        workspace=SimpleNamespace(mcp_connections_file=config_file),
        tool_executor=Mock(),
        mcp_socket_path="",
        mcp_http_url="http://127.0.0.1:9090/mcp",
        external_mcp_http_server=SimpleNamespace(
            known_clients=lambda: clients,
            connected_clients=lambda: [c for c in clients if c.connected],
        ),
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(120, 34)) as pilot:
            app.push_screen(MCPConnectionsScreen(quimera_app, app))
            await pilot.pause()

            screen = app.screen
            assert isinstance(screen, MCPConnectionsScreen)
            assert "Clientes autorizados" in str(
                screen.query_one("#mcp_incoming_title", Label).render()
            )
            summary = str(screen.query_one("#mcp_incoming_summary", Label).render())
            assert summary == "2 autorizados · 0 ativos aqui"
            assert "conectado" not in summary

            incoming_table = screen.query_one("#mcp_incoming_table", DataTable)
            assert incoming_table.row_count == 3
            states = {str(incoming_table.get_row_at(i)[3]) for i in range(3)}
            assert states == {"inativo", "não autorizado"}

            await pilot.resize_terminal(96, 18)
            await pilot.pause()
            assert screen.query_one("#mcp_incoming_summary", Label).region.bottom <= app.size.height

    asyncio.run(run_test())


def test_mcp_clients_load_persisted_authorizations_when_http_is_inactive(
    tmp_path, monkeypatch
):
    """Servidor parado não faz as autorizações persistidas sumirem do Hub."""
    import asyncio

    from textual.app import App
    from textual.widgets import Button, DataTable, Label

    from quimera.runtime.mcp.client import MCPClientBridge
    from quimera.runtime.mcp.http_server import ConnectedMCPClient
    from quimera.runtime.tools.mcp_clients import set_bridge
    from quimera.ui.textual import mcp_screen as mcp_screen_module

    set_bridge(MCPClientBridge())
    config_file = tmp_path / "mcp-connections.json"
    config_file.write_text('{"mcp_clients":[]}', encoding="utf-8")
    workspace = SimpleNamespace(mcp_connections_file=config_file)
    quimera_app = SimpleNamespace(
        workspace=workspace,
        tool_executor=Mock(),
        mcp_socket_path="/tmp/quimera.sock",
        mcp_http_url="",
        external_mcp_http_server=None,
    )
    monkeypatch.setattr(
        mcp_screen_module,
        "load_persisted_authorized_clients",
        lambda candidate: [
            ConnectedMCPClient(
                session_id="",
                client_id="chatgpt-id",
                client_name="ChatGPT",
                scope="mcp:agent",
                profile="",
                initialized=False,
                connected=False,
                authorized=True,
            )
        ]
        if candidate is workspace
        else [],
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(120, 34)) as pilot:
            app.push_screen(MCPConnectionsScreen(quimera_app, app))
            await pilot.pause()

            screen = app.screen
            table = screen.query_one("#mcp_incoming_table", DataTable)
            assert table.row_count == 1
            assert str(table.get_row_at(0)[0]) == "ChatGPT"
            assert str(table.get_row_at(0)[3]) == "inativo"
            assert "1 autorizados · 0 ativos aqui" in str(
                screen.query_one("#mcp_incoming_summary", Label).render()
            )
            assert screen.query_one("#mcp_revoke_client", Button).disabled is True
            # Liberar o client é configuração do workspace: funciona sem o HTTP de pé.
            assert screen.query_one("#mcp_client_toggle", Button).disabled is False

    try:
        asyncio.run(run_test())
    finally:
        set_bridge(None)


def test_mcp_server_editor_is_separate_modal(tmp_path):
    import asyncio

    from textual.app import App
    from textual.widgets import Input, Label, Select

    from quimera.config import ConfigManager
    from quimera.ui.textual.mcp_screen import MCPServerEditorScreen

    manager = Mock()
    manager.config = ConfigManager(tmp_path / "mcp-config.json")
    manager.env_text_for.return_value = ""
    info = SimpleNamespace(
        name="github",
        transport="remote",
        endpoint="https://example.test/mcp",
        connected=True,
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(100, 28)) as pilot:
            app.push_screen(MCPServerEditorScreen(manager, app, info))
            await pilot.pause()

            screen = app.screen
            assert isinstance(screen, MCPServerEditorScreen)
            assert "Editar servidor MCP" in str(
                screen.query_one("#mcp_editor_title", Label).render()
            )
            assert screen.query_one("#mcp_editor_name", Input).value == "github"
            name_input = screen.query_one("#mcp_editor_name", Input)
            transport_select = screen.query_one("#mcp_editor_transport", Select)
            endpoint_input = screen.query_one("#mcp_editor_endpoint", Input)
            assert transport_select.value == "remote"
            assert (
                endpoint_input.value
                == "https://example.test/mcp"
            )
            assert name_input.region.bottom <= transport_select.region.y
            assert transport_select.region.bottom <= endpoint_input.region.y

            await pilot.click("#mcp_editor_close")
            await pilot.pause()
            assert not isinstance(app.screen, MCPServerEditorScreen)

    asyncio.run(run_test())


def test_mcp_server_editor_small_terminal_keeps_buttons_and_scrolls(tmp_path):
    """Em terminais baixos os botões ficam visíveis e os campos rolam."""
    import asyncio

    from textual.app import App
    from textual.widgets import Button, Input, Label

    from quimera.config import ConfigManager
    from quimera.ui.textual.mcp_screen import MCPServerEditorScreen

    manager = Mock()
    manager.config = ConfigManager(tmp_path / "mcp-config.json")

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(100, 28)) as pilot:
            app.push_screen(MCPServerEditorScreen(manager, app))
            await pilot.pause()

            screen = app.screen
            assert isinstance(screen, MCPServerEditorScreen)

            save = screen.query_one("#mcp_editor_save", Button)
            cancel = screen.query_one("#mcp_editor_cancel", Button)
            for button in (save, cancel):
                assert button.region.height > 0
                assert button.region.bottom <= app.size.height

            fields = screen.query_one("#mcp_editor_fields")
            assert fields.max_scroll_y > 0
            # O editor abre mostrando o início do formulário: o foco inicial
            # no campo Nome não pode rolar o rótulo para fora da área visível.
            assert fields.scroll_y == 0
            first_label = fields.query(Label).first()
            assert fields.region.contains_region(first_label.region)

            env_input = screen.query_one("#mcp_editor_env", Input)
            # O campo contém pares KEY=valor editáveis: mascarar como senha
            # esconderia as chaves e impediria conferir o que foi colado.
            assert env_input.password is False
            fields.scroll_to_widget(env_input, animate=False)
            await pilot.pause()
            assert env_input.region.height > 0
            assert env_input.region.bottom <= app.size.height

            await pilot.click("#mcp_editor_cancel")
            await pilot.pause()
            assert not isinstance(app.screen, MCPServerEditorScreen)

    asyncio.run(run_test())


def test_mcp_server_editor_uses_available_vertical_space(tmp_path):
    """Em terminais altos o formulário aparece inteiro, sem scroll interno."""
    import asyncio

    from textual.app import App
    from textual.widgets import Button, Input

    from quimera.config import ConfigManager
    from quimera.ui.textual.mcp_screen import MCPServerEditorScreen

    manager = Mock()
    manager.config = ConfigManager(tmp_path / "mcp-config.json")

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(100, 50)) as pilot:
            app.push_screen(MCPServerEditorScreen(manager, app))
            await pilot.pause()

            screen = app.screen
            assert isinstance(screen, MCPServerEditorScreen)

            # Com espaço de sobra, nada rola: o diálogo para na altura natural
            # do formulário em vez de ocupar 90% da tela com área vazia.
            fields = screen.query_one("#mcp_editor_fields")
            assert fields.max_scroll_y == 0
            dialog = screen.query_one("#mcp_editor_dialog")
            assert dialog.region.height < int(app.size.height * 0.9)
            env_input = screen.query_one("#mcp_editor_env", Input)
            assert env_input.region.height > 0
            assert env_input.region.bottom <= app.size.height
            save = screen.query_one("#mcp_editor_save", Button)
            assert save.region.bottom <= app.size.height

            # Ao encolher o terminal, o diálogo acompanha os 90% da tela: os
            # campos voltam a rolar e os botões continuam visíveis.
            await pilot.resize_terminal(100, 24)
            await pilot.pause()
            assert fields.max_scroll_y > 0
            assert save.region.height > 0
            assert save.region.bottom <= app.size.height

            await pilot.click("#mcp_editor_cancel")
            await pilot.pause()
            assert not isinstance(app.screen, MCPServerEditorScreen)

    asyncio.run(run_test())


def _events(model: TextualFeedModel):
    return [item.event for item in model.items]


def test_textual_renderer_routes_prompt_preview_to_modal_event():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_prompt_preview("codex", "PROMPT FINAL:\nTeste")

    assert len(emitted) == 1
    assert emitted[0].kind == "prompt_preview"
    assert emitted[0].agent == "codex"
    assert emitted[0].payload == {
        "agent": "codex",
        "preview": "PROMPT FINAL:\nTeste",
    }


def test_textual_renderer_routes_text_window_to_modal_event():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_text_window("Contexto", "linha 1\nlinha 2")

    assert len(emitted) == 1
    assert emitted[0].kind == "text_window"
    assert emitted[0].payload == {
        "title": "Contexto",
        "content": "linha 1\nlinha 2",
    }


def test_textual_renderer_adds_run_metadata_to_agent_events():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    bridge.clear_agent_active = lambda _agent: None
    renderer = TextualRenderer(bridge)

    renderer.begin_agent_run(
        "codex",
        run_id="agentrun:test",
        parent_run_id="agentrun:parent",
        delegation_id="dlg-1",
        transport="delegate",
    )
    renderer.update_agent_transient("codex", "executando")
    renderer.show_message("codex", "final")
    renderer.update_agent_transient("codex", "fora da run")

    assert emitted[0].kind == "agent_update"
    assert emitted[0].payload["run_id"] == "agentrun:test"
    assert emitted[0].payload["parent_run_id"] == "agentrun:parent"
    assert emitted[0].payload["delegation_id"] == "dlg-1"
    assert emitted[0].payload["transport"] == "delegate"
    assert emitted[1].kind == "agent_message"
    assert emitted[1].payload["run_id"] == "agentrun:test"
    assert "run_id" not in emitted[2].payload


def test_textual_renderer_visual_reset_preserves_run_id():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.begin_agent_run("codex", run_id="agentrun:test", transport="chat")
    renderer.clear_agent_transient("codex")

    assert emitted[-1].kind == "visual_reset"
    assert emitted[-1].payload["run_id"] == "agentrun:test"
    assert emitted[-1].payload["transport"] == "chat"


def test_textual_renderer_muted_agent_plain_preserves_run_context():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.begin_agent_run("opencode", run_id="agentrun:opencode", transport="chat")
    renderer.show_plain("⚒ read_file README.md", agent="opencode", muted=True)

    assert emitted[-1].kind == "tool_preview"
    assert emitted[-1].agent == "opencode"
    assert emitted[-1].payload["content"] == "⚒ read_file README.md"
    assert emitted[-1].payload["run_id"] == "agentrun:opencode"
    assert emitted[-1].payload["label"]
    assert emitted[-1].payload["theme"]


def test_prompt_preview_screen_shows_content_and_closes_with_button():
    import asyncio

    from textual.app import App
    async def run_test() -> None:
        app = App()
        async with app.run_test() as pilot:
            app.push_screen(PromptPreviewScreen("codex", "PROMPT FINAL:\nTeste"))
            await pilot.pause()

            screen = app.screen
            assert isinstance(screen, PromptPreviewScreen)
            assert screen.ALLOW_SELECT is False
            assert app.ALLOW_SELECT is False
            content = screen.query_one("#prompt_preview_content", PromptPreviewLog)
            assert content.ALLOW_SELECT is False
            assert content.styles.pointer == "default"
            assert "PROMPT FINAL:" in str(content.lines[0])
            assert "Teste" in str(content.lines[1])

            await pilot.click("#prompt_preview_close")
            await pilot.pause()
            assert not isinstance(app.screen, PromptPreviewScreen)
            assert app.ALLOW_SELECT is True

    asyncio.run(run_test())


def test_prompt_preview_screen_accepts_custom_title():
    import asyncio

    from textual.app import App
    from textual.widgets import Label

    async def run_test() -> None:
        app = App()
        async with app.run_test() as pilot:
            app.push_screen(
                PromptPreviewScreen("", "conteúdo do contexto", title="Contexto")
            )
            await pilot.pause()

            screen = app.screen
            assert isinstance(screen, PromptPreviewScreen)
            assert screen.window_title == "Contexto"
            title = screen.query_one("#prompt_preview_title", Label)
            assert "Contexto" in str(title.render())
            content = screen.query_one("#prompt_preview_content", PromptPreviewLog)
            assert "conteúdo do contexto" in str(content.lines[0])

            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, PromptPreviewScreen)

    asyncio.run(run_test())


def test_prompt_preview_screen_closes_with_escape():
    import asyncio

    from textual.app import App

    async def run_test() -> None:
        app = App()
        async with app.run_test() as pilot:
            app.push_screen(PromptPreviewScreen("claude", "preview"))
            await pilot.pause()
            assert isinstance(app.screen, PromptPreviewScreen)

            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, PromptPreviewScreen)

    asyncio.run(run_test())


def test_textual_feed_replaces_agent_lifecycle_with_final_message():
    model = TextualFeedModel()

    assert model.apply(TextualUiEvent("agent_lifecycle", {"status": "completed", "message": "execução concluída"}, agent="claude")) is False
    assert model.items == []

    final = TextualUiEvent("agent_message", {"content": "Oi, Alex!", "label": "Claude"}, agent="claude")
    assert model.apply(final)
    assert len(model.items) == 1
    assert model.items[0].transient is False
    assert model.items[0].event is final


def test_textual_feed_merges_turn_summary_into_agent_message_block():
    model = TextualFeedModel()
    summary = TextualUiEvent(
        "turn_summary",
        {
            "label": "Claude Sonnet",
            "total": 5,
            "ok_count": 5,
            "duration": "157.9s",
        },
        agent="claude-sonnet",
    )

    assert model.apply(summary) is False
    assert model.items == []
    assert model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {"status": "completed", "message": "execução concluída"},
            agent="claude-sonnet",
        )
    ) is False

    final = TextualUiEvent(
        "agent_message",
        {"content": "Resposta concluída.", "label": "Claude Sonnet"},
        agent="claude-sonnet",
    )
    assert model.apply(final)

    # Stats do turno viram rodapé do próprio bloco da resposta — nunca um
    # item separado que possa aparecer fora de ordem no feed.
    assert [event.kind for event in _events(model)] == ["agent_message"]
    footer = model.items[-1].event.payload.get("turn_summary")
    assert footer["total"] == 5
    assert footer["ok_count"] == 5
    assert footer["duration"] == "157.9s"
    assert model.items[-1].event.payload["content"] == "Resposta concluída."


def test_textual_feed_agent_message_absorbs_mcp_tool_burst():
    """O burst MCP HTTP (chave #mcp-client:) não pode sobrar acima da resposta."""
    model = TextualFeedModel()
    common = {
        "session_id": "session-1",
        "client_name": "claude-code",
        "transport": "mcp_http",
    }

    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, "content": "⚒ grep_search", "mcp_msg_id": "1"},
        agent="claude-fable",
    ))
    model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "msg_id": "1",
            "tool_name": "grep_search",
            "status": "finished",
            "duration_ms": 1500,
        },
        agent="claude-fable",
    ))
    assert len(model.items) == 1

    final = TextualUiEvent(
        "agent_message",
        {"content": "Resposta final.", "run_id": "agentrun:1"},
        agent="claude-fable",
    )
    assert model.apply(final)

    assert [event.kind for event in _events(model)] == ["agent_message"]
    payload = model.items[0].event.payload
    assert payload["content"] == "Resposta final."
    footer = payload["turn_summary"]
    assert footer == {
        "total": 1,
        "ok_count": 1,
        "err_count": 0,
        "duration": "1.5s",
    }
    assert not model._mcp_http_tool_stats_by_agent


def test_textual_feed_agent_message_absorbs_stats_after_mcp_preview_expires():
    """O dwell encerra só a preview; os stats aguardam a resposta final."""
    now = [10.0]
    model = TextualFeedModel(
        clock=lambda: now[0],
        tool_preview_dwell_seconds=0.5,
    )
    common = {
        "session_id": "session-1",
        "client_name": "codexcloud",
        "transport": "mcp_http",
    }
    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, "content": "⚒ grep_search", "mcp_msg_id": "1"},
        agent="codexcloud-gpt-5-6",
    ))
    model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "msg_id": "1",
            "tool_name": "grep_search",
            "status": "finished",
            "duration_ms": 750,
        },
        agent="codexcloud-gpt-5-6",
    ))

    now[0] = 10.5
    assert model.expire_tool_previews()
    assert model.items == []
    assert model._mcp_http_tool_stats_by_agent

    assert model.apply(TextualUiEvent(
        "agent_message",
        {"content": "Resposta final.", "run_id": "agentrun:codexcloud"},
        agent="codexcloud-gpt-5-6",
    ))
    assert model.items[0].event.payload["turn_summary"] == {
        "total": 1,
        "ok_count": 1,
        "err_count": 0,
        "duration": "750ms",
    }
    assert not model._mcp_http_tool_stats_by_agent


def test_textual_feed_prefers_turn_summary_event_over_burst_stats():
    model = TextualFeedModel()
    common = {
        "session_id": "session-1",
        "client_name": "claude-code",
        "transport": "mcp_http",
    }
    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, "content": "⚒ read_file", "mcp_msg_id": "1"},
        agent="claude-fable",
    ))
    model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "msg_id": "1",
            "tool_name": "read_file",
            "status": "finished",
            "duration_ms": 10,
        },
        agent="claude-fable",
    ))
    model.apply(TextualUiEvent(
        "turn_summary",
        {"total": 7, "ok_count": 6, "err_count": 1, "duration": "42.0s"},
        agent="claude-fable",
    ))

    final = TextualUiEvent(
        "agent_message",
        {"content": "Resposta final."},
        agent="claude-fable",
    )
    assert model.apply(final)

    assert [event.kind for event in _events(model)] == ["agent_message"]
    footer = model.items[0].event.payload["turn_summary"]
    assert footer["total"] == 7
    assert footer["duration"] == "42.0s"


def test_textual_feed_agent_message_without_stats_has_no_footer():
    model = TextualFeedModel()
    final = TextualUiEvent(
        "agent_message",
        {"content": "Resposta simples."},
        agent="claude-fable",
    )
    assert model.apply(final)
    assert "turn_summary" not in model.items[0].event.payload


def test_textual_feed_discards_stale_turn_summary_when_new_run_starts():
    model = TextualFeedModel()
    summary = TextualUiEvent(
        "turn_summary",
        {"total": 1, "ok_count": 1, "duration": "1.0s"},
        agent="claude-sonnet",
    )

    assert model.apply(summary) is False
    assert model.apply(TextualUiEvent("agent_update", {"content": "gerando..."}, agent="claude-sonnet"))
    assert model.apply(
        TextualUiEvent(
            "agent_message",
            {"content": "Nova resposta.", "label": "Claude Sonnet"},
            agent="claude-sonnet",
        )
    )

    assert [event.kind for event in _events(model)] == ["agent_message"]


def test_textual_feed_turn_summary_stays_bound_to_final_message_across_runs():
    """Dois turnos com tools do mesmo agente, na sequência real do renderer.

    Os transitórios saem com ``run_id``; o resumo e a resposta final saem sem
    (o contexto de run já foi limpo antes deles). A chave base fica finalizada
    desde a primeira resposta e, ainda assim, o resumo do segundo turno tem que
    virar rodapé da segunda resposta — nunca um item solto acima dela.
    """
    model = TextualFeedModel()
    for turn in (1, 2):
        scoped = {"label": "Claude Fable", "run_id": f"agentrun:{turn}"}
        model.apply(TextualUiEvent(
            "agent_lifecycle",
            {**scoped, **_agent_lifecycle_payload("conectando...", status=AgentLifecycleStatus.RUNNING)},
            agent="claude-fable",
        ))
        model.apply(TextualUiEvent("agent_update", {**scoped, "content": "gerando..."}, agent="claude-fable"))
        model.apply(TextualUiEvent("agent_update", {**scoped, "content": "pensando"}, agent="claude-fable"))
        model.apply(TextualUiEvent(
            "agent_lifecycle",
            {**scoped, **_agent_lifecycle_payload("concluído", status=AgentLifecycleStatus.COMPLETED)},
            agent="claude-fable",
        ))
        model.apply(TextualUiEvent("visual_reset", scoped, agent="claude-fable"))
        assert model.apply(TextualUiEvent(
            "turn_summary",
            {"label": "Claude Fable", "total": 2, "ok_count": 2, "duration": "72.7s"},
            agent="claude-fable",
        )) is False
        assert model.apply(TextualUiEvent(
            "agent_message",
            {"label": "Claude Fable", "content": f"Resposta {turn}."},
            agent="claude-fable",
        ))

    assert [event.kind for event in _events(model)] == ["agent_message", "agent_message"]
    assert [event.payload["turn_summary"]["total"] for event in _events(model)] == [2, 2]


def test_textual_feed_turn_summary_after_final_lifecycle_becomes_footer():
    """No caminho API o lifecycle COMPLETED do running_status antecede o resumo."""
    model = TextualFeedModel()
    model.apply(TextualUiEvent("agent_update", {"label": "Claude", "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent(
        "agent_lifecycle",
        _agent_lifecycle_payload("concluído", status=AgentLifecycleStatus.COMPLETED),
        agent="claude",
    ))
    assert model.apply(TextualUiEvent(
        "turn_summary",
        {"total": 1, "ok_count": 1, "duration": "1.0s"},
        agent="claude",
    )) is False
    assert model.apply(TextualUiEvent("agent_message", {"label": "Claude", "content": "ok"}, agent="claude"))

    assert [event.kind for event in _events(model)] == ["agent_message"]
    assert model.items[0].event.payload["turn_summary"]["total"] == 1


def test_textual_feed_drops_turn_summary_without_final_message_on_next_run():
    """Delegação com show_output=False emite o resumo, mas a resposta não entra no feed.

    O resumo não pode aparecer sozinho nem virar rodapé do turno seguinte do
    mesmo agente, qualquer que seja o sinal de nova execução (API ou CLI).
    """
    scoped = {"label": "Codex", "run_id": "agentrun:2"}
    new_run_signals = [
        TextualUiEvent("agent_update", {**scoped, "content": "gerando..."}, agent="codex"),
        TextualUiEvent("agent_update", {**scoped, "content": "lendo arquivos"}, agent="codex"),
        TextualUiEvent(
            "agent_lifecycle",
            {**scoped, **_agent_lifecycle_payload("conectando...", status=AgentLifecycleStatus.RUNNING)},
            agent="codex",
        ),
    ]
    for signal in new_run_signals:
        model = TextualFeedModel()
        model.apply(TextualUiEvent("agent_message", {"label": "Codex", "content": "Resposta anterior."}, agent="codex"))
        assert model.apply(TextualUiEvent(
            "turn_summary",
            {"label": "Codex", "total": 3, "ok_count": 3, "duration": "9.0s"},
            agent="codex",
        )) is False
        assert [event.kind for event in _events(model)] == ["agent_message"]

        model.apply(signal)
        model.apply(TextualUiEvent("visual_reset", scoped, agent="codex"))
        model.apply(TextualUiEvent("agent_message", {"label": "Codex", "content": "Resposta sem tools."}, agent="codex"))

        assert [event.kind for event in _events(model)] == ["agent_message", "agent_message"], signal.kind
        assert "turn_summary" not in model.items[-1].event.payload, signal.kind


def test_textual_feed_marks_plain_events_as_append_only():
    model = TextualFeedModel()

    event = TextualUiEvent("plain", "linha")

    assert model.apply(event) is True
    assert len(model.items) == 1
    assert model.items[-1].event is event


def test_textual_feed_replaces_transient_in_place():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", {"label": "Claude", "content": "gerando..."}, agent="claude"))
    (first,) = model.items

    second = TextualUiEvent("agent_update", {"content": "Oi"}, agent="claude")
    model.apply(second)

    assert len(model.items) == 1
    assert model.items[0] is not first
    assert model.items[0].event is second
    assert model.items[0].transient is True


def test_textual_feed_attaches_tool_preview_to_agent_transient():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] analisando", agent="openai"))
    model.apply(TextualUiEvent("tool_preview", "⌘ read_file a.py", agent="openai"))

    assert len(model.items) == 1
    assert model.items[0].transient is True
    assert model.items[0].event.kind == "agent_update"
    assert model.items[0].event.payload["content"] == "[thinking] analisando"
    assert tool_texts(model.items[0].event.payload["tools"]) == ["⌘ read_file a.py"]

    model.apply(TextualUiEvent("agent_update", "[thinking] analisando mais", agent="openai"))

    assert len(model.items) == 1
    assert model.items[0].event.payload["content"] == "[thinking] analisando mais"
    assert tool_texts(model.items[0].event.payload["tools"]) == ["⌘ read_file a.py"]


def test_textual_feed_collapses_command_start_into_completion():
    now = [10.0]
    model = TextualFeedModel(clock=lambda: now[0])

    model.apply(TextualUiEvent("agent_update", "[thinking] rodando", agent="codex"))
    command = {"cmd": "/bin/bash -lc 'pytest'"}
    model.apply(TextualUiEvent("tool_preview", tool_msg("exec_command", command, tool_call_id="c1"), agent="codex"))
    now[0] = 10.3
    # O fim sem duration_ms tem a duração medida pelo relógio do modelo.
    model.apply(TextualUiEvent("tool_preview", tool_msg("exec_command", command, status="ok", tool_call_id="c1"), agent="codex"))

    [entry] = model.items[0].event.payload["tools"]
    assert entry["status"] == "ok"
    assert entry["duration_ms"] == 300
    assert entry["text"] == "✓ ⚙ pytest · 300ms"


def test_textual_feed_collapses_command_start_into_error_completion():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] rodando", agent="codex"))
    command = {"cmd": "/bin/bash -lc 'pytest'"}
    model.apply(TextualUiEvent("tool_preview", tool_msg("exec_command", command, tool_call_id="c1"), agent="codex"))
    model.apply(TextualUiEvent(
        "tool_preview",
        tool_msg("exec_command", command, status="error", tool_call_id="c1", duration_ms=1200, exit_code=1),
        agent="codex",
    ))

    assert tool_texts(model.items[0].event.payload["tools"]) == ["✗ ⚙ pytest · 1.2s · exit 1"]


def test_textual_feed_collapses_file_edit_start_into_completion():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] editando", agent="codex"))
    model.apply(TextualUiEvent("tool_preview", tool_msg("Edit", {"file_path": "app.py"}, tool_call_id="e1"), agent="codex"))
    model.apply(TextualUiEvent(
        "tool_preview",
        tool_msg("Edit", {"file_path": "app.py"}, status="ok", tool_call_id="e1", duration_ms=40),
        agent="codex",
    ))

    assert tool_texts(model.items[0].event.payload["tools"]) == ["✓ ✎ editar app.py · 40ms"]


def test_textual_feed_keeps_distinct_commands_as_separate_lines():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] rodando", agent="codex"))
    model.apply(TextualUiEvent("tool_preview", "$ ls", agent="codex"))
    model.apply(TextualUiEvent("tool_preview", "$ pwd", agent="codex"))

    assert tool_texts(model.items[0].event.payload["tools"]) == ["$ ls", "$ pwd"]


def test_textual_feed_keeps_thinking_content_while_tools_stream():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] planejando refactor", agent="codex"))
    model.apply(TextualUiEvent("tool_preview", "$ ls", agent="codex"))
    model.apply(TextualUiEvent("tool_preview", "⌘ read_file app.py", agent="codex"))

    assert len(model.items) == 1
    payload = model.items[0].event.payload
    assert payload["content"] == "[thinking] planejando refactor"
    assert tool_texts(payload["tools"]) == ["$ ls", "⌘ read_file app.py"]


def test_textual_feed_preserves_tool_history_and_marks_hidden_entries():
    model = TextualFeedModel()
    model.apply(TextualUiEvent("agent_update", {"content": "pensando"}, agent="codex"))

    for index in range(14):
        model.apply(TextualUiEvent(
            "tool_preview",
            tool_msg("exec_command", {"cmd": f"tool-{index}"}, tool_call_id=f"c{index}"),
            agent="codex",
        ))

    payload = model.items[0].event.payload
    assert payload["tools"][0] == {"marker": True, "text": "⋮ +9 ferramentas anteriores"}
    assert tool_texts(payload["tools"][1:]) == [f"$ tool-{index}" for index in range(9, 14)]
    assert tool_texts(model._transient_tools_by_agent["codex"]) == [
        f"$ tool-{index}" for index in range(14)
    ]

    model.apply(TextualUiEvent(
        "tool_preview",
        tool_msg("exec_command", {"cmd": "tool-0"}, status="ok", tool_call_id="c0", duration_ms=5),
        agent="codex",
    ))

    assert model._transient_tools_by_agent["codex"][0]["text"] == "✓ $ tool-0 · 5ms"
    assert len(model._transient_tools_by_agent["codex"]) == 14


def test_textual_tool_history_indicator_is_not_rendered_as_a_tool():
    event = TextualUiEvent(
        "agent_update",
        {
            "content": "pensando",
            "tools": ["⋮ +2 ferramentas anteriores", "$ tool-atual"],
        },
        agent="codex",
    )
    console = Console(width=100, record=True)

    console.print(_render_event(event))
    rendered = console.export_text()

    assert "⋮ +2 ferramentas anteriores" in rendered
    assert "⚒ ⋮" not in rendered


def test_textual_feed_drops_lifecycle_placeholder_when_tools_start():
    model = TextualFeedModel()

    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {
                "status": "running",
                "message": AGENT_EXECUTION_STARTED_MESSAGE,
            },
            agent="codex",
        )
    )
    model.apply(TextualUiEvent("tool_preview", "usando grep", agent="codex"))

    assert len(model.items) == 1
    payload = model.items[0].event.payload
    assert model.items[0].event.kind == "agent_update"
    assert payload["content"] == ""
    assert tool_texts(payload["tools"]) == ["usando grep"]


def test_textual_feed_does_not_treat_arbitrary_text_as_lifecycle_placeholder():
    model = TextualFeedModel()

    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {"status": "running", "message": "iniciando execucao"},
            agent="codex",
        )
    )
    model.apply(TextualUiEvent("tool_preview", "usando grep", agent="codex"))

    assert model.items[0].event.kind == "agent_lifecycle"
    assert model.items[0].event.payload["message"] == "iniciando execucao"


def test_textual_feed_clears_tool_preview_with_final_agent_message():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] analisando", agent="openai"))
    model.apply(TextualUiEvent("tool_preview", "⌘ read_file a.py", agent="openai"))
    model.apply(TextualUiEvent("agent_message", {"content": "final", "label": "OpenAI"}, agent="openai"))

    assert len(model.items) == 1
    assert model.items[0].transient is False
    assert model.items[0].event.kind == "agent_message"
    assert "tools" not in model.items[0].event.payload


def test_textual_feed_clears_tool_preview_on_reconnecting_lifecycle_before_retry():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] analisando", agent="openai"))
    model.apply(TextualUiEvent("tool_preview", "⌘ read_file a.py", agent="openai"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {"status": "reconnecting", "message": "falha ao comunicar; reconectando"},
            agent="openai",
        )
    )

    assert len(model.items) == 1
    assert model.items[0].transient is True
    assert model.items[0].event.kind == "agent_lifecycle"
    assert "tools" not in model.items[0].event.payload

    model.apply(TextualUiEvent("agent_update", "[thinking] nova tentativa", agent="openai"))

    assert model.items[0].event.kind == "agent_update"
    assert model.items[0].event.payload == "[thinking] nova tentativa"


def test_textual_feed_failed_lifecycle_is_final_even_when_message_mentions_retry():
    """O texto não decide o fim da execução: re-tentativa chega como RETRYING."""
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] analisando", agent="openai"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {"status": "failed", "message": "falhou na tentativa 2; reconectando"},
            agent="openai",
        )
    )

    assert model.items == []
    assert model._is_finalized_agent("openai")


def test_textual_feed_clears_tool_preview_on_completed_lifecycle():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] analisando", agent="openai"))
    model.apply(TextualUiEvent("tool_preview", "⌘ read_file a.py", agent="openai"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            _agent_lifecycle_payload("concluído", status=AgentLifecycleStatus.COMPLETED),
            agent="openai",
        )
    )

    assert model.items == []


def test_textual_feed_lifecycle_boundary_uses_status_not_message_text():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] analisando", agent="openai"))
    model.apply(TextualUiEvent("tool_preview", "⌘ read_file a.py", agent="openai"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            _agent_lifecycle_payload("concluído textual, mas ainda running", status=AgentLifecycleStatus.RUNNING),
            agent="openai",
        )
    )

    assert model.items[0].event.payload["status"] == "running"
    assert tool_texts(model.items[0].event.payload["tools"]) == ["⌘ read_file a.py"]



def test_textual_feed_terminal_failed_lifecycle_removes_transient():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "executando", agent="claude"))

    assert model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            _agent_lifecycle_payload("falhou", status=AgentLifecycleStatus.FAILED),
            agent="claude",
        )
    ) is True

    assert model.items == []


def test_textual_feed_ignores_late_transients_after_failed_lifecycle():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "executando", agent="claude"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            _agent_lifecycle_payload("falhou", status=AgentLifecycleStatus.FAILED),
            agent="claude",
        )
    )

    assert model.apply(TextualUiEvent("tool_preview", "late tool", agent="claude")) is False
    assert model.apply(TextualUiEvent("pending_input", {"label": "Claude"}, agent="claude")) is False

    assert model.items == []


def test_textual_feed_agent_update_starts_new_run_after_failed_lifecycle():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "executando", agent="claude"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            _agent_lifecycle_payload("falhou", status=AgentLifecycleStatus.FAILED),
            agent="claude",
        )
    )

    assert model.apply(TextualUiEvent("agent_update", "nova tentativa", agent="claude")) is True
    assert len(model.items) == 1
    assert model.items[0].event.kind == "agent_update"
    assert model.items[0].event.payload == "nova tentativa"


def test_textual_feed_uses_delegation_id_to_isolate_same_agent_runs():
    model = TextualFeedModel()

    first = {"label": "Claude", "delegation_id": "one"}
    second = {"label": "Claude", "delegation_id": "two"}

    model.apply(TextualUiEvent("agent_update", {**first, "content": "gerando..."}, agent="claude-sonnet"))
    model.apply(TextualUiEvent("agent_update", {**second, "content": "gerando..."}, agent="claude-sonnet"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {**first, **_agent_lifecycle_payload("concluído", status=AgentLifecycleStatus.COMPLETED)},
            agent="claude-sonnet",
        )
    )
    model.apply(TextualUiEvent("agent_update", {**second, "content": "ainda rodando"}, agent="claude-sonnet"))

    assert len(model.items) == 1
    assert model.items[0].event.kind == "agent_update"
    assert model.items[0].event.payload["delegation_id"] == "two"


def test_textual_feed_uses_run_id_to_isolate_same_agent_runs():
    model = TextualFeedModel()

    first = {"label": "Claude", "run_id": "agentrun:one", "delegation_id": "same"}
    second = {"label": "Claude", "run_id": "agentrun:two", "delegation_id": "same"}

    model.apply(TextualUiEvent("agent_update", {**first, "content": "gerando..."}, agent="claude-sonnet"))
    model.apply(TextualUiEvent("agent_update", {**second, "content": "gerando..."}, agent="claude-sonnet"))
    model.apply(TextualUiEvent("agent_update", {**first, "content": "primeiro"}, agent="claude-sonnet"))
    model.apply(TextualUiEvent("agent_update", {**second, "content": "segundo"}, agent="claude-sonnet"))

    assert len(model.items) == 2
    assert {item.event.payload["run_id"] for item in model.items} == {
        "agentrun:one",
        "agentrun:two",
    }


def test_textual_feed_exposes_active_transient_slots():
    model = TextualFeedModel()
    first = {"label": "Claude", "run_id": "agentrun:one"}
    second = {"label": "Claude", "run_id": "agentrun:two"}

    model.apply(TextualUiEvent("plain", "persistente"))
    model.apply(TextualUiEvent("agent_update", {**first, "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent("agent_update", {**second, "content": "gerando..."}, agent="claude"))

    assert model.has_transients is True
    assert [index for index, _ in model.transient_items()] == [1, 2]

    model.apply(TextualUiEvent("agent_message", {**first, "content": "final"}, agent="claude"))

    assert [index for index, _ in model.transient_items()] == [2]

    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {**second, **_agent_lifecycle_payload("concluído", status=AgentLifecycleStatus.COMPLETED)},
            agent="claude",
        )
    )

    assert model.has_transients is False
    assert model.transient_items() == []


def test_textual_feed_agent_message_replaces_run_id_transient():
    model = TextualFeedModel()

    payload = {"label": "Claude", "run_id": "agentrun:one"}
    model.apply(TextualUiEvent("agent_update", {**payload, "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent("agent_update", {**payload, "content": "parcial"}, agent="claude"))

    final = TextualUiEvent(
        "agent_message",
        {**payload, "content": "final"},
        agent="claude",
    )
    assert model.apply(final) is True

    assert len(model.items) == 1
    assert model.items[0].transient is False
    assert model.items[0].event is final


def test_textual_feed_tool_preview_preserves_run_metadata():
    model = TextualFeedModel()

    assert model.apply(
        TextualUiEvent(
            "tool_preview",
            {
                **tool_msg("read_file", {"path": "foo.py"}),
                "label": "MCP HTTP",
                "run_id": "http:run-1",
                "transport": "mcp_http",
            },
            agent="mcp-http",
        )
    )

    assert len(model.items) == 1
    payload = model.items[0].event.payload
    assert payload["run_id"] == "http:run-1"
    assert payload["transport"] == "mcp_http"
    assert "tool_line" not in payload
    [entry] = payload["tools"]
    # O transporte do topo vira o da entrada e não muda o texto da linha.
    assert entry["transport"] == "mcp_http"
    assert entry["text"] == "⌕ ler foo.py"


def test_textual_feed_cli_tool_preview_with_run_id_matches_by_tool_call_id():
    model = TextualFeedModel()
    payload = {
        "label": "Codex",
        "run_id": "agentrun:codex-1",
        "transport": "chat",
    }

    model.apply(TextualUiEvent(
        "tool_preview",
        {**payload, **tool_msg("read_file", {"path": "foo.py"}, tool_call_id="r1")},
        agent="codex",
    ))
    model.apply(TextualUiEvent(
        "tool_preview",
        {**payload, **tool_msg("read_file", {"path": "foo.py"}, status="ok", tool_call_id="r1", duration_ms=8)},
        agent="codex",
    ))

    assert tool_texts(model.items[0].event.payload["tools"]) == ["✓ ⌕ ler foo.py · 8ms"]


def test_textual_feed_legacy_tool_lines_never_match_each_other():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("tool_preview", "⚒ read_file foo.py", agent="codex"))
    model.apply(TextualUiEvent("tool_preview", "✓ read_file foo.py", agent="codex"))

    tools = model.items[0].event.payload["tools"]
    # Texto legado entra cru: nenhum glifo ou prefixo é interpretado.
    assert tool_texts(tools) == ["⚒ read_file foo.py", "✓ read_file foo.py"]
    assert all(entry["tool"] == "" and entry["status"] == "running" for entry in tools)


def test_textual_feed_keeps_cli_and_http_mcp_tool_state_isolated():
    now = [10.0]
    model = TextualFeedModel(
        clock=lambda: now[0],
        tool_preview_dwell_seconds=0.5,
    )
    cli_payload = {
        "label": "Codex",
        "run_id": "http:cli-run-name",
        "transport": "chat",
    }
    http_payload = {
        "label": "MCP HTTP",
        "run_id": "http:mcp-run",
        "transport": "mcp_http",
        "client_name": "chatgpt",
        "mcp_msg_id": "1",
    }
    read = {"path": "foo.py"}

    model.apply(TextualUiEvent(
        "tool_preview",
        {**cli_payload, **tool_msg("read_file", read, tool_call_id="r1")},
        agent="codex",
    ))
    model.apply(TextualUiEvent(
        "tool_preview",
        {**http_payload, **tool_msg("read_file", read)},
        agent="mcp-http",
    ))
    model.apply(TextualUiEvent(
        "tool_preview",
        {**cli_payload, **tool_msg("read_file", read, status="ok", tool_call_id="r1", duration_ms=3)},
        agent="codex",
    ))
    model.apply(TextualUiEvent(
        "tool_state",
        {
            **http_payload,
            "msg_id": "1",
            "tool_name": "read_file",
            "status": "finished",
            "duration_ms": 7,
        },
        agent="mcp-http",
    ))

    assert len(model.items) == 2
    cli_item = next(item for item in model.items if item.event.agent == "codex")
    http_item = next(item for item in model.items if item.event.agent == "mcp-http")
    assert tool_texts(cli_item.event.payload["tools"]) == ["✓ ⌕ ler foo.py · 3ms"]
    assert tool_texts(http_item.event.payload["tools"]) == ["✓ ⌕ ler foo.py · 7ms"]

    now[0] = 10.5
    assert model.expire_tool_previews()
    assert len(model.items) == 1
    assert model.items[0].event.agent == "codex"


def test_textual_feed_http_mcp_tool_preview_merges_status():
    model = TextualFeedModel()
    payload = {
        "label": "MCP HTTP",
        "run_id": "http:run-1",
        "transport": "mcp_http",
        "mcp_msg_id": "4",
    }

    model.apply(TextualUiEvent("tool_preview", {**payload, **tool_msg("read_file", {"path": "foo.py"})}, agent="mcp-http"))
    model.apply(
        TextualUiEvent(
            "tool_preview",
            {**payload, **tool_msg("read_file", {"path": "foo.py"}, status="ok", duration_ms=2)},
            agent="mcp-http",
        )
    )

    assert tool_texts(model.items[0].event.payload["tools"]) == ["✓ ⌕ ler foo.py · 2ms"]


def test_textual_feed_groups_http_mcp_tools_by_client_across_sessions_and_runs():
    model = TextualFeedModel()

    first = {
        **tool_msg("grep_search", {"pattern": "MCP"}),
        "label": "🤖  mcp-http",
        "run_id": "http:run-1",
        "session_id": "session-1",
        "client_name": "chatgpt",
        "client_version": "1",
        "transport": "mcp_http",
        "mcp_msg_id": "1",
    }
    second = {
        **tool_msg("get_git_status"),
        "label": "🤖  mcp-http",
        "run_id": "http:run-2",
        "session_id": "session-2",
        "client_name": "chatgpt",
        "client_version": "1",
        "transport": "mcp_http",
        "mcp_msg_id": "2",
    }

    model.apply(TextualUiEvent("tool_preview", first, agent="mcp-http"))
    model.apply(TextualUiEvent("tool_preview", second, agent="mcp-http"))

    assert len(model.items) == 1
    assert tool_texts(model.items[0].event.payload["tools"]) == [
        '⌕ buscar "MCP"',
        "⌕ git status",
    ]


def test_textual_feed_http_mcp_keeps_identical_calls_as_distinct_requests():
    model = TextualFeedModel()
    common = {
        **tool_msg("read_file", {"path": "README.md"}),
        "label": "🤖  mcp-http",
        "client_name": "chatgpt",
        "transport": "mcp_http",
    }

    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, "run_id": "http:run-1", "mcp_msg_id": "1"},
        agent="mcp-http",
    ))
    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, "run_id": "http:run-2", "mcp_msg_id": "1"},
        agent="mcp-http",
    ))

    assert len(model.items) == 1
    assert tool_texts(model.items[0].event.payload["tools"]) == [
        "⌕ ler README.md",
        "⌕ ler README.md",
    ]


def test_textual_feed_separates_distinct_http_mcp_clients():
    model = TextualFeedModel()

    model.apply(TextualUiEvent(
        "tool_preview",
        {
            "content": "⚒ grep_search MCP",
            "run_id": "http:run-1",
            "session_id": "session-1",
            "client_name": "chatgpt",
            "transport": "mcp_http",
            "mcp_msg_id": "1",
        },
        agent="mcp-http",
    ))
    model.apply(TextualUiEvent(
        "tool_preview",
        {
            "content": "⚒ read_file README.md",
            "run_id": "http:run-2",
            "session_id": "session-2",
            "client_name": "other-client",
            "transport": "mcp_http",
            "mcp_msg_id": "2",
        },
        agent="mcp-http",
    ))

    assert len(model.items) == 2


def test_textual_feed_http_mcp_tracks_and_projects_live_summary():
    now = [10.0]
    model = TextualFeedModel(
        clock=lambda: now[0],
        tool_preview_dwell_seconds=0.5,
    )
    common = {
        "label": "🤖  mcp-http",
        "session_id": "session-1",
        "transport": "mcp_http",
    }

    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, **tool_msg("grep_search", {"pattern": "MCP"}), "run_id": "http:1", "mcp_msg_id": "1"},
        agent="mcp-http",
    ))
    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, **tool_msg("get_git_status"), "run_id": "http:2", "mcp_msg_id": "2"},
        agent="mcp-http",
    ))

    assert model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "run_id": "http:1",
            "msg_id": "1",
            "tool_name": "grep_search",
            "status": "finished",
            "duration_ms": 30,
        },
        agent="mcp-http",
    ))
    payload = model.items[0].event.payload
    assert tool_texts(payload["tools"]) == ['✓ ⌕ buscar "MCP" · 30ms', "⌕ git status"]
    assert payload["tool_total"] == 1
    assert payload["tool_ok_count"] == 1
    assert payload["tool_err_count"] == 0
    assert payload["tool_duration_ms"] == 30

    assert model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "run_id": "http:2",
            "msg_id": "2",
            "tool_name": "get_git_status",
            "status": "failed",
            "duration_ms": 20,
        },
        agent="mcp-http",
    ))
    payload = model.items[0].event.payload
    assert tool_texts(payload["tools"]) == ['✓ ⌕ buscar "MCP" · 30ms', "✗ ⌕ git status · 20ms"]
    assert payload["tool_total"] == 2
    assert payload["tool_ok_count"] == 1
    assert payload["tool_err_count"] == 1
    # Wall-clock do burst: as duas concluem em t=10.0 e a mais longa começou
    # 30ms antes; a soma (50ms) contaria a sobreposição duas vezes.
    assert payload["tool_duration_ms"] == 30
    agent_key = next(iter(model._mcp_http_tool_stats_by_agent))
    assert model._mcp_http_tool_stats_by_agent[agent_key] == {
        "total": 2,
        "ok_count": 1,
        "err_count": 1,
        "started_ms": 9970,
        "finished_ms": 10000,
        "duration_ms": 30,
    }

    assert not model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "run_id": "http:2",
            "msg_id": "2",
            "tool_name": "get_git_status",
            "status": "failed",
        },
        agent="mcp-http",
    ))
    assert model._mcp_http_tool_stats_by_agent[agent_key]["total"] == 2

    now[0] = 10.49
    assert not model.expire_tool_previews()
    assert "tools" in model.items[0].event.payload

    now[0] = 10.5
    assert model.expire_tool_previews()
    assert model.items == []


def test_textual_feed_http_mcp_terminal_state_without_preview_expires():
    now = [10.0]
    model = TextualFeedModel(
        clock=lambda: now[0],
        tool_preview_dwell_seconds=0.5,
    )

    assert model.apply(TextualUiEvent(
        "tool_state",
        {
            "label": "MCP HTTP",
            "run_id": "http:run-1",
            "transport": "mcp_http",
            "client_name": "chatgpt",
            "msg_id": "1",
            "tool_name": "read_file",
            "status": "finished",
            "duration_ms": 20,
        },
        agent="mcp-http",
    ))

    assert tool_texts(model.items[0].event.payload["tools"]) == ["✓ ⌕ read_file · 20ms"]
    assert model.items[0].event.payload["tool_total"] == 1
    now[0] = 10.5
    assert model.expire_tool_previews()
    assert model.items == []


def test_textual_feed_http_mcp_new_tool_extends_completed_burst_visibility():
    now = [10.0]
    model = TextualFeedModel(
        clock=lambda: now[0],
        tool_preview_dwell_seconds=0.5,
    )
    common = {
        "label": "🤖  mcp-http",
        "client_name": "chatgpt",
        "transport": "mcp_http",
    }

    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, **tool_msg("grep_search", {"pattern": "MCP"}), "run_id": "http:1", "mcp_msg_id": "1"},
        agent="mcp-http",
    ))
    model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "run_id": "http:1",
            "msg_id": "1",
            "tool_name": "grep_search",
            "status": "finished",
        },
        agent="mcp-http",
    ))

    now[0] = 10.4
    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, **tool_msg("read_file", {"path": "README.md"}), "run_id": "http:2", "mcp_msg_id": "2"},
        agent="mcp-http",
    ))

    now[0] = 10.5
    assert not model.expire_tool_previews()
    assert tool_texts(model.items[0].event.payload["tools"]) == [
        '✓ ⌕ buscar "MCP" · 0ms',
        "⌕ ler README.md",
    ]

    model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "run_id": "http:2",
            "msg_id": "2",
            "tool_name": "read_file",
            "status": "finished",
        },
        agent="mcp-http",
    ))
    now[0] = 10.99
    assert not model.expire_tool_previews()
    now[0] = 11.0
    assert model.expire_tool_previews()
    assert model.items == []


def test_textual_feed_http_mcp_idle_does_not_close_block_while_tool_is_running():
    now = [10.0]
    model = TextualFeedModel(
        clock=lambda: now[0],
        tool_preview_dwell_seconds=0.5,
    )
    common = {
        "label": "🤖  mcp-http",
        "client_name": "chatgpt",
        "transport": "mcp_http",
    }

    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, **tool_msg("grep_search", {"pattern": "MCP"}), "run_id": "http:1", "mcp_msg_id": "1"},
        agent="mcp-http",
    ))
    model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "run_id": "http:1",
            "msg_id": "1",
            "tool_name": "grep_search",
            "status": "finished",
        },
        agent="mcp-http",
    ))
    model.apply(TextualUiEvent(
        "tool_preview",
        {**common, **tool_msg("read_file", {"path": "README.md"}), "run_id": "http:2", "mcp_msg_id": "2"},
        agent="mcp-http",
    ))

    now[0] = 11.0
    assert not model.expire_tool_previews()
    assert len(model.items) == 1
    assert tool_texts(model.items[0].event.payload["tools"]) == [
        '✓ ⌕ buscar "MCP" · 0ms',
        "⌕ ler README.md",
    ]

    model.apply(TextualUiEvent(
        "tool_state",
        {
            **common,
            "run_id": "http:2",
            "msg_id": "2",
            "tool_name": "read_file",
            "status": "finished",
        },
        agent="mcp-http",
    ))
    now[0] = 11.5
    assert model.expire_tool_previews()
    assert model.items == []


def test_textual_render_event_groups_mcp_http_identity_tools_and_summary():
    event = TextualUiEvent(
        "agent_update",
        {
            "content": "",
            "label": "🤖  mcp-http",
            "style": "cyan",
            "theme": "chat",
            "transport": "mcp_http",
            "tools": ["⚒ get_git_status"],
            "tool_total": 3,
            "tool_ok_count": 3,
            "tool_err_count": 0,
            "tool_duration_ms": 1200,
        },
        agent="mcp-http",
    )
    console = Console(record=True, width=120)

    console.print(_render_event(event))
    output = console.export_text()

    assert "●  🤖  mcp-http" in output
    assert "☁" not in output
    assert "get_git_status" in output
    assert "3 ferramentas · 1.2s" in output
    assert "concluída" not in output


def test_textual_render_event_agent_message_includes_turn_summary_footer():
    event = TextualUiEvent(
        "agent_message",
        {
            "content": "Resposta final.",
            "label": "🤖  Claude Fable",
            "style": "cyan",
            "theme": "chat",
            "turn_summary": {
                "total": 5,
                "ok_count": 4,
                "err_count": 1,
                "duration": "12.3s",
            },
        },
        agent="claude-fable",
    )
    console = Console(record=True, width=120)

    console.print(_render_event(event))
    output = console.export_text()

    assert "Resposta final." in output
    assert "5 ferramentas · 1 falha · 12.3s" in output
    assert "concluída" not in output


def _find_markdown(node):
    from rich.markdown import Markdown
    from rich.table import Table

    if isinstance(node, Markdown):
        return node
    if isinstance(node, renderables._GutterRow):
        return _find_markdown(node.content)
    if isinstance(node, renderables._LiveTailRenderable):
        return _find_markdown(node.head)
    if isinstance(node, Table):
        for column in node.columns:
            for cell in column._cells:
                found = _find_markdown(cell)
                if found is not None:
                    return found
    if isinstance(node, Group):
        for child in node.renderables:
            found = _find_markdown(child)
            if found is not None:
                return found
    if isinstance(node, Padding):
        return _find_markdown(node.renderable)
    return None


def _thinking_update_event(content: str) -> TextualUiEvent:
    return TextualUiEvent(
        "agent_update",
        {"content": content, "label": "Codex", "style": "cyan", "theme": "chat"},
        agent="codex",
    )


def test_textual_thinking_with_markdown_renders_markdown():
    renderables._live_markdown_cache.clear()
    event = _thinking_update_event("**Plano**\n\n- ler o arquivo\n- aplicar patch")
    renderable = _render_event(event)

    assert _find_markdown(renderable) is not None

    console = Console(record=True, width=80)
    console.print(renderable)
    output = console.export_text()
    assert "**" not in output
    assert "Plano" in output
    assert "aplicar patch" in output


def test_textual_thinking_plain_text_preserves_line_breaks():
    # Sem marcadores markdown o texto segue plano — Markdown colapsaria as
    # quebras de linha literais do stdout de agentes CLI.
    event = _thinking_update_event("linha um\nlinha dois")
    renderable = _render_event(event)

    assert _find_markdown(renderable) is None

    console = Console(record=True, width=80)
    console.print(renderable)
    output = console.export_text()
    assert "linha um" in output
    assert "linha dois" in output


def test_textual_live_answer_is_not_rendered_as_thinking():
    # A resposta parcial de agentes de API ocupa o mesmo bloco transitório,
    # mas sem o itálico que identifica o raciocínio.
    def styled(event):
        console = Console(record=True, width=80, force_terminal=True, color_system="standard")
        console.print(_render_event(event))
        return console.export_text(styles=True)

    thinking = _thinking_update_event("linha um\nlinha dois")
    answer = _thinking_update_event("linha um\nlinha dois")
    answer.payload["answer"] = True

    assert "\x1b[3m" in styled(thinking)
    assert "\x1b[3m" not in styled(answer)
    assert "linha dois" in styled(answer)

    renderables._live_markdown_cache.clear()
    markdown_answer = _thinking_update_event("**Resumo**\n\n- item")
    markdown_answer.payload["answer"] = True
    assert _find_markdown(_render_event(markdown_answer)).style == ""


def test_textual_renderer_marks_answer_transient():
    bridge = TextualUiBridge()
    events = []
    bridge.emit = events.append
    renderer = TextualRenderer(bridge)

    renderer.update_agent_transient("chatgpt", "pensando")
    renderer.update_agent_transient("chatgpt", "resposta parcial", answer=True)

    assert "answer" not in events[0].payload
    assert events[1].payload["answer"] is True
    assert events[1].payload["content"] == "resposta parcial"


def test_textual_thinking_markdown_skips_oversized_content():
    text = "**bloco** " + "a" * renderables._LIVE_MARKDOWN_MAX_CHARS
    renderable = _render_event(_thinking_update_event(text))
    assert _find_markdown(renderable) is None


def test_textual_lifecycle_status_never_renders_markdown():
    body = renderables._build_agent_live_body("**status** operacional", None, "cyan", thinking=False)
    assert _find_markdown(body) is None


def test_textual_thinking_markdown_cache_reuses_instance():
    renderables._live_markdown_cache.clear()
    first = renderables._live_markdown("**mesmo** texto", "italic")
    second = renderables._live_markdown("**mesmo** texto", "italic")
    assert first is not None
    assert first is second


def test_textual_live_tail_keeps_short_content_intact():
    assert renderables._live_tail("linha um\nlinha dois") == ("linha um\nlinha dois", "")


def test_textual_live_tail_hides_older_lines_with_counter():
    limit = renderables._LIVE_TAIL_LINE_LIMIT
    text = "\n".join(f"l{index}" for index in range(limit + 12))
    tail, label = renderables._live_tail(text)
    assert tail.splitlines() == [f"l{index}" for index in range(12, limit + 12)]
    assert label == "⋮ +12 linhas anteriores"


def test_textual_live_tail_caps_giant_single_line():
    tail, label = renderables._live_tail("x" * 5000)
    assert len(tail) == renderables._LIVE_TAIL_MAX_CHARS
    assert label == "⋮ trecho anterior oculto"


def test_textual_live_thinking_shows_only_tail_of_long_content():
    # O bloco vivo tem altura limitada: sem teto, a scrollbar do feed pulsa a
    # cada chunk/hop enquanto o agente executa.
    lines = [f"pensamento {index:02d}" for index in range(1, 31)]
    renderable = _render_event(_thinking_update_event("\n".join(lines)))

    console = Console(record=True, width=80)
    console.print(renderable)
    output = console.export_text()
    assert "pensamento 30" in output
    assert "pensamento 01" not in output
    assert "linhas anteriores" in output


def test_textual_live_thinking_truncated_tail_never_renders_markdown():
    # Documento parcial pode abrir no meio de um bloco markdown; a cauda
    # truncada renderiza como texto plano.
    lines = [f"**pensamento {index}**" for index in range(30)]
    renderable = _render_event(_thinking_update_event("\n".join(lines)))
    assert _find_markdown(renderable) is None


def test_textual_feed_structured_tool_preview_stays_in_same_run():
    model = TextualFeedModel()
    payload = {"label": "OpenCode", "style": "blue", "run_id": "agentrun:opencode"}

    model.apply(TextualUiEvent("agent_update", {**payload, "content": "gerando..."}, agent="opencode"))
    model.apply(
        TextualUiEvent(
            "tool_preview",
            {**payload, "content": "⚒ read_file README.md"},
            agent="opencode",
        )
    )

    assert len(model.items) == 1
    assert model.items[0].event.payload["run_id"] == "agentrun:opencode"
    assert tool_texts(model.items[0].event.payload["tools"]) == ["⚒ read_file README.md"]


def test_textual_feed_final_without_run_id_replaces_single_active_run():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", {"label": "Claude", "run_id": "agentrun:one", "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent("agent_update", {"content": "parcial", "run_id": "agentrun:one"}, agent="claude"))

    final = TextualUiEvent("agent_message", {"content": "final", "label": "Claude"}, agent="claude")
    assert model.apply(final) is True

    assert len(model.items) == 1
    assert model.items[0].event is final


def test_textual_feed_visual_reset_with_run_id_clears_only_that_run():
    model = TextualFeedModel()

    first = {"label": "Claude", "run_id": "agentrun:one"}
    second = {"label": "Claude", "run_id": "agentrun:two"}
    model.apply(TextualUiEvent("agent_update", {**first, "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent("agent_update", {**second, "content": "gerando..."}, agent="claude"))

    assert len(model.items) == 2
    assert model.apply(TextualUiEvent("visual_reset", first, agent="claude")) is True

    assert len(model.items) == 1
    assert model.items[0].event.payload["run_id"] == "agentrun:two"


def test_textual_feed_visual_reset_clears_delegated_agent_transients_by_base_agent():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("plain", "persistente"))
    model.apply(TextualUiEvent("agent_update", {"label": "Claude", "delegation_id": "one", "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent("agent_update", {"label": "Claude", "delegation_id": "two", "content": "gerando..."}, agent="claude"))

    assert len(model.items) == 3

    assert model.apply(TextualUiEvent("visual_reset", agent="claude")) is True

    assert len(model.items) == 1
    assert model.items[0].event.kind == "plain"


def test_textual_feed_hydrates_restored_history():
    model = TextualFeedModel()

    changed = model.hydrate_from_history(
        [
            {"role": "human", "content": "olá"},
            {"role": "codex-gpt-5-5", "content": "feito"},
        ],
        user_label=">>>",
        agent_resolver=lambda _agent: ("blue", "Codex"),
    )

    assert changed is True
    assert [item.event.kind for item in model.items] == ["user_message", "agent_message"]
    assert model.items[0].event.payload["label"] == ">>>"
    assert model.items[1].event.agent == "codex-gpt-5-5"
    assert model.items[1].event.payload["label"] == "Codex"


def test_textual_feed_hydrated_history_carries_active_theme():
    """Mensagens restauradas devem renderizar com o tema persistido, não o default."""
    model = TextualFeedModel()

    assert model.hydrate_from_history(
        [
            {"role": "human", "content": "olá"},
            {"role": "claude", "content": "feito"},
        ],
        theme="classic",
    )

    assert all(item.event.payload["theme"] == "classic" for item in model.items)


def test_textual_feed_hydrated_history_without_theme_omits_key():
    model = TextualFeedModel()

    assert model.hydrate_from_history(
        [
            {"role": "human", "content": "olá"},
            {"role": "claude", "content": "feito"},
        ],
        theme=None,
    )

    assert all("theme" not in item.event.payload for item in model.items)


def test_textual_feed_final_message_without_transient_is_append_only():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("user_message", {"content": "oi"}))
    final = TextualUiEvent("agent_message", {"content": "final", "label": "Claude"}, agent="claude")
    model.apply(final)

    assert [item.event.kind for item in model.items] == ["user_message", "agent_message"]
    assert model.items[-1].event is final


def test_textual_feed_ignores_late_completed_lifecycle_after_final_message():
    model = TextualFeedModel()

    final = TextualUiEvent("agent_message", {"content": "Oi, Alex!", "label": "Claude"}, agent="claude")
    assert model.apply(final)

    changed = model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {"status": "completed", "message": "execução concluída"},
            agent="claude",
        )
    )

    assert changed is False
    assert len(model.items) == 1
    assert model.items[0].event is final


def test_textual_feed_accepts_lifecycle_again_after_new_agent_update():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_message", {"content": "primeira", "label": "Claude"}, agent="claude"))
    model.apply(TextualUiEvent("agent_update", {"label": "Claude", "content": "gerando..."}, agent="claude"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {"status": "completed", "message": "execução concluída"},
            agent="claude",
        )
    )

    assert len(model.items) == 1
    assert model.items[0].event.kind == "agent_message"


def test_textual_feed_preserves_other_agents_when_one_agent_finishes():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "execução concluída", agent="claude"))
    model.apply(TextualUiEvent("agent_update", "executando", agent="codex"))
    model.apply(TextualUiEvent("agent_message", {"content": "final claude", "label": "Claude"}, agent="claude"))

    events = _events(model)
    assert [event.agent for event in events] == ["claude", "codex"]
    assert events[0].kind == "agent_message"
    assert events[1].kind == "agent_update"


def test_textual_feed_ignores_interactive_question_events():
    model = TextualFeedModel()

    assert model.apply(TextualUiEvent("question", {"question": "aprovar?"})) is False
    assert model.apply(TextualUiEvent("question_clear")) is False

    assert model.items == []


def test_textual_renderer_emits_agent_lifecycle_event():
    bridge = TextualUiBridge()
    bridge.emit = Mock()
    renderer = TextualRenderer(bridge)

    renderer.show_agent_lifecycle("claude", "completed", "execução concluída")

    bridge.emit.assert_called_once()
    event = bridge.emit.call_args.args[0]
    assert event.kind == "agent_lifecycle"
    assert event.agent == "claude"
    assert event.payload["status"] == "completed"
    assert event.payload["message"] == "execução concluída"
    assert event.payload["label"] == "🤖  Claude"
    assert event.payload["style"] == "cyan"


def test_textual_renderer_emits_notification_event_outside_feed():
    bridge = TextualUiBridge()
    bridge.emit = Mock()
    renderer = TextualRenderer(bridge)

    renderer.show_notification("Resumo salvo", severity="information", timeout=4)

    bridge.emit.assert_called_once()
    event = bridge.emit.call_args.args[0]
    assert event.kind == "notification"
    assert event.payload == {
        "message": "Resumo salvo",
        "severity": "information",
        "timeout": 4,
    }


def test_textual_renderer_abort_message_stream_skips_event_after_show_message():
    bridge = TextualUiBridge()
    bridge.emit = Mock()
    renderer = TextualRenderer(bridge)

    renderer.show_message("claude-sonnet", "resposta final")
    bridge.emit.reset_mock()

    renderer.abort_message_stream("claude-sonnet")

    bridge.emit.assert_not_called()


def test_textual_status_exit_marks_success_as_completed():
    renderer = Mock()
    status = _TextualStatus(renderer, agent="openai")

    status.__exit__(None, None, None)

    renderer.update_status.assert_called_once_with(
        "openai",
        "concluído",
        status=AgentLifecycleStatus.COMPLETED,
    )


def test_textual_status_exit_marks_exception_as_failed():
    renderer = Mock()
    status = _TextualStatus(renderer, agent="openai")

    status.__exit__(RuntimeError, RuntimeError("boom"), None)

    renderer.update_status.assert_called_once_with(
        "openai",
        "falhou",
        status=AgentLifecycleStatus.FAILED,
    )


def test_textual_bridge_handles_events_synchronously_on_textual_thread():
    bridge = TextualUiBridge()
    textual_app = Mock()
    textual_app.flush_bridge_events = None

    bridge.attach_textual_app(textual_app)
    event = TextualUiEvent("user_message", {"content": "revise"})
    bridge.emit(event)

    textual_app.handle_bridge_event.assert_called_once_with(event)
    textual_app.call_from_thread.assert_not_called()


def test_textual_bridge_queues_cross_thread_events_without_waiting_for_textual():
    import threading

    bridge = TextualUiBridge()
    textual_app = Mock()
    bridge.attach_textual_app(textual_app)
    event = TextualUiEvent("agent_update", {"content": "token"}, agent="codex")

    worker = threading.Thread(target=bridge.emit, args=(event,))
    worker.start()
    worker.join(timeout=0.5)

    assert not worker.is_alive()
    textual_app.call_from_thread.assert_not_called()
    textual_app.handle_bridge_event.assert_not_called()
    assert bridge.drain_pending_events() == [event]


def test_textual_bridge_can_limit_drain_batch_without_losing_fifo_order():
    bridge = TextualUiBridge()
    events = [TextualUiEvent("plain", str(index)) for index in range(5)]
    for event in events:
        bridge.emit(event)

    assert bridge.drain_pending_events(max_items=2) == events[:2]
    assert bridge.drain_pending_events(max_items=2) == events[2:4]
    assert bridge.drain_pending_events(max_items=2) == events[4:]


def test_textual_bridge_does_not_reenter_an_active_ui_batch():
    bridge = TextualUiBridge()

    class TextualApp:
        _handling_bridge_batch = True

        def flush_bridge_events(self):
            raise AssertionError("não deve reentrar no lote ativo")

    app = TextualApp()
    bridge.attach_textual_app(app)
    event = TextualUiEvent("plain", "adiado")

    bridge.emit(event)

    assert bridge.drain_pending_events() == [event]


def test_textual_bridge_detach_ignores_an_older_app_instance():
    bridge = TextualUiBridge()
    old_app = Mock()
    current_app = Mock()

    bridge.attach_textual_app(old_app)
    bridge.attach_textual_app(current_app)
    bridge.detach_textual_app(old_app)

    assert bridge.textual_app is current_app

    bridge.detach_textual_app(current_app)
    assert bridge.textual_app is None
    assert bridge._textual_thread_id is None


def test_textual_app_reconciles_a_bridge_burst_once_per_frame():
    from types import SimpleNamespace
    from unittest.mock import patch

    captured_apps = []
    bridge = TextualUiBridge()
    quimera_app = SimpleNamespace(
        renderer=None,
        input_gate=SimpleNamespace(_build_toolbar_renderable=Mock(return_value="toolbar")),
    )

    def capture_app(app, *args, **kwargs):
        captured_apps.append(app)

    with patch("textual.app.App.run", capture_app):
        run_textual_quimera_app(quimera_app, bridge)

    app = captured_apps[0]
    feed = SimpleNamespace(
        is_vertical_scroll_end=False,
        sync_entries=Mock(),
    )
    toolbar = SimpleNamespace(
        size=SimpleNamespace(width=80),
        update=Mock(),
    )
    status_bar = SimpleNamespace(display=True, update=Mock())
    agent_status = SimpleNamespace(display=True, update=Mock())
    widgets = {
        "#feed": feed,
        "#toolbar": toolbar,
        "#status_bar": status_bar,
        "#agent_status": agent_status,
    }
    app.query_one = Mock(side_effect=lambda selector, *_: widgets[selector])
    app.refresh = Mock()
    app.call_after_refresh = Mock()
    events = [TextualUiEvent("plain", f"linha {index}") for index in range(100)]
    for event in events:
        bridge.emit(event)

    app._drain_bridge_events()

    feed.sync_entries.assert_called_once()
    assert len(feed.sync_entries.call_args.args[0]) == len(events)
    toolbar.update.assert_called_once_with("toolbar")
    status_bar.update.assert_called_once_with("")
    agent_status.update.assert_called_once_with("")
    app.refresh.assert_called_once_with(layout=False)


def test_textual_bridge_submit_input_echoes_user_before_queueing_message():
    bridge = TextualUiBridge()
    events = []

    class TextualApp:
        def handle_bridge_event(self, event):
            events.append((event.kind, event.payload))

        def call_from_thread(self, callback, event):
            callback(event)

    app = Mock(is_agent_running=False, active_agent_stdin=None, user_name="Alex")
    bridge.attach_quimera_app(app)
    bridge.attach_textual_app(TextualApp())

    bridge.submit_input("revise")

    assert events[0][0] == "user_message"
    assert events[0][1]["content"] == "revise"
    queued = bridge.input_queue.get_nowait()
    assert queued == "revise"
    assert queued.submission_id == events[0][1]["submission_id"]
    assert events[0][1]["submission"]["status"] == "accepted"
    app.chat_lifecycle.register_submission.assert_called_once_with(
        queued.submission_id,
        "revise",
    )


def test_textual_feed_updates_submission_inside_existing_user_turn():
    model = TextualFeedModel()
    model.apply(
        TextualUiEvent(
            "user_message",
            {
                "content": "revise",
                "submission_id": "submission:1",
                "submission": {
                    "submission_id": "submission:1",
                    "status": "accepted",
                    "elapsed_seconds": 0,
                },
            },
        )
    )

    changed = model.apply(
        TextualUiEvent(
            "submission_status",
            {
                "submission_id": "submission:1",
                "status": "queued",
                "queue_position": 2,
                "elapsed_seconds": 1,
            },
        )
    )

    assert changed is True
    assert len(model.items) == 1
    assert model.items[0].event.payload["submission"]["status"] == "queued"
    assert model.items[0].event.payload["submission"]["queue_position"] == 2


def test_textual_feed_ignores_out_of_order_submission_revision():
    model = TextualFeedModel()
    model.apply(
        TextualUiEvent(
            "user_message",
            {
                "content": "revise",
                "submission_id": "submission:1",
                "submission": {
                    "submission_id": "submission:1",
                    "status": "accepted",
                    "revision": 0,
                },
            },
        )
    )
    model.apply(
        TextualUiEvent(
            "submission_status",
            {
                "submission_id": "submission:1",
                "status": "completed",
                "revision": 2,
            },
        )
    )

    changed = model.apply(
        TextualUiEvent(
            "submission_status",
            {
                "submission_id": "submission:1",
                "status": "running",
                "revision": 1,
            },
        )
    )

    assert changed is False
    assert model.items[0].event.payload["submission"]["status"] == "completed"


def test_textual_user_turn_renders_submission_status_below_prompt():
    from io import StringIO

    output = StringIO()
    console = Console(file=output, force_terminal=False, width=80)
    renderable = _render_event(
        TextualUiEvent(
            "user_message",
            {
                "content": "revise",
                "label": "Alex",
                "style": "green",
                "submission": {
                    "status": "queued",
                    "queue_position": 2,
                    "elapsed_seconds": 1,
                },
            },
        )
    )

    console.print(renderable)

    text = output.getvalue()
    assert text.index("revise") < text.index("1s")
    assert "na fila · posição 2" in text


def test_textual_submission_status_line_shows_only_live_elapsed_time():
    import time as _time
    from io import StringIO

    output = StringIO()
    console = Console(file=output, force_terminal=False, width=80)
    renderable = renderables._build_submission_status_renderable(
        {
            "status": "running",
            "elapsed_seconds": 2,
            "received_monotonic": _time.monotonic() - 3.2,
        }
    )

    console.print(renderable)

    text = output.getvalue()
    assert "5s" in text
    assert "Executando" not in text


def test_textual_submission_status_line_uses_static_time_after_terminal():
    import time as _time
    from io import StringIO

    output = StringIO()
    console = Console(file=output, force_terminal=False, width=80)
    renderable = renderables._build_submission_status_renderable(
        {
            "status": "completed",
            "elapsed_seconds": 49,
            "received_monotonic": _time.monotonic() - 120,
        }
    )

    console.print(renderable)

    text = output.getvalue()
    assert "49s" in text
    assert "Concluída" not in text


def test_textual_submission_status_note_only_for_queue_and_failure():
    assert renderables._submission_status_note({"queue_position": 3}, "queued") == "na fila · posição 3"
    assert renderables._submission_status_note({}, "queued") == "na fila"
    assert renderables._submission_status_note({"message": "Aguardando início há mais de 5s"}, "waiting") == "Aguardando início há mais de 5s"
    assert renderables._submission_status_note({"message": "boom"}, "failed") == "falhou · boom"
    assert renderables._submission_status_note({}, "failed") == "falhou"
    assert renderables._submission_status_note({"message": "x"}, "running") == ""
    assert renderables._submission_status_note({"message": "x"}, "completed") == ""


def test_textual_submission_status_line_appends_failure_reason():
    from io import StringIO

    output = StringIO()
    console = Console(file=output, force_terminal=False, width=80)
    renderable = renderables._build_submission_status_renderable(
        {
            "status": "failed",
            "elapsed_seconds": 12,
            "message": "timeout ao iniciar agente",
        }
    )

    console.print(renderable)

    text = output.getvalue()
    assert "12s · falhou · timeout ao iniciar agente" in text


def test_textual_submission_marker_style_follows_status():
    renderables.reset_thinking_pulse()
    try:
        assert renderables._submission_marker_style(None) is None
        assert renderables._submission_marker_style({}) is None
        assert renderables._submission_marker_style({"status": "running"}) == "bold cyan"
        assert renderables._submission_marker_style({"status": "queued"}) == "bold yellow"
        assert renderables._submission_marker_style({"status": "completed"}) == "bold green"
        assert renderables._submission_marker_style({"status": "failed"}) == "bold red"
    finally:
        renderables.reset_thinking_pulse()


def test_textual_submission_marker_blinks_only_while_active():
    renderables.reset_thinking_pulse()
    try:
        renderables.advance_thinking_pulse()
        renderables.advance_thinking_pulse()
        assert renderables._submission_marker_style({"status": "running"}) == "dim cyan"
        # Estados terminais não piscam: a esfera fica sólida na cor final.
        assert renderables._submission_marker_style({"status": "completed"}) == "bold green"
        assert renderables._submission_marker_style({"status": "failed"}) == "bold red"
    finally:
        renderables.reset_thinking_pulse()


def test_textual_user_turn_sphere_uses_submission_color():
    renderables.reset_thinking_pulse()
    renderable = renderables._render_event(
        TextualUiEvent(
            "user_message",
            {
                "content": "revise",
                "label": "Alex",
                "style": "green",
                "submission": {"status": "running", "elapsed_seconds": 1},
            },
        )
    )

    def _find_sphere(node):
        if isinstance(node, renderables._GutterRow):
            if node.marker == "●":
                return node
            return _find_sphere(node.content)
        if isinstance(node, Group):
            for child in node.renderables:
                found = _find_sphere(child)
                if found is not None:
                    return found
        return None

    sphere = _find_sphere(renderable)
    assert sphere is not None
    assert sphere.marker_style == "bold cyan"  # esfera cyan enquanto executa


def test_textual_feed_lists_active_submission_turns():
    model = TextualFeedModel()
    model.apply(
        TextualUiEvent(
            "user_message",
            {
                "content": "roda",
                "submission_id": "submission:1",
                "submission": {
                    "submission_id": "submission:1",
                    "status": "running",
                    "revision": 1,
                },
            },
        )
    )

    active = model.active_submission_items()
    assert len(active) == 1
    assert active[0][0] == 0

    model.apply(
        TextualUiEvent(
            "submission_status",
            {
                "submission_id": "submission:1",
                "status": "completed",
                "revision": 2,
            },
        )
    )

    assert model.active_submission_items() == []


def test_textual_bridge_prunes_direct_input_owned_by_finished_thread():
    import threading

    bridge = TextualUiBridge()
    owner = threading.Thread(target=bridge.begin_direct_input)
    owner.start()
    owner.join(timeout=1)

    bridge.submit_input("novo prompt")

    assert bridge.direct_input_queue.empty()
    assert bridge.input_queue.get_nowait() == "novo prompt"
    assert bridge.is_direct_input_active() is False


def test_textual_bridge_injects_input_into_active_agent_stdin():
    bridge = TextualUiBridge()
    events = []

    class TextualApp:
        def handle_bridge_event(self, event):
            events.append((event.kind, event.payload))

        def call_from_thread(self, callback, event):
            callback(event)

    stdin = Mock()
    app = Mock(is_agent_running=True, active_agent_stdin=stdin, user_name="Alex")
    bridge.attach_quimera_app(app)
    bridge.attach_textual_app(TextualApp())

    bridge.submit_input("continua")

    stdin.write.assert_called_once_with("continua\n")
    stdin.flush.assert_called_once()
    assert events[0][0] == "user_message"
    assert events[0][1]["content"] == "continua"
    assert bridge.input_queue.empty()


def test_textual_bridge_falls_back_to_queue_when_no_active_stdin():
    bridge = TextualUiBridge()
    app = Mock(is_agent_running=True, active_agent_stdin=None)
    bridge.attach_quimera_app(app)

    bridge.submit_input("proxima rodada")

    assert bridge.input_queue.get_nowait() == "proxima rodada"


def test_textual_bridge_cancel_uses_chat_lifecycle_before_agent_client():
    bridge = TextualUiBridge()
    lifecycle = Mock()
    agent_client = Mock(_agent_running=True)
    app = Mock(is_agent_running=True, chat_lifecycle=lifecycle, agent_client=agent_client)
    bridge.emit = Mock()
    bridge.attach_quimera_app(app)

    bridge.cancel_or_exit()

    lifecycle.handle_local_interrupt.assert_called_once_with()
    agent_client.cancel_active_work.assert_not_called()


def test_textual_bridge_cancel_uses_scheduler_state_for_isolated_chat_runs():
    bridge = TextualUiBridge()
    lifecycle = Mock()
    runtime_state = Mock()
    runtime_state.get_chat_outstanding_count.return_value = 2
    agent_client = Mock(_agent_running=False)
    app = SimpleNamespace(
        is_agent_running=False,
        runtime_state=runtime_state,
        chat_lifecycle=lifecycle,
        agent_client=agent_client,
    )
    bridge.emit = Mock()
    bridge.attach_quimera_app(app)

    bridge.cancel_or_exit()

    lifecycle.handle_local_interrupt.assert_called_once_with()
    agent_client.cancel_active_work.assert_not_called()
    assert bridge.input_queue.empty()
    bridge.emit.assert_not_called()


def test_textual_bridge_ctrl_c_exits_only_when_chat_is_idle():
    bridge = TextualUiBridge()
    runtime_state = Mock()
    runtime_state.get_chat_outstanding_count.return_value = 0
    agent_client = Mock(_agent_running=False)
    agent_client.has_active_work.return_value = False
    app = SimpleNamespace(
        is_agent_running=False,
        runtime_state=runtime_state,
        chat_lifecycle=Mock(),
        agent_client=agent_client,
    )
    bridge.attach_quimera_app(app)

    bridge.cancel_or_exit()

    assert bridge.input_queue.get_nowait() == "/exit"


def test_textual_bridge_does_not_exit_while_openai_thread_is_still_alive():
    bridge = TextualUiBridge()
    lifecycle = Mock()
    runtime_state = Mock()
    runtime_state.get_chat_outstanding_count.return_value = 0
    agent_client = Mock(_agent_running=False)
    agent_client.has_active_work.return_value = True
    app = SimpleNamespace(
        is_agent_running=False,
        runtime_state=runtime_state,
        chat_lifecycle=lifecycle,
        agent_client=agent_client,
    )
    bridge.attach_quimera_app(app)

    bridge.cancel_or_exit()

    lifecycle.handle_local_interrupt.assert_called_once_with()
    assert bridge.input_queue.empty()


def test_connection_screen_resolves_profile_from_system_layer_contract():
    profile = SimpleNamespace(effective_connection=Mock(return_value=SimpleNamespace()))
    profile_resolver = Mock()
    profile_resolver.get.return_value = profile
    quimera_app = SimpleNamespace(
        system_layer=SimpleNamespace(profile_resolver=profile_resolver),
    )

    screen = ConnectionScreen(quimera_app, Mock(), "openai")

    assert screen.profile is profile
    profile_resolver.get.assert_called_once_with("openai")


def test_connection_screen_fields_show_scrollbar_when_content_overflows():
    import asyncio

    from textual.app import App
    from textual.containers import VerticalScroll

    async def run_test() -> None:
        profile = SimpleNamespace(effective_connection=Mock(return_value=SimpleNamespace()))
        profile_resolver = Mock()
        profile_resolver.get.return_value = profile
        quimera_app = SimpleNamespace(
            system_layer=SimpleNamespace(profile_resolver=profile_resolver),
        )
        app = App()

        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(ConnectionScreen(quimera_app, Mock(), "openai"))
            await pilot.pause()

            fields = app.screen.query_one("#connection_fields")
            assert isinstance(fields, VerticalScroll)
            assert fields.virtual_size.height > fields.container_size.height
            assert fields.max_scroll_y > 0
            assert fields.show_vertical_scrollbar is True

    asyncio.run(run_test())


def test_connection_screen_provider_is_select_with_supported_providers():
    import asyncio

    from textual.app import App
    from textual.widgets import Select

    from quimera.profiles.base import OpenAIConnection

    async def run_test() -> None:
        connection = OpenAIConnection(provider="codexcloud")
        profile = SimpleNamespace(effective_connection=Mock(return_value=connection))
        profile_resolver = Mock()
        profile_resolver.get.return_value = profile
        quimera_app = SimpleNamespace(
            system_layer=SimpleNamespace(profile_resolver=profile_resolver),
        )
        app = App()

        async with app.run_test(size=(80, 30)) as pilot:
            app.push_screen(ConnectionScreen(quimera_app, Mock(), "openai"))
            await pilot.pause()

            provider = app.screen.query_one("#conn_provider", Select)
            assert provider.value == "codexcloud"
            assert provider._options == [
                ("OpenAI compatível", "openai_compat"),
                ("Codex Cloud", "codexcloud"),
                ("Claude Cloud", "claudecloud"),
            ]

    asyncio.run(run_test())


def test_textual_input_gate_is_active_while_textual_is_mounted():
    gate = TextualInputGate(TextualUiBridge())

    assert gate.is_active() is False


def test_textual_input_gate_returns_current_line_buffer():
    bridge = TextualUiBridge()
    gate = TextualInputGate(bridge)

    bridge.set_input_value("/context show")

    assert gate.get_line_buffer() == "/context show"

    bridge.set_input_value("")

    assert gate.get_line_buffer() == ""


def test_textual_toolbar_shows_interactive_prompt_contract():
    gate = TextualInputGate(TextualUiBridge())
    gate._interactive_prompt_active = True

    assert gate._build_toolbar_text() == "Enter: confirmar  |  Ctrl+C: cancelar"


def test_textual_toolbar_shows_active_agent_contract():
    bridge = TextualUiBridge()
    gate = TextualInputGate(bridge)
    bridge.set_agent_active("claude", "🔮 Claude Sonnet")

    text = gate._build_toolbar_text()

    assert "🔮 Claude Sonnet" in text
    assert "⚙ 🔮 Claude Sonnet" in text
    assert "Enter: injetar" not in text
    assert "Ctrl+Q: sair" not in text


def test_textual_toolbar_shows_theme_with_active_agent():
    bridge = TextualUiBridge()
    gate = TextualInputGate(
        bridge,
        toolbar_context_resolver=lambda: {"theme": "panel"},
    )
    bridge.set_agent_active("claude", "🔮 Claude Sonnet")

    text = gate._build_toolbar_text()

    assert "🔮 Claude Sonnet" in text
    assert "✨ panel" in text


def test_textual_toolbar_shows_context_without_obvious_controls():
    gate = TextualInputGate(
        TextualUiBridge(),
        toolbar_context_resolver=lambda: {"responder": "🔮 Claude", "branch": "main-ui", "theme": "chat"},
    )

    text = gate._build_toolbar_text()

    assert "🔮 Claude" in text
    assert "main-ui" in text
    assert "🤖 🔮" not in text
    assert "⎇ main-ui" in text
    assert "✨ chat" in text
    assert "Enter: enviar" not in text
    assert "Ctrl+C: interromper" not in text


def test_textual_input_gate_clears_question_overlay_after_selection_timeout():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    gate = TextualInputGate(bridge)

    result = gate.read_selection_in_terminal("Escolha", ["sim", "não"], timeout=0.001)

    assert result is None
    assert [event.kind for event in emitted] == [
        "question",
        "input_active",
        "prompt",
        "input_active",
        "question_clear",
        "prompt_clear",
    ]

    gate.set_textual_mounted(True)

    assert gate.is_active() is True

    gate.set_textual_mounted(False)

    assert gate.is_active() is False


def test_textual_input_gate_marks_approval_questions_as_permission_requests():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    gate = TextualInputGate(bridge)

    result = gate.read_approval_in_terminal("Pode executar?", "Executar? ", timeout=0.001)

    assert result is None
    question_event = emitted[0]
    assert question_event.kind == "question"
    assert question_event.payload["kind"] == "approval"
    assert question_event.payload["title"] == "Permissão solicitada"
    assert question_event.payload["options"] == [
        "y/sim = aprovar",
        "n/não = negar",
        "a/todas = aprovar todas",
    ]


def test_textual_input_gate_marks_selection_questions_as_selection_requests():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    gate = TextualInputGate(bridge)

    result = gate.read_selection_in_terminal("Escolha", ["sim", "não"], timeout=0.001)

    assert result is None
    question_event = emitted[0]
    assert question_event.kind == "question"
    assert question_event.payload["kind"] == "selection"


def test_textual_input_gate_completes_command_arguments_with_spaces():
    gate = TextualInputGate(
        TextualUiBridge(),
        command_resolver=lambda: ["/context"],
        argument_resolver=lambda command, partial: ["show", "reset"] if command == "/context" else [],
    )

    assert gate.completions_for("/context s") == ["/context show"]


def test_textual_renderer_clear_screen_emits_clear_event():
    bridge = TextualUiBridge()
    bridge.emit = Mock()
    renderer = TextualRenderer(bridge)

    renderer.clear_screen()

    bridge.emit.assert_called_once()
    assert bridge.emit.call_args.args[0].kind == "clear"


def test_textual_renderer_external_window_suspends_textual_app():
    bridge = TextualUiBridge()
    events = []

    class FakeInput:
        value = "rascunho"
        cursor_position = 0

        def focus(self):
            events.append("focus")

    class FakeTextualApp:
        @contextmanager
        def suspend(self):
            events.append("suspend")
            yield
            events.append("resume")

        def query_one(self, selector):
            if selector != "#input":
                raise LookupError(selector)
            return FakeInput()

    bridge.attach_textual_app(FakeTextualApp())
    renderer = TextualRenderer(bridge)

    with renderer.external_window("external:editor", title="Editor externo"):
        events.append("editor")

    assert events == ["suspend", "editor", "resume", "focus"]


def test_textual_renderer_external_window_resets_terminal_modes():
    bridge = TextualUiBridge()
    writes = []

    class FakeStdout:
        def write(self, value):
            writes.append(value)

        def flush(self):
            writes.append("flush")

    renderer = TextualRenderer(bridge)

    with patch("quimera.ui.textual.terminal_modes.sys.__stdout__", FakeStdout()):
        with renderer.external_window("external:editor", title="Editor externo"):
            writes.append("editor")

    text = "".join(value for value in writes if value != "flush")
    assert "\x1b[?1006l" in text
    assert "\x1b[?1003l" in text
    assert "\x1b[?2004l" in text
    assert writes.count("editor") == 1


def test_textual_renderer_cycles_theme_and_tags_agent_events():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    next_theme = renderer.cycle_theme()
    renderer.show_message("claude", "olá", render_mode="plain")

    assert next_theme == renderer.theme_name
    assert emitted[0].kind == "theme_changed"
    assert emitted[1].kind == "agent_message"
    assert emitted[1].payload["theme"] == next_theme


def test_textual_renderer_exposes_legacy_visual_methods():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_banner("Quimera")
    renderer.show_approval("Pode executar?")
    renderer.show_delegation("claude", "codex", task="revisar")
    renderer.show_turn_summary(
        "claude",
        {"runtime": "cli", "tools": [{"status": "ok", "duration_ms": 20}]},
    )

    assert [event.kind for event in emitted] == ["banner", "approval", "delegation", "turn_summary"]
    assert emitted[0].compact is True
    assert emitted[-1].payload["total"] == 1
    assert emitted[-1].payload["ok_count"] == 1


def test_textual_renderer_emits_openai_turn_summary():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_turn_summary(
        "codexcloud-gpt-5-6",
        {"runtime": "openai", "tools": [{"status": "ok", "duration_ms": 20}]},
    )

    assert [event.kind for event in emitted] == ["turn_summary"]
    assert emitted[0].payload["total"] == 1
    assert emitted[0].payload["ok_count"] == 1


def test_textual_renderer_emits_structured_retry_activity():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.notify_agent_retry(
        "opencode", reason="no_response", attempt=1, limit=2,
    )

    event = emitted[-1]
    assert event.kind == "agent_activity"
    assert event.agent == "opencode"
    assert event.payload["activity"] == "retrying"
    assert event.payload["reason"] == "no_response"
    assert event.payload["message"] == "sem resposta"
    assert event.payload["attempt"] == 1
    assert event.payload["limit"] == 2


def test_textual_renderer_emits_structured_failover_activity():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.notify_agent_failover(
        "opencode",
        target="claude-opus",
        failure_reason="provider returned HTTP 503",
    )

    event = emitted[-1]
    assert event.kind == "agent_activity"
    assert event.agent == "opencode"
    assert event.payload["activity"] == "failover"
    assert event.payload["target"] == "claude-opus"
    assert event.payload["message"] == "não respondeu"
    assert event.payload["failure_reason"] == "provider returned HTTP 503"


def test_failover_reason_becomes_tooltip_on_feed_entry():
    event = TextualUiEvent(
        "agent_activity",
        {
            "activity": "failover",
            "message": "não respondeu",
            "target": "claude-opus",
            "failure_reason": "HTTP 503 provider unavailable",
        },
        agent="opencode",
    )

    renderable = _render_event(event)
    entry = _FeedEntry(renderable)

    assert "opencode" in renderable.content.plain
    assert "ⓘ" in renderable.content.plain
    assert entry.tooltip == "HTTP 503 provider unavailable"

    entry.update("slot reutilizado por outra entrada")
    assert entry.tooltip is None


def test_textual_renderer_show_warning_stays_free_text():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_warning("aviso genérico do sistema")

    event = emitted[-1]
    assert event.kind == "warning"
    assert event.payload == "aviso genérico do sistema"


def test_textual_render_event_contextualizes_agent_activity_and_tools():
    retry_event = TextualUiEvent(
        "agent_activity",
        {
            "activity": "retrying",
            "label": "OpenCode",
            "style": "magenta",
            "message": "sem resposta",
            "attempt": 1,
            "limit": 2,
        },
        agent="opencode",
    )
    tools_event = TextualUiEvent(
        "turn_summary",
        {
            "total": 3,
            "ok_count": 2,
            "err_count": 1,
            "duration": "1.2s",
            "activity_counts": {
                "inspection": 1,
                "modification": 1,
                "validation": 1,
            },
        },
        agent="opencode",
    )
    console = Console(record=True, width=120)

    console.print(_render_event(retry_event))
    console.print(_render_event(tools_event))
    output = console.export_text()

    assert "OpenCode · sem resposta · tentativa 1/2" in output
    assert "3 ferramentas · 1 falha · 1 inspeção" in output
    assert "concluída" not in output
    assert "1 inspeção · 1 alteração · 1 validação · 1.2s" in output
    assert "OpenCode · 3 ferramentas" not in output
    assert "TOOLS:" not in output
    assert "no response, retrying" not in output


def test_textual_render_event_uses_structured_execution_control():
    from datetime import datetime, timezone
    from quimera.domain.execution import (
        ExecutionControlEvent,
        ExecutionControlSource,
        ExecutionControlStatus,
    )

    console = Console(record=True, width=80)

    console.print(
        _render_event(
            TextualUiEvent(
                "execution_control",
                ExecutionControlEvent(
                    status=ExecutionControlStatus.CANCELLED,
                    source=ExecutionControlSource.USER,
                    occurred_at=datetime(2026, 7, 19, 19, 13, 31, tzinfo=timezone.utc),
                ),
            )
        )
    )

    output = console.export_text()
    assert "Execução · cancelada pelo usuário" in output
    assert "[cancelado]" not in output


def test_textual_render_event_contextualizes_reconnection_lifecycle():
    event = TextualUiEvent(
        "agent_lifecycle",
        {
            "status": "reconnecting",
            "message": "tentativa de reconexão",
            "label": "Codex",
            "style": "blue",
            "theme": "chat",
        },
        agent="codex",
    )
    console = Console(record=True, width=80)

    console.print(_render_event(event))

    # Reconexão não é terminal: o cartão vivo mostra o agente e, abaixo, o motivo.
    output = console.export_text()
    assert "●  Codex" in output
    assert "· tentativa de reconexão" in output


def test_textual_renderer_emits_delegation_chain_metadata():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_delegation(
        "claude",
        "codex",
        task="revisar",
        delegation_id="dlg-123",
        chain=["human", "claude", "codex"],
    )

    event = emitted[-1]
    assert event.kind == "delegation"
    assert event.payload["delegation_id"] == "dlg-123"
    assert event.payload["chain"] == ["human", "claude", "codex"]


def test_textual_render_event_shows_only_delegation_content():
    event = TextualUiEvent(
        "delegation",
        {
            "from_label": "Claude",
            "from_style": "cyan",
            "to_label": "Codex",
            "to_style": "blue",
            "task": "revisar",
            "delegation_id": "dlg-123",
            "chain": ["human", "claude", "codex"],
        },
    )
    console = Console(record=True, width=120)

    console.print(_render_event(event))
    output = console.export_text()

    assert "Claude → Codex" in output
    assert "revisar" in output
    assert "humano > claude > codex" not in output
    assert "dlg-123" not in output
    assert "╭" not in output


def test_textual_render_event_does_not_infer_human_delegator():
    event = TextualUiEvent(
        "delegation",
        {
            "from_label": "Codex GPT 5 6 Sol",
            "from_style": "blue",
            "to_label": "OpenCode Big Pickle",
            "to_style": "magenta",
            "task": "teste visual",
            "delegation_id": "dlg-456",
            "chain": ["codex-gpt-5-6-sol", "opencode-big-pickle"],
        },
    )
    console = Console(record=True, width=120)

    console.print(_render_event(event))
    output = console.export_text()

    assert "codex-gpt-5-6-sol > opencode-big-pickle" not in output
    assert "humano" not in output
    assert "Codex GPT 5 6 Sol" in output
    assert "OpenCode Big Pickle" in output
    assert "teste visual" in output


def test_textual_render_event_orchestrator_response_renders_as_standard_message():
    """Resposta do orquestrador usa o render padrão, sem painel de seções."""
    event = TextualUiEvent(
        "agent_message",
        {
            "content": "Análise:\nAvaliar pedido\nExecução:\ndelegate -> codex: escrever testes\nResultado:\npronto",
            "label": "Claude",
            "style": "cyan",
            "theme": "chat",
            "render_mode": "plain",
            "orchestrator": True,
        },
        agent="claude",
    )
    console = Console(record=True, width=120)

    console.print(_render_event(event))
    output = console.export_text()

    assert "[Orquestrador]" not in output
    assert "Análise:" in output
    assert "Execução:" in output
    assert "Resultado:" in output
    assert "↳" not in output
    assert "delegate -> codex: escrever testes" in output


def test_textual_render_event_limits_multiline_tool_results_by_line_count():
    event = TextualUiEvent(
        "agent_update",
        {
            "content": "executando",
            "tools": ["\n".join(f"linha {i}" for i in range(1, 13))],
            "label": "Codex",
            "style": "blue",
            "theme": "chat",
        },
        agent="codex",
    )
    console = Console(record=True, width=120)

    console.print(_render_event(event))
    output = console.export_text()

    assert "linha 9" in output
    assert "⋮ +3 linhas" in output
    assert "linha 10" not in output


def test_textual_render_event_highlights_thinking_and_styles_tools():
    tools = [
        tool_msg("stage_git_files", {"paths": ["quimera/agents/client.py", "quimera/app/agent_pool.py"]})["tool_line"],
        tool_msg("exec_command", {"cmd": "pytest"}, status="ok", duration_ms=300)["tool_line"],
        tool_msg("exec_command", {"cmd": "ruff check"}, status="error", exit_code=1)["tool_line"],
        tool_msg("get_git_status")["tool_line"],
        {"tool": "", "text": "usando quimera_get_git_status"},
    ]
    event = TextualUiEvent(
        "agent_update",
        {
            "content": "analisando o código do projeto",
            "tools": tools,
            "label": "Codex",
            "style": "blue",
            "theme": "chat",
        },
        agent="codex",
    )
    console = Console(record=True, width=200)

    console.print(_render_event(event))
    output = console.export_text()

    assert "✻ analisando o código do projeto" in output
    assert "· ⎇ git add quimera/agents/client.py quimera/app/agent_pool.py" in output
    assert "✓ ⚙ pytest · 300ms" in output
    assert "✗ ⚙ ruff check · exit 1" in output
    assert "· ⌕ git status" in output
    # Entrada legada sai crua, sem glifo de status nem de categoria.
    assert "│  usando quimera_get_git_status" in output


def test_textual_thinking_marker_pulses_and_resets_to_base_frame():
    event = TextualUiEvent(
        "agent_update",
        {"content": "analisando", "label": "Codex", "style": "blue", "theme": "chat"},
        agent="codex",
    )

    def render() -> str:
        console = Console(record=True, width=120)
        console.print(_render_event(event))
        return console.export_text()

    try:
        assert "✻ analisando" in render()
        renderables.advance_thinking_pulse()
        assert "✽ analisando" in render()
        renderables.advance_thinking_pulse()
        assert "✳ analisando" in render()
        renderables.reset_thinking_pulse()
        assert "✻ analisando" in render()
    finally:
        renderables.reset_thinking_pulse()


def test_textual_render_event_renders_lifecycle_message_as_status_not_thinking():
    event = TextualUiEvent(
        "agent_lifecycle",
        {
            "message": "iniciando execução",
            "status": "started",
            "label": "Codex",
            "style": "blue",
            "theme": "chat",
        },
        agent="codex",
    )
    console = Console(record=True, width=120)

    console.print(_render_event(event))
    output = console.export_text()

    assert "· iniciando execução" in output
    assert "✻" not in output


def test_textual_render_event_aligns_gutter_and_draws_vertical_guide():
    event = TextualUiEvent(
        "agent_update",
        {
            "content": "analisando o projeto",
            "tools": ["✓ $ pytest", "⚒ stage_git_files arquivos\nquimera/app.py\nquimera/cli.py"],
            "label": "Codex",
            "style": "blue",
            "theme": "chat",
        },
        agent="codex",
    )
    console = Console(record=True, width=120)

    console.print(_render_event(event))
    lines = [line for line in console.export_text().splitlines() if line.strip()]

    header, body = lines[0], lines[1:]
    assert header.startswith("●")
    assert body, "bloco transitório deveria ter linhas de corpo"
    # Guia vertical alinhada sob o ● do header; na fronteira entre pensamento
    # e tools o separador brota da própria guia como um nó ├.
    assert all(line.startswith(("│", "├")) for line in body)
    # Ícones de pensamento e tools caem na mesma coluna do label do header.
    label_col = header.index("Codex")
    assert lines[1].index("✻") == label_col
    # Ramo de seção nasce na coluna da guia, contínuo com o │ das demais linhas.
    assert lines[2].startswith(renderables._LIVE_SECTION_BRANCH)
    assert lines[3].index("✓") == label_col
    assert lines[4].index("⚒") == label_col
    # Continuações de preview ficam indentadas dentro da coluna de conteúdo.
    assert lines[5].index("quimera/app.py") == label_col + 2


def test_textual_live_guide_covers_wrapped_and_blank_continuation_lines():
    # O vazio na coluna do gutter: conteúdo que ocupa várias linhas visuais
    # (thinking multi-parágrafo, wrap, corpo de tool) deve manter a guia │
    # em toda continuação — inclusive na linha em branco entre parágrafos.
    event = TextualUiEvent(
        "agent_update",
        {
            "content": (
                "**Plano** de diagnóstico do loader com detalhe suficiente "
                "para dobrar a linha no terminal estreito.\n\n"
                "Segundo parágrafo após a linha em branco."
            ),
            "tools": [
                "⚒ write_file loader.mjs\nimport { register } from 'node:module';\n\nregister(hooks);"
            ],
            "label": "Codex",
            "style": "blue",
            "theme": "chat",
        },
        agent="codex",
    )
    console = Console(record=True, width=60)

    console.print(_render_event(event))
    rendered = [line.rstrip() for line in console.export_text().splitlines()]
    while rendered and not rendered[-1]:
        rendered.pop()

    header, body = rendered[0], rendered[1:]
    assert header.startswith("●")
    assert len(body) > 4, "cenário deveria produzir corpo multi-linha"
    # Nenhuma linha do corpo fica órfã: toda continuação carrega a guia.
    assert all(line.startswith(("│", "├")) for line in body), body
    # A linha em branco entre parágrafos exibe apenas a guia (era o vazio).
    assert "│" in body, body


def test_textual_render_event_routes_rotation_notice_as_status_line():
    event = TextualUiEvent(
        "system",
        "[rotação] congelada para claude — todo input não-prefixado irá para este agente.",
    )
    console = Console(record=True, width=120)

    console.print(_render_event(event))
    output = console.export_text()

    assert "rotação · congelada para claude" in output
    assert not output.startswith("[rotação]")


def test_textual_render_event_folds_long_tool_lines_without_ellipsis():
    long_args = "[" + ", ".join(f'"arquivo_{i}.py"' for i in range(20)) + "]"
    event = TextualUiEvent(
        "agent_update",
        {
            "content": "",
            "tools": [f"⚒ stage_git_files {long_args}"],
            "label": "Codex",
            "style": "blue",
            "theme": "chat",
        },
        agent="codex",
    )
    console = Console(record=True, width=80)

    console.print(_render_event(event))
    output = console.export_text()

    assert "arquivo_19.py" in output
    assert "…" not in output


def test_textual_feed_merges_generic_tool_line_into_rich_preview():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] lendo", agent="opencode"))
    rich = tool_msg("read_file", {"path": "a.py"}, tool_call_id="exec-1")
    model.apply(TextualUiEvent("tool_preview", rich, agent="opencode"))
    model.apply(TextualUiEvent("tool_preview", tool_msg("quimera_read_file", tool_call_id="toolu_1"), agent="opencode"))

    [entry] = model.items[0].event.payload["tools"]
    assert entry["text"] == "⌕ ler a.py"
    by_id = model._tool_call_line_by_agent["opencode"]
    assert by_id["exec-1"] is by_id["toolu_1"]

    # O fim pelo id do CLI conclui a mesma linha.
    model.apply(TextualUiEvent(
        "tool_preview",
        tool_msg("quimera_read_file", status="ok", tool_call_id="toolu_1", duration_ms=12),
        agent="opencode",
    ))
    assert tool_texts(model.items[0].event.payload["tools"]) == ["✓ ⌕ ler a.py · 12ms"]


def test_textual_feed_upgrades_generic_tool_line_with_rich_preview():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] lendo", agent="opencode"))
    model.apply(TextualUiEvent("tool_preview", tool_msg("quimera_read_file", tool_call_id="toolu_1"), agent="opencode"))
    model.apply(TextualUiEvent(
        "tool_preview",
        tool_msg("read_file", {"path": "a.py"}, tool_call_id="exec-1"),
        agent="opencode",
    ))

    assert tool_texts(model.items[0].event.payload["tools"]) == ["⌕ ler a.py"]
    by_id = model._tool_call_line_by_agent["opencode"]
    assert by_id["exec-1"] is by_id["toolu_1"]

    # Segundo fim da mesma chamada (pelo outro id) é ignorado.
    model.apply(TextualUiEvent(
        "tool_preview",
        tool_msg("read_file", {"path": "a.py"}, status="ok", tool_call_id="exec-1", duration_ms=5),
        agent="opencode",
    ))
    model.apply(TextualUiEvent(
        "tool_preview",
        tool_msg("quimera_read_file", status="error", tool_call_id="toolu_1", duration_ms=9, tail="boom"),
        agent="opencode",
    ))
    assert tool_texts(model.items[0].event.payload["tools"]) == ["✓ ⌕ ler a.py · 5ms"]


def test_textual_feed_keeps_distinct_rich_calls_of_same_tool():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", "[thinking] lendo", agent="codex"))
    model.apply(TextualUiEvent("tool_preview", tool_msg("read_file", {"path": "a.py"}, tool_call_id="r1"), agent="codex"))
    model.apply(TextualUiEvent("tool_preview", tool_msg("read_file", {"path": "b.py"}, tool_call_id="r2"), agent="codex"))

    assert tool_texts(model.items[0].event.payload["tools"]) == ["⌕ ler a.py", "⌕ ler b.py"]


def test_textual_feed_replaces_delegate_preview_with_delegation_card():
    model = TextualFeedModel()
    task = "Delegação simples recebida e concluída."

    model.apply(TextualUiEvent("agent_update", "[thinking] delegando", agent="codex"))
    model.apply(
        TextualUiEvent(
            "tool_preview",
            {
                "content": f"⚒ delegate_task opencode-big-pickle verifier {task} False",
                "tool_call_id": "call-1",
            },
            agent="codex",
        )
    )
    model.apply(
        TextualUiEvent(
            "delegation",
            {
                "from_agent": "codex",
                "from_label": "Codex",
                "to_label": "OpenCode Big Pickle",
                "task": task,
                "delegation_id": "dlg-123",
                "tool_call_id": "call-1",
            },
        )
    )

    assert "tools" not in model.items[0].event.payload
    assert model.items[1].event.kind == "delegation"


def _delegation_event(delegation_id="dlg-1", task="revisar patch"):
    """Cria evento de delegação equivalente ao emitido pelo renderer Textual."""
    return TextualUiEvent(
        "delegation",
        {
            "from_label": "Codex",
            "to_label": "Sonnet",
            "task": task,
            "delegation_id": delegation_id,
            "chain": ["codex", "sonnet"],
        },
    )


def test_textual_feed_delegation_is_transient_artifact():
    model = TextualFeedModel()

    model.apply(_delegation_event())

    assert [item.event.kind for item in model.items] == ["delegation"]
    assert model.items[0].transient is True


def test_textual_feed_delegated_feed_stays_below_its_delegation():
    model = TextualFeedModel()
    delegated = {"label": "Sonnet", "run_id": "run-b", "delegation_id": "dlg-1"}

    model.apply(TextualUiEvent("agent_update", {"label": "Codex", "content": "delegando"}, agent="codex"))
    model.apply(_delegation_event())
    model.apply(TextualUiEvent("agent_update", {"label": "Qwen", "content": "outro turno"}, agent="qwen"))
    model.apply(TextualUiEvent("agent_update", {**delegated, "content": "gerando..."}, agent="sonnet"))
    model.apply(TextualUiEvent("agent_update", {**delegated, "content": "lendo arquivos"}, agent="sonnet"))

    kinds = [item.event.kind for item in model.items]
    agents = [item.event.agent for item in model.items]
    assert kinds[1] == "delegation"
    assert agents[2] == "sonnet"
    assert agents[3] == "qwen"


def test_textual_feed_removes_delegation_group_on_visual_reset():
    model = TextualFeedModel()
    delegated = {"label": "Sonnet", "run_id": "run-b", "delegation_id": "dlg-1"}

    model.apply(_delegation_event())
    model.apply(TextualUiEvent("agent_update", {**delegated, "content": "gerando..."}, agent="sonnet"))
    model.apply(TextualUiEvent("agent_update", {**delegated, "content": "trabalhando"}, agent="sonnet"))
    changed = model.apply(TextualUiEvent("visual_reset", delegated, agent="sonnet"))

    assert changed is True
    assert model.items == []
    assert model.has_transients is False


def test_textual_feed_delegated_final_message_is_not_persisted():
    model = TextualFeedModel()
    delegated = {"label": "Sonnet", "run_id": "run-b", "delegation_id": "dlg-1"}

    model.apply(TextualUiEvent("user_message", {"content": "faz isso", "label": ">>>"}))
    model.apply(_delegation_event())
    model.apply(TextualUiEvent("agent_update", {**delegated, "content": "gerando..."}, agent="sonnet"))
    model.apply(TextualUiEvent("turn_summary", {"total": 1, "ok_count": 1, "duration": "1.0s"}, agent="sonnet"))
    model.apply(TextualUiEvent("agent_message", {**delegated, "content": "feito"}, agent="sonnet"))

    assert [item.event.kind for item in model.items] == ["user_message"]
    assert not model._pending_turn_summary_by_agent


def test_textual_feed_removes_delegation_group_on_final_lifecycle():
    model = TextualFeedModel()
    delegated = {"label": "Sonnet", "run_id": "run-b", "delegation_id": "dlg-1"}

    model.apply(_delegation_event())
    model.apply(TextualUiEvent("agent_update", {**delegated, "content": "gerando..."}, agent="sonnet"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            {**delegated, **_agent_lifecycle_payload("concluído", status=AgentLifecycleStatus.COMPLETED)},
            agent="sonnet",
        )
    )

    assert model.items == []


def test_textual_feed_keeps_regular_agent_message_persistent():
    model = TextualFeedModel()

    model.apply(TextualUiEvent("agent_update", {"label": "Codex", "content": "gerando..."}, agent="codex"))
    model.apply(TextualUiEvent("agent_message", {"label": "Codex", "content": "resposta"}, agent="codex"))

    assert [item.event.kind for item in model.items] == ["agent_message"]
    assert model.items[0].transient is False


def test_textual_renderer_formats_agent_error_metadata():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_error("raw", agent="claude", error_kind="agent_invalid_output")

    assert emitted[-1].kind == "error"
    assert emitted[-1].agent == "claude"
    assert "não retornou saída válida" in emitted[-1].payload


def test_textual_feed_visual_reset_clears_only_transients():
    model = TextualFeedModel()
    model.apply(TextualUiEvent("plain", "persistente"))
    model.apply(TextualUiEvent("agent_update", "rodando", agent="claude"))

    assert model.apply(TextualUiEvent("visual_reset")) is True

    assert [item.event.kind for item in model.items] == ["plain"]


def test_textual_render_event_varies_agent_theme_shape():
    
    panel_event = TextualUiEvent(
        "agent_message",
        {"content": "olá", "label": "Claude", "style": "cyan", "theme": "panel", "render_mode": "plain"},
        agent="claude",
    )
    chat_event = TextualUiEvent(
        "agent_message",
        {"content": "olá", "label": "Claude", "style": "cyan", "theme": "chat", "render_mode": "plain"},
        agent="claude",
    )

    assert isinstance(_render_event(panel_event), Group)
    assert isinstance(_render_event(chat_event), Group)


def test_textual_agent_lifecycle_renders_in_chat_theme_not_panel():
    from rich.panel import Panel

    event = TextualUiEvent(
        "agent_lifecycle",
        {"message": "[dim]conectando qwen3.5-32k...[/dim]", "label": "Qwen", "style": "cyan", "theme": "chat"},
        agent="qwen3-5-9b",
    )

    rendered = _render_event(event)

    assert rendered is not None
    assert not isinstance(rendered, Panel)
    assert "[dim]" not in str(rendered)
    assert "[/dim]" not in str(rendered)


def test_textual_approval_event_renders_as_compact_line_not_panel():
    from rich.panel import Panel

    event = TextualUiEvent(
        "approval",
        "\nAprovar create_git_commit :: risco: write\norigem: opencode-big-pickle\nmessage: fix something",
    )

    rendered = _render_event(event)

    assert rendered is not None
    assert not isinstance(rendered, Panel)
    console = Console(record=True, width=120)
    console.print(rendered)
    output = console.export_text()
    assert "⚠" in output
    assert "create_git_commit :: risco: write" in output
    assert "opencode-big-pickle" in output


def test_textual_renderer_interactive_windows_emit_semantic_overlay_events():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    with renderer.approval_window(owner="claude", metadata={"question": "Executar shell?"}):
        pass
    with renderer.input_window(owner="codex"):
        pass
    with renderer.selection_window(owner="opencode"):
        pass

    assert [event.kind for event in emitted] == ["window_open", "window_clear"]
    assert emitted[0].payload["kind"] == "approval"
    assert emitted[0].payload["title"] == "Permissão solicitada"
    assert emitted[0].payload["question"] == "Executar shell?"
    assert "y/sim = aprovar" in emitted[0].payload["options"]
    assert _build_window_overlay_payload(emitted[0].payload) == {
        "question": "Executar shell?",
        "options": [
            "y/sim = aprovar",
            "n/não = negar",
            "a/todas = aprovar todas",
        ],
        "title": "Permissão solicitada",
        "kind": "approval",
        "owner": "claude",
    }


def test_textual_renderer_interactive_input_window_with_question_emits_overlay_events():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    with renderer.input_window(owner="codex", metadata={"question": "Informe o comando"}):
        pass

    assert [event.kind for event in emitted] == ["window_open", "window_clear"]
    assert emitted[0].payload["kind"] == "input"
    assert emitted[0].payload["question"] == "Informe o comando"


def test_textual_renderer_selection_window_preserves_question_and_options():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    with renderer.selection_window(
        owner="opencode",
        metadata={"question": "Escolha uma opção", "options": ["sim", "não"]},
    ):
        pass

    assert [event.kind for event in emitted] == ["window_open", "window_clear"]
    assert emitted[0].payload["kind"] == "selection"
    assert emitted[0].payload["question"] == "Escolha uma opção"
    assert emitted[0].payload["options"] == ["sim", "não"]
    assert _build_window_overlay_payload(emitted[0].payload)["options"] == ["sim", "não"]


def test_textual_approval_overlay_renders_title_question_and_options():
    renderable = _build_question_overlay(
        {
            "kind": "approval",
            "title": "Permissão solicitada",
            "question": "Executar comando via shell?",
            "options": [
                "y/sim = aprovar",
                "n/não = negar",
            ],
        }
    )
    console = Console(width=80, record=True, force_terminal=False)

    console.print(renderable)
    output = console.export_text()

    assert "Permissão solicitada" in output
    assert "Executar comando via shell?" in output
    assert "y/sim = aprovar" in output
    assert "n/não = negar" in output


def test_textual_selection_overlay_renders_numbered_options():
    renderable = _build_question_overlay(
        {
            "kind": "selection",
            "title": "Seleção solicitada",
            "question": "Escolha uma opção",
            "options": ["sim", "não"],
        }
    )
    console = Console(width=80, record=True, force_terminal=False)

    console.print(renderable)
    output = console.export_text()

    assert "Seleção solicitada" in output
    assert "Escolha uma opção" in output
    assert "1. sim" in output
    assert "2. não" in output


def test_textual_clear_question_overlay_widget_hides_approval_overlay():
    class FakeOverlay:
        display = True

        def __init__(self):
            self.value = "conteúdo anterior"

        def update(self, value):
            self.value = value

    overlay = FakeOverlay()

    _clear_question_overlay_widget(overlay)

    assert overlay.value == ""
    assert overlay.display is False


def test_textual_renderer_interactive_window_routes_answers_away_from_active_agent():
    bridge = TextualUiBridge()
    renderer = TextualRenderer(bridge)

    class FakeStdin:
        def __init__(self):
            self.writes = []

        def write(self, value):
            self.writes.append(value)

        def flush(self):
            self.writes.append("flush")

    stdin = FakeStdin()
    bridge.attach_quimera_app(
        SimpleNamespace(is_agent_running=True, active_agent_stdin=stdin)
    )

    with renderer.approval_window(owner="claude"):
        bridge.submit_input("a")

    assert bridge.direct_input_queue.get_nowait() == "a"
    assert stdin.writes == []


def test_textual_feed_ignores_interactive_window_events():
    model = TextualFeedModel()

    assert model.apply(TextualUiEvent("window_open", {"kind": "approval"})) is False
    assert model.apply(TextualUiEvent("window_clear", {"kind": "approval"})) is False
    assert model.items == []


def test_textual_feed_ignores_theme_changed_events():
    model = TextualFeedModel()

    assert model.apply(TextualUiEvent("theme_changed", {"theme": "panel"})) is False
    assert model.items == []


def test_textual_bridge_routes_exit_to_app_even_when_agent_is_active():
    from types import SimpleNamespace

    class FakeStdin:
        def __init__(self):
            self.writes = []

        def write(self, value):
            self.writes.append(value)

        def flush(self):
            self.writes.append("flush")

    stdin = FakeStdin()
    bridge = TextualUiBridge()
    bridge.attach_quimera_app(
        SimpleNamespace(is_agent_running=True, active_agent_stdin=stdin)
    )

    bridge.submit_input("/exit ")

    assert bridge.input_queue.get_nowait() == "/exit"
    assert stdin.writes == []


def test_textual_bridge_echoes_regular_user_message_to_feed():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    bridge.attach_quimera_app(SimpleNamespace(user_name="Alex"))

    bridge.submit_input("oi agente")

    assert bridge.input_queue.get_nowait() == "oi agente"
    assert emitted[-1].kind == "user_message"
    assert emitted[-1].payload["content"] == "oi agente"
    assert emitted[-1].payload["label"] == "Alex"


def test_textual_renderer_routes_connection_config_to_modal_event():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    assert renderer.open_connection_config("openai", advanced=True) is True

    assert emitted[-1].kind == "open_connection_config"
    assert emitted[-1].agent == "openai"
    assert emitted[-1].payload == {"agent": "openai", "advanced": True}


def test_textual_bridge_does_not_echo_slash_command_as_user_message():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append

    bridge.submit_input("/agents")

    assert bridge.input_queue.get_nowait() == "/agents"
    assert emitted == []


def test_textual_bridge_echoes_debate_topic_but_not_control_commands():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    bridge.attach_quimera_app(SimpleNamespace(user_name="Alex"))

    bridge.submit_input('/debate --mode workflow "planejar entrega"')
    assert emitted[-1].kind == "user_message"
    assert emitted[-1].payload["content"] == "planejar entrega"

    emitted.clear()
    bridge.submit_input("/debate status")
    assert emitted == []


def test_textual_bridge_echoes_agent_prefixed_prompt_without_prefix():
    bridge = TextualUiBridge()
    emitted = []

    def capture(event):
        assert bridge.input_queue.empty()
        emitted.append(event)

    bridge.emit = capture
    profile = SimpleNamespace(
        prefix="/opencode-big-pickle",
        aliases=["o/opencode-big-pickle"],
    )
    bridge.attach_quimera_app(
        SimpleNamespace(
            user_name="Alex",
            get_active_agent_profiles=lambda: [profile],
        )
    )

    bridge.submit_input("/opencode-big-pickle comitar")

    assert bridge.input_queue.get_nowait() == "/opencode-big-pickle comitar"
    assert len(emitted) == 1
    assert emitted[0].kind == "user_message"
    assert emitted[0].payload["content"] == "comitar"
    assert emitted[0].payload["label"] == "Alex"


@pytest.mark.parametrize("text", ["s/claude-opus", "o/claude-opus", "r/", "r/ argumento", "  s/claude-opus  "])
def test_textual_bridge_hides_routing_commands_from_feed(text):
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    app = Mock(is_agent_running=False, active_agent_stdin=None, user_name="Alex")
    bridge.attach_quimera_app(app)

    bridge.submit_input(text)

    queued = bridge.input_queue.get_nowait()
    assert queued == text
    # Sem mensagem para o agente não há submissão: a linha de sistema do
    # congelamento é o único rastro no feed.
    assert not hasattr(queued, "submission_id")
    assert emitted == []
    app.chat_lifecycle.register_submission.assert_not_called()


@pytest.mark.parametrize("prefix", ["s/", "o/"])
def test_textual_bridge_echoes_only_the_message_after_routing_target(prefix):
    bridge = TextualUiBridge()
    emitted = []

    def capture(event):
        assert bridge.input_queue.empty()
        emitted.append(event)

    bridge.emit = capture
    app = Mock(is_agent_running=False, active_agent_stdin=None, user_name="Alex")
    bridge.attach_quimera_app(app)

    bridge.submit_input(f"{prefix}claude-opus  revise o módulo ")

    queued = bridge.input_queue.get_nowait()
    assert queued == f"{prefix}claude-opus  revise o módulo "
    assert len(emitted) == 1
    assert emitted[0].kind == "user_message"
    assert emitted[0].payload["content"] == "revise o módulo"
    assert emitted[0].payload["submission_id"] == queued.submission_id
    app.chat_lifecycle.register_submission.assert_called_once_with(
        queued.submission_id,
        "revise o módulo",
    )


def test_textual_bridge_keeps_bare_routing_prefix_as_plain_message():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    bridge.attach_quimera_app(SimpleNamespace(user_name="Alex"))

    bridge.submit_input("s/")

    assert bridge.input_queue.get_nowait() == "s/"
    assert emitted[-1].kind == "user_message"
    assert emitted[-1].payload["content"] == "s/"


def test_textual_user_message_renders_as_chat_turn():
    rendered = _render_event(TextualUiEvent("user_message", {"content": "oi", "label": "Alex"}))

    # O espaçamento entre mensagens é uniforme via CSS (.feed-entry), então o
    # turno do usuário não recebe Padding especial próprio.
    assert not isinstance(rendered, Padding)
    console = Console(width=60, record=True)
    console.print(rendered)
    output = console.export_text()
    # O prompt do usuário fica na mesma linha do nome: `● Alex: oi`.
    first_line = output.splitlines()[0]
    assert "Alex: oi" in first_line
    assert "●" in first_line


def test_textual_feed_entries_have_uniform_spacing():
    from quimera.ui.textual.styles import TEXTUAL_APP_CSS

    entry_css = TEXTUAL_APP_CSS.split(".feed-entry {", 1)[1].split("}", 1)[0]

    assert "margin-bottom: 1;" in entry_css


def test_textual_feed_compact_entries_have_no_spacing():
    from quimera.ui.textual.styles import TEXTUAL_APP_CSS

    compact_css = TEXTUAL_APP_CSS.split(".feed-entry.-compact {", 1)[1].split("}", 1)[0]

    assert "margin-bottom: 0;" in compact_css


def test_textual_only_boot_events_are_compact():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_banner("Quimera")
    renderer.show_boot_message("Projeto: /tmp/projeto")
    renderer.show_system_neutral("mensagem neutra durante o chat")
    renderer.show_system("mensagem de sistema durante o chat")
    renderer.show_plain("mensagem simples durante o chat")

    assert [event.compact for event in emitted] == [True, True, False, False, False]


def test_textual_restored_and_live_messages_share_normal_spacing():
    model = TextualFeedModel()
    assert model.hydrate_from_history(
        [
            {"role": "user", "content": "mensagem antiga"},
            {"role": "claude", "content": "resposta antiga"},
        ]
    )
    model.apply(TextualUiEvent("user_message", {"content": "mensagem nova"}))
    model.apply(
        TextualUiEvent(
            "agent_message",
            {"content": "resposta nova", "label": "Claude"},
            agent="claude",
        )
    )

    assert all(item.event.compact is False for item in model.items)


def test_textual_unified_feed_applies_compact_class_per_entry():
    import asyncio

    from textual.app import App, ComposeResult

    class FeedApp(App):
        def compose(self) -> ComposeResult:
            yield _UnifiedFeed(id="feed")

    async def run_test() -> None:
        app = FeedApp()
        async with app.run_test(size=(60, 16)) as pilot:
            feed = app.query_one("#feed", _UnifiedFeed)
            feed.sync_entries(
                [
                    (1, False, "Projeto: /tmp/projeto", True),
                    (2, False, "resposta de agente", False),
                ]
            )
            await pilot.pause()

            slots = list(feed.children)
            assert slots[0].has_class("-compact")
            assert not slots[1].has_class("-compact")

            # Reuso do slot por outro tipo de entrada atualiza a classe.
            feed.sync_entries(
                [
                    (3, False, "resposta de agente", False),
                    (4, False, "MCP interno iniciado", True),
                ]
            )
            await pilot.pause()

            assert list(feed.children) == slots
            assert not slots[0].has_class("-compact")
            assert slots[1].has_class("-compact")

    asyncio.run(run_test())


def test_textual_feed_reserves_at_least_ten_lines_for_agent_output():
    from quimera.ui.textual.styles import TEXTUAL_APP_CSS

    css = TEXTUAL_APP_CSS

    assert "#main" in css
    assert "min-height: 14;" in css
    assert "#feed" in css
    assert "min-height: 10;" in css
    assert "#question_overlay" in css
    assert "max-height: 12;" in css
    assert "overflow-y: auto;" in css
    assert "#input_bar" in css
    assert "max-height: 3;" in css


def test_textual_feed_uses_single_scrollable_area_without_transient_overlay():
    from quimera.ui.textual.styles import TEXTUAL_APP_CSS

    assert "#feed_transient" not in TEXTUAL_APP_CSS
    assert ".feed-entry" in TEXTUAL_APP_CSS


def test_textual_unified_feed_replaces_parallel_runs_in_their_original_slots():
    import asyncio

    from textual.app import App, ComposeResult

    class FeedApp(App):
        def compose(self) -> ComposeResult:
            yield _UnifiedFeed(id="feed")

    async def run_test() -> None:
        app = FeedApp()
        async with app.run_test(size=(60, 16)) as pilot:
            feed = app.query_one("#feed", _UnifiedFeed)
            feed.sync_entries(
                [
                    (1, True, "agente A executando", False),
                    (2, True, "agente B executando", False),
                ]
            )
            await pilot.pause()
            original_slots = list(feed.children)

            feed.sync_entries(
                [
                    (3, False, "resposta final A", False),
                    (4, True, "agente B usando ferramenta", False),
                ]
            )
            await pilot.pause()

            assert list(feed.children) == original_slots
            assert str(original_slots[0].render()) == "resposta final A"
            assert str(original_slots[1].render()) == "agente B usando ferramenta"

            feed.sync_entries(
                [
                    (3, False, "resposta final A", False),
                    (5, False, "resposta final B", False),
                ]
            )
            await pilot.pause()

            assert list(feed.children) == original_slots
            assert [str(slot.render()) for slot in original_slots] == [
                "resposta final A",
                "resposta final B",
            ]

    asyncio.run(run_test())


def test_textual_unified_feed_handles_middle_removal_empty_sync_and_resync():
    import asyncio

    from textual.app import App, ComposeResult

    class FeedApp(App):
        def compose(self) -> ComposeResult:
            yield _UnifiedFeed(id="feed")

    async def run_test() -> None:
        app = FeedApp()
        async with app.run_test(size=(60, 16)) as pilot:
            feed = app.query_one("#feed", _UnifiedFeed)
            feed.sync_entries(
                [
                    (1, False, "mensagem A", False),
                    (2, True, "agente B executando", False),
                    (3, False, "mensagem C", False),
                ]
            )
            await pilot.pause()

            feed.sync_entries(
                [(1, False, "mensagem A", False), (3, False, "mensagem C", False)]
            )
            await pilot.pause()

            assert [str(slot.render()) for slot in feed.children] == [
                "mensagem A",
                "mensagem C",
            ]

            feed.sync_entries([])
            await pilot.pause()

            assert list(feed.children) == []
            assert feed._entry_widgets == []
            assert feed._entry_tokens == []

            feed.sync_entries([(4, True, "novo agente executando", False)])
            await pilot.pause()

            assert [str(slot.render()) for slot in feed.children] == [
                "novo agente executando",
            ]

    asyncio.run(run_test())


def test_textual_unified_feed_updates_single_matching_slot_only():
    import asyncio

    from textual.app import App, ComposeResult

    class FeedApp(App):
        def compose(self) -> ComposeResult:
            yield _UnifiedFeed(id="feed")

    async def run_test() -> None:
        app = FeedApp()
        async with app.run_test(size=(60, 16)) as pilot:
            feed = app.query_one("#feed", _UnifiedFeed)
            feed.sync_entries(
                [(1, True, "executando", False), (2, False, "fixo", False)]
            )
            await pilot.pause()

            assert feed.update_entry(0, 1, "pulso atualizado") is True
            assert feed.update_entry(1, 99, "nao deve entrar") is False
            assert feed.update_entry(3, 1, "nao deve entrar") is False

            assert [str(slot.render()) for slot in feed.children] == [
                "pulso atualizado",
                "fixo",
            ]

    asyncio.run(run_test())


def test_textual_unified_feed_anchors_to_bottom_on_mount():
    import asyncio

    from textual.app import App, ComposeResult

    class FeedApp(App):
        def compose(self) -> ComposeResult:
            yield _UnifiedFeed(id="feed")

    async def run_test() -> None:
        app = FeedApp()
        async with app.run_test(size=(60, 8)) as pilot:
            feed = app.query_one("#feed", _UnifiedFeed)
            # Ancorado desde o mount: o compositor mantém o scroll colado ao
            # fim mesmo quando o conteúdo muda de altura entre frames.
            assert feed.is_anchored

            feed.sync_entries(
                [(index, False, f"mensagem {index}", False) for index in range(40)]
            )
            await pilot.pause()
            assert feed.scroll_y == feed.max_scroll_y > 0

            # Rolar para cima libera a âncora; o feed para de seguir o fim.
            feed.scroll_home(animate=False)
            feed.sync_entries(
                [(index, False, f"mensagem {index}", False) for index in range(50)]
            )
            await pilot.pause()
            assert feed.scroll_y < feed.max_scroll_y

    asyncio.run(run_test())


def test_textual_unified_feed_click_on_pruned_slot_does_not_crash():
    import asyncio

    from textual import events
    from textual.app import App, ComposeResult

    class FeedApp(App):
        def compose(self) -> ComposeResult:
            yield _UnifiedFeed(id="feed")

    async def run_test() -> None:
        app = FeedApp()
        async with app.run_test(size=(80, 24)) as pilot:
            feed = app.query_one("#feed", _UnifiedFeed)
            feed.sync_entries(
                [(index, False, f"entrada {index}", False) for index in range(1, 5)]
            )
            await pilot.pause()

            victim = list(feed.children)[-1]
            region = victim.region
            assert victim.allow_select is True

            # Encolher o feed dispara remove_children(); o prune desanexa o slot
            # antes do reflow, deixando o compositor com uma região defasada.
            feed.sync_entries(
                [(index, False, f"entrada {index}", False) for index in range(1, 3)]
            )
            for _ in range(50):
                if not victim.is_attached:
                    break
                await asyncio.sleep(0)

            assert victim.is_attached is False
            assert app.screen._compositor.get_widget_and_offset_at(
                region.x + 1, region.y
            )[0] is victim
            assert victim.allow_select is False

            # Sem a guarda o Textual acessaria `widget.parent.region` e quebraria
            # com AttributeError ao iniciar a seleção.
            app.screen._forward_event(
                events.MouseDown(
                    None,
                    x=region.x + 1,
                    y=region.y,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                )
            )
            assert app.screen._select_state is None

    asyncio.run(run_test())


def test_toolbar_coordinator_formats_agent_names_with_profile_icons():
    from types import SimpleNamespace

    from quimera.app.agent_pool import AgentPool
    from quimera.app.runtime_state import AppRuntimeState
    from quimera.app.toolbar import ToolbarManager
    from quimera.app.toolbar_coordinator import ToolbarCoordinator

    runtime_state = AppRuntimeState()
    coordinator = ToolbarCoordinator(
        toolbar_manager=ToolbarManager(threads=2),
        agent_pool=AgentPool(["claude"]),
        get_agent_profile=lambda name: SimpleNamespace(name=name, icon="🔮") if name == "claude" else None,
        workspace=SimpleNamespace(cwd=".", branch="main-ui"),
        get_history=lambda: [],
        storage=SimpleNamespace(session_id="s1"),
        bug_store=None,
        get_session_started_at=lambda: None,
        renderer=SimpleNamespace(theme_name="chat"),
        config=None,
        runtime_state=runtime_state,
        input_gate=None,
        get_execution_mode=lambda: SimpleNamespace(name="default"),
        threads=2,
    )
    coordinator.set_parallel_toolbar_state(active_agents=["claude"])

    context = coordinator.build_input_toolbar_context()

    assert context["responder"] == "🔮 Claude"
    assert context["active_agents"] == "🔮 Claude"


def test_textual_toolbar_info_bar_uses_distinct_background():
    from quimera.ui.textual.styles import TEXTUAL_APP_CSS

    css = TEXTUAL_APP_CSS

    assert "#toolbar" in css
    assert "background: #1a1a1a;" in css


def test_textual_toolbar_renderable_uses_main_tui_chip_styles():
    from rich.cells import cell_len
    from rich.text import Text

    gate = TextualInputGate(
        TextualUiBridge(),
        toolbar_context_resolver=lambda: {
            "responder": "🔮 Claude",
            "model": "sonnet",
            "branch": "main-ui",
            "turns": "13",
            "theme": "chat",
            "session": "sessao-2026-07-07-192854",
        },
    )

    renderable = gate._build_toolbar_renderable(max_width=72)

    assert isinstance(renderable, Text)
    plain = renderable.plain
    assert cell_len(plain) <= 72
    assert "🔮 Claude" in plain
    assert "sonnet" in plain
    assert "⎇ main-ui" in plain
    assert "↺ 13" in plain
    assert "✨ chat" in plain
    assert "🔗 " in plain
    assert "sessao-" in plain
    assert "…" in plain


def test_textual_slot_counter_opens_chat_runs_menu_on_click():
    gate = TextualInputGate(
        TextualUiBridge(),
        toolbar_context_resolver=lambda: {
            "responder": "🔮 Claude",
            "parallel": "2/3",
        },
    )

    renderable = gate._build_toolbar_renderable(max_width=80)
    clickable = [
        span
        for span in renderable.spans
        if getattr(span.style, "meta", {}).get("@click")
        == "app.open_chat_runs()"
    ]

    assert len(clickable) == 1
    assert "⚡ 2/3" in renderable.plain[
        clickable[0].start : clickable[0].end
    ]


def test_textual_app_f7_opens_and_closes_chat_runs_menu():
    """F7 é o atalho do menu dos slots; dentro do modal, F7 e Esc fecham.

    F8 não serve: o input já o usa para colar o clipboard e, focado, vence a app.
    """
    from quimera.ui.textual.app import QuimeraTextualApp

    app_bindings = {
        (b.key if hasattr(b, "key") else b[0]): (b.action if hasattr(b, "action") else b[1])
        for b in QuimeraTextualApp.BINDINGS
    }
    assert app_bindings["f7"] == "open_chat_runs"
    assert "f8" not in app_bindings
    assert app_bindings["f9"] == "open_mcp"
    assert app_bindings["f10"] == "open_config"

    screen_bindings = {
        (b.key if hasattr(b, "key") else b[0]): (b.action if hasattr(b, "action") else b[1])
        for b in ChatRunsScreen.BINDINGS
    }
    assert screen_bindings["f7"] == "close"
    assert screen_bindings["escape"] == "close"
    assert screen_bindings["s"] == "stop_selected"


def test_chat_runs_screen_stops_only_selected_row():
    from quimera.app.chat_lifecycle import ChatExecutionSnapshot, ChatStopResult
    from textual.app import App
    from textual.widgets import DataTable

    executions = [
        ChatExecutionSnapshot(
            number=1,
            submission_id="submission:one",
            agent="claude",
            prompt="primeiro pedido",
            status="running",
            queue_position=None,
            elapsed_seconds=12,
        ),
        ChatExecutionSnapshot(
            number=2,
            submission_id="submission:two",
            agent="codex",
            prompt="segundo pedido",
            status="running",
            queue_position=None,
            elapsed_seconds=4,
        ),
    ]
    stopped = []

    def stop_submission(submission_id):
        stopped.append(submission_id)
        executions[:] = [
            item for item in executions if item.submission_id != submission_id
        ]
        return ChatStopResult(True, "Execução parada.", submission_id)

    quimera_app = SimpleNamespace(
        threads=3,
        runtime_state=SimpleNamespace(
            get_chat_inflight_count=lambda: len(executions),
            get_chat_pending_count=lambda: 0,
        ),
        chat_lifecycle=SimpleNamespace(
            list_chat_executions=lambda: list(executions),
            stop_chat_submission=stop_submission,
        ),
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(110, 28)) as pilot:
            app.push_screen(ChatRunsScreen(quimera_app, app))
            await pilot.pause()
            screen = app.screen
            table = screen.query_one("#chat_runs_table", DataTable)
            assert table.row_count == 2

            table.move_cursor(row=1, animate=False)
            await pilot.pause()
            await pilot.click("#chat_runs_stop")
            await pilot.pause()

            assert stopped == ["submission:two"]
            assert table.row_count == 1
            assert table.get_row_at(0)[1] == "claude"

            await pilot.click("#chat_runs_close")
            await pilot.pause()
            assert not isinstance(app.screen, ChatRunsScreen)

    asyncio.run(run_test())


def test_chat_runs_screen_refresh_keeps_horizontal_scroll():
    """O refresh periódico atualiza as células no lugar.

    ``DataTable.clear()`` zera ``scroll_x``: reconstruir a tabela a cada tick
    devolvia a visão ao início assim que o usuário rolava para a direita.
    """
    from quimera.app.chat_lifecycle import ChatExecutionSnapshot
    from textual.app import App
    from textual.widgets import DataTable

    clock = [100.0]
    started = [(1, "submission:one", "claude", 88.0), (2, "submission:two", "codex", 96.0)]
    long_prompt = " ".join(["pedido comprido"] * 10)

    def list_executions():
        return [
            ChatExecutionSnapshot(
                number=number,
                submission_id=submission_id,
                agent=agent,
                prompt=long_prompt,
                status="running",
                queue_position=None,
                elapsed_seconds=clock[0] - began,
            )
            for number, submission_id, agent, began in started
        ]

    quimera_app = SimpleNamespace(
        threads=3,
        runtime_state=SimpleNamespace(
            get_chat_inflight_count=lambda: len(started),
            get_chat_pending_count=lambda: 0,
        ),
        chat_lifecycle=SimpleNamespace(
            list_chat_executions=list_executions,
            stop_chat_submission=lambda submission_id: None,
        ),
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(110, 28)) as pilot:
            app.push_screen(ChatRunsScreen(quimera_app, app))
            await pilot.pause()
            screen = app.screen
            table = screen.query_one("#chat_runs_table", DataTable)
            assert table.row_count == 2
            assert table.get_row_at(1)[3] == "00:04"

            table.move_cursor(row=1, animate=False)
            await pilot.press("end")
            await pilot.pause()
            scrolled = table.scroll_x
            assert scrolled > 0

            clock[0] += 61
            await pilot.pause(1.2)  # pelo menos dois ticks do refresh de 0,5 s
            assert table.scroll_x == scrolled
            assert table.get_row_at(1)[3] == "01:05"
            assert table.cursor_row == 1
            assert screen._selected_submission_id == "submission:two"

            del started[0]  # a primeira termina: a seleção segue a chave, não o índice
            await pilot.pause(0.7)
            assert table.row_count == 1
            assert table.get_row_at(0)[0] == "#2"
            assert table.cursor_row == 0
            assert screen._selected_submission_id == "submission:two"
            assert table.scroll_x == scrolled

    asyncio.run(run_test())


def test_textual_toolbar_uses_full_session_when_width_allows():
    gate = TextualInputGate(
        TextualUiBridge(),
        toolbar_context_resolver=lambda: {
            "responder": "🔮 Claude",
            "model": "sonnet",
            "branch": "main-ui",
            "turns": "13",
            "theme": "chat",
            "session": "sessao-2026-07-07-192854",
        },
    )

    plain = gate._build_toolbar_renderable(max_width=120).plain

    assert "🔗 sessao-2026-07-07-192854" in plain


def test_external_textual_window_does_not_reset_after_successful_driver_resume():
    
    events = []

    class FakeDriver:
        can_suspend = True

        def suspend_application_mode(self):
            events.append("driver_suspend")

        def resume_application_mode(self):
            events.append("driver_resume")

    class FakeTextualApp:
        _driver = FakeDriver()

        def call_from_thread(self, callback):
            callback()

        def _suspend_signal(self):
            events.append("suspend_signal")

        def _resume_signal(self):
            events.append("resume_signal")

        def refresh(self, layout=False):
            events.append(f"refresh:{layout}")

        def query_one(self, selector):
            raise LookupError(selector)

    with patch("quimera.ui.textual.terminal_modes._restore_terminal_modes", lambda: events.append("reset")):
        with _external_textual_window(FakeTextualApp()):
            events.append("editor")

    assert events == [
        "suspend_signal",
        "driver_suspend",
        "reset",
        "editor",
        "reset",
        "driver_resume",
        "resume_signal",
        "refresh:True",
    ]


def test_external_textual_window_swaps_stopped_writer_to_avoid_deadlock():
    """Repaints do loop durante o editor não podem travar no writer parado.

    Ao suspender, o writer real do Textual é parado (fila limitada). Se o loop
    continuar emitindo frames, as escritas encheriam a fila e ``put`` bloquearia
    o event loop, impedindo a retomada. O driver deve ficar com um sink
    não-bloqueante durante o processo externo.
    """

    class StoppedWriter:
        """Simula o WriterThread já parado: bloqueia após poucos writes."""

        def __init__(self):
            self.capacity = 3
            self.count = 0

        def write(self, data):
            self.count += 1
            if self.count > self.capacity:
                raise AssertionError("write bloquearia: fila do writer parado cheia")

        def flush(self):
            return None

    class FakeDriver:
        can_suspend = True

        def __init__(self):
            self._writer_thread = StoppedWriter()

        def suspend_application_mode(self):
            # O writer real é parado aqui (fila limitada permanece).
            self._writer_thread.count = self._writer_thread.capacity

        def resume_application_mode(self):
            # start_application_mode() cria um writer novo.
            self._writer_thread = StoppedWriter()

    driver = FakeDriver()

    class FakeTextualApp:
        _driver = driver

        def call_from_thread(self, callback):
            callback()

        def _suspend_signal(self):
            pass

        def _resume_signal(self):
            pass

        def refresh(self, layout=False):
            pass

        def query_one(self, selector):
            raise LookupError(selector)

    with patch("quimera.ui.textual.terminal_modes._restore_terminal_modes", lambda: None):
        with _external_textual_window(FakeTextualApp()):
            # Muito mais escritas do que a capacidade do writer parado: sem o
            # sink de descarte, a 4ª escrita levantaria AssertionError.
            for _ in range(50):
                driver._writer_thread.write("frame")

    # Após a retomada o driver volta a ter um writer real (não o sink).
    assert isinstance(driver._writer_thread, StoppedWriter)


def test_textual_bridge_routes_inline_prompt_answers_to_input_queue_even_with_active_agent():
    bridge = TextualUiBridge()

    class FakeStdin:
        def __init__(self):
            self.writes = []

        def write(self, value):
            self.writes.append(value)

        def flush(self):
            self.writes.append("flush")

    stdin = FakeStdin()
    bridge.attach_quimera_app(
        SimpleNamespace(
            is_agent_running=True,
            active_agent_stdin=stdin,
        )
    )

    bridge.begin_direct_input()
    try:
        bridge.submit_input("cli")
    finally:
        bridge.end_direct_input()

    assert bridge.direct_input_queue.get_nowait() == "cli"
    assert stdin.writes == []


def test_textual_bridge_question_event_routes_approval_answer_to_queue_even_with_active_agent():
    bridge = TextualUiBridge()

    class FakeStdin:
        def __init__(self):
            self.writes = []

        def write(self, value):
            self.writes.append(value)

        def flush(self):
            self.writes.append("flush")

    stdin = FakeStdin()
    bridge.attach_quimera_app(
        SimpleNamespace(
            is_agent_running=True,
            active_agent_stdin=stdin,
        )
    )

    bridge.begin_direct_input()
    bridge.emit(TextualUiEvent("question", {"kind": "approval", "question": "Aprovar?"}))
    bridge.submit_input("y")

    assert bridge.direct_input_queue.get_nowait() == "y"
    assert stdin.writes == []

    bridge.end_direct_input()
    assert bridge.is_direct_input_active() is False


def test_textual_bridge_prompt_clear_does_not_disarm_visible_approval():
    bridge = TextualUiBridge()

    class FakeStdin:
        def __init__(self):
            self.writes = []

        def write(self, value):
            self.writes.append(value)

        def flush(self):
            self.writes.append("flush")

    stdin = FakeStdin()
    bridge.attach_quimera_app(
        SimpleNamespace(
            is_agent_running=True,
            active_agent_stdin=stdin,
        )
    )

    bridge.begin_direct_input()
    bridge.emit(TextualUiEvent("question", {"kind": "approval", "question": "Aprovar?"}))
    bridge.emit(TextualUiEvent("prompt_clear"))
    bridge.submit_input("y")

    assert bridge.direct_input_queue.get_nowait() == "y"
    assert stdin.writes == []

    bridge.end_direct_input()
    assert bridge.is_direct_input_active() is False


def test_textual_bridge_pending_input_routes_approval_answer_to_queue_even_with_active_agent():
    bridge = TextualUiBridge()

    class FakeStdin:
        def __init__(self):
            self.writes = []

        def write(self, value):
            self.writes.append(value)

        def flush(self):
            self.writes.append("flush")

    stdin = FakeStdin()
    bridge.attach_quimera_app(
        SimpleNamespace(
            is_agent_running=True,
            active_agent_stdin=stdin,
        )
    )

    bridge.begin_direct_input()
    bridge.emit(TextualUiEvent("pending_input", {"kind": "approval", "question": "Aprovar?"}, agent="local"))
    bridge.submit_input("y")

    assert bridge.direct_input_queue.get_nowait() == "y"
    assert stdin.writes == []

    bridge.end_direct_input()
    assert bridge.is_direct_input_active() is False


def test_textual_bridge_approval_answer_cannot_be_consumed_by_normal_input_queue():
    bridge = TextualUiBridge()

    bridge.begin_direct_input()
    bridge.emit(TextualUiEvent("question", {"kind": "approval", "question": "Aprovar?"}))
    bridge.submit_input("a")

    assert bridge.input_queue.empty()
    assert bridge.direct_input_queue.get_nowait() == "a"
    bridge.end_direct_input()


def test_textual_input_gate_marks_inline_connection_prompts_as_direct_input():
    bridge = TextualUiBridge()
    gate = TextualInputGate(bridge)
    emitted = []
    bridge.emit = emitted.append

    assert bridge.is_direct_input_active() is False

    bridge.input_queue.put("cmd")
    result = gate("Tipo de conexão")

    assert result == "cmd"
    assert bridge.is_direct_input_active() is False
    assert [event.kind for event in emitted].count("prompt") == 1
    assert emitted[-1].kind == "prompt_clear"


def test_textual_input_gate_clear_interactive_prompt_state_resets_toolbar_mode():
    bridge = TextualUiBridge()
    gate = TextualInputGate(bridge)

    gate._interactive_prompt_active = True
    assert gate._build_toolbar_text() == "Enter: confirmar  |  Ctrl+C: cancelar"

    gate.clear_interactive_prompt_state()

    assert gate._build_toolbar_text() == ""


def test_textual_input_gate_arms_direct_input_before_approval_question_event():
    bridge = TextualUiBridge()
    gate = TextualInputGate(bridge)
    direct_state_at_question = []
    emitted = []

    def capture(event):
        emitted.append(event)
        if event.kind == "question":
            direct_state_at_question.append(bridge.is_direct_input_active())

    bridge.emit = capture
    bridge.direct_input_queue.put("y")

    result = gate.read_approval_in_terminal("Aprovar shell?", "Executar? ")

    assert result == "y"
    assert direct_state_at_question == [True]
    assert bridge.is_direct_input_active() is False
    assert [event.kind for event in emitted][-2:] == ["question_clear", "prompt_clear"]


def test_textual_direct_input_submission_clears_approval_overlay_before_queueing_answer():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append

    bridge.begin_direct_input()
    try:
        bridge.submit_input("a")
    finally:
        bridge.end_direct_input()

    assert emitted[-1].kind == "question_clear"
    assert bridge.direct_input_queue.get_nowait() == "a"


def test_textual_input_window_without_question_does_not_leave_visual_overlay_active():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    with renderer.input_window(owner="claude"):
        pass

    assert emitted == []
    assert bridge.is_direct_input_active() is False


def test_textual_renderer_flush_drains_bridge_events_for_tool_previews():
    bridge = TextualUiBridge()
    calls = []

    class FakeTextualApp:
        def handle_bridge_event(self, event):
            calls.append(event.kind)

        def flush_bridge_events(self):
            for event in bridge.drain_pending_events():
                self.handle_bridge_event(event)
            calls.append("flush")

        def call_from_thread(self, callback, *args):
            callback(*args)

    bridge.attach_textual_app(FakeTextualApp())
    bridge._textual_thread_id = -1
    renderer = TextualRenderer(bridge)

    renderer.show_system_neutral("tool: list_files")
    assert renderer.flush_quick() is True
    renderer.flush()

    assert calls == ["muted", "flush", "flush"]


def test_textual_renderer_emits_pending_input_card_event():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.set_agent_pending_input("claude", "approval", "Executar comando?\npytest")

    assert emitted[-1].kind == "pending_input"
    assert emitted[-1].agent == "claude"
    assert emitted[-1].payload["kind"] == "approval"
    assert emitted[-1].payload["question"] == "Executar comando?\npytest"


def test_textual_feed_treats_pending_input_as_transient_agent_state():
    model = TextualFeedModel()
    pending = TextualUiEvent(
        "pending_input",
        {"label": "Claude", "kind": "input", "question": "Responder?"},
        agent="claude",
    )
    final = TextualUiEvent("agent_message", {"content": "feito", "label": "Claude"}, agent="claude")

    assert model.apply(pending) is True
    assert model.items[-1].transient is True
    assert model.apply(final) is True

    assert len(model.items) == 1
    assert model.items[0].event is final


def _answer_update(content, **extra):
    payload = {"label": "Claude", "content": content, "answer": True, **extra}
    return TextualUiEvent("agent_update", payload, agent="claude")


def _pending_question(**extra):
    payload = {"label": "Claude", "kind": "input", "question": "Qual banco?", **extra}
    return TextualUiEvent("pending_input", payload, agent="claude")


def test_textual_feed_keeps_partial_answer_when_agent_asks_user():
    model = TextualFeedModel()
    model.apply(_answer_update("Achei dois bancos: dev e prod."))

    assert model.apply(_pending_question()) is True

    kept, card = model.items
    assert kept.transient is False
    assert kept.event.kind == "agent_message"
    assert kept.event.payload["content"] == "Achei dois bancos: dev e prod."
    assert kept.event.payload["label"] == "Claude"
    assert card.transient is True
    assert card.event.kind == "pending_input"


def test_textual_renderer_partial_answer_survives_pending_input_card():
    """Sequência real do renderer quando o agente chama ask_user no meio do turno."""
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)
    renderer.begin_agent_run("claude", run_id="agentrun:1")

    renderer.update_agent_transient("claude", "Achei dois bancos.", answer=True)
    renderer.set_agent_pending_input("claude", "input", "Qual banco?")

    model = TextualFeedModel()
    for event in emitted:
        model.apply(event)
    kept, card = model.items
    assert (kept.transient, kept.event.kind) == (False, "agent_message")
    assert kept.event.payload["content"] == "Achei dois bancos."
    assert (card.transient, card.event.kind) == (True, "pending_input")


def test_textual_feed_replaces_thinking_with_question_card():
    model = TextualFeedModel()
    model.apply(TextualUiEvent("agent_update", {"label": "Claude", "content": "pensando"}, agent="claude"))

    model.apply(_pending_question())

    assert [item.event.kind for item in model.items] == ["pending_input"]


def test_textual_feed_shows_only_new_answer_text_after_question():
    model = TextualFeedModel()
    model.apply(_answer_update("Achei dois bancos."))
    model.apply(_pending_question())
    model.apply(TextualUiEvent("visual_reset", {}, agent="claude"))

    # A resposta parcial é cumulativa: o trecho já fixado no feed não volta.
    assert model.apply(_answer_update("Achei dois bancos.\n\nUsando prod.")) is True
    assert model.items[-1].transient is True
    assert model.items[-1].event.payload["content"] == "Usando prod."
    assert model.apply(_answer_update("Achei dois bancos.")) is False

    model.apply(_pending_question(question="Confirmar migração?"))

    contents = [item.event.payload.get("content") for item in model.items if not item.transient]
    assert contents == ["Achei dois bancos.", "Usando prod."]


def test_textual_feed_final_repeating_kept_answer_replaces_it():
    model = TextualFeedModel()
    scoped = {"run_id": "agentrun:1"}
    model.apply(_answer_update("Achei dois bancos.", **scoped))
    model.apply(_pending_question(**scoped))
    model.apply(TextualUiEvent("visual_reset", scoped, agent="claude"))
    model.apply(_answer_update("Achei dois bancos.\n\nUsando prod.", **scoped))

    # A final sai sem run_id e repete o trecho já fixado: ele não fica duplicado.
    final = TextualUiEvent(
        "agent_message",
        {"label": "Claude", "content": "Achei dois bancos.\n\nUsando prod."},
        agent="claude",
    )
    model.apply(final)

    assert [item.event for item in model.items] == [final]


def test_textual_feed_final_with_only_new_text_keeps_the_kept_answer():
    model = TextualFeedModel()
    model.apply(_answer_update("Achei dois bancos."))
    model.apply(_pending_question())
    model.apply(TextualUiEvent("visual_reset", {}, agent="claude"))

    model.apply(TextualUiEvent("agent_message", {"label": "Claude", "content": "Usando prod."}, agent="claude"))

    contents = [item.event.payload["content"] for item in model.items]
    assert contents == ["Achei dois bancos.", "Usando prod."]


def test_textual_feed_forgets_kept_answer_when_turn_ends():
    model = TextualFeedModel()
    model.apply(_answer_update("Achei dois bancos."))
    model.apply(_pending_question())
    model.apply(TextualUiEvent("visual_reset", {}, agent="claude"))
    model.apply(TextualUiEvent("agent_message", {"label": "Claude", "content": "Pronto."}, agent="claude"))

    model.apply(_answer_update("Achei dois bancos de novo."))

    assert model.items[-1].event.payload["content"] == "Achei dois bancos de novo."


def test_textual_normal_chat_input_goes_to_main_input_queue():
    bridge = TextualUiBridge()
    gate = TextualInputGate(bridge)
    emitted = []
    bridge.emit = emitted.append

    assert not bridge.is_direct_input_active()

    bridge.input_queue.put("mensagem normal")
    result = gate("mensagem...")

    assert result == "mensagem normal"
    assert bridge.direct_input_queue.empty()
    assert bridge.input_queue.empty()


def test_textual_modal_question_input_goes_to_direct_input_queue():
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append

    bridge.begin_direct_input()
    bridge.direct_input_queue.put("resposta modal")
    result = bridge.direct_input_queue.get(timeout=1)

    assert result == "resposta modal"
    assert bridge.input_queue.empty()
    bridge.end_direct_input()


def test_textual_approval_answer_does_not_enter_main_input_queue():
    bridge = TextualUiBridge()

    bridge.begin_direct_input()
    bridge.emit(TextualUiEvent("question", {"kind": "approval", "question": "Aprovar?"}))
    bridge.submit_input("y")

    assert bridge.input_queue.empty()
    assert bridge.direct_input_queue.get_nowait() == "y"
    bridge.end_direct_input()


def test_textual_chat_prompt_active_does_not_steal_normal_input():
    bridge = TextualUiBridge()
    gate = TextualInputGate(bridge)
    emitted = []
    bridge.emit = emitted.append

    assert not bridge.is_direct_input_active()

    bridge.input_queue.put("comando para agente")
    result = gate("mensagem...")

    assert result == "comando para agente"
    assert bridge.direct_input_queue.empty()
    assert bridge.input_queue.empty()
    assert not bridge.is_direct_input_active()


def test_tui_theme_store_round_trips_and_recovers_corrupt_file(tmp_path):
    path = tmp_path / "state" / "ui.json"
    store = TuiThemeStore(path)

    assert store.theme is None

    store.set_theme("nord")
    assert store.theme == "nord"
    assert TuiThemeStore(path).theme == "nord"

    path.write_text("{corrompido", encoding="utf-8")
    store.set_theme("gruvbox")
    assert TuiThemeStore(path).theme == "gruvbox"


def _capture_quimera_textual_app(quimera_app, bridge):
    """Constrói o QuimeraTextualApp real sem entrar no loop do terminal."""
    captured = []
    with patch("textual.app.App.run", lambda self, *args, **kwargs: captured.append(self)):
        run_textual_quimera_app(quimera_app, bridge)
    return captured[0]


def _fake_quimera_app(**attributes) -> SimpleNamespace:
    """Fake mínimo cujo loop principal bloqueia até o fim do teste.

    O worker do Textual encerra a UI quando `quimera_app.run()` retorna, então
    um `run` que retorna de imediato mataria o message pump do App no meio do
    teste (push_screen nunca montaria as telas).
    """
    return SimpleNamespace(
        renderer=None,
        input_gate=None,
        run=threading.Event().wait,
        **attributes,
    )


def test_textual_app_restores_and_persists_tui_theme_per_workspace(tmp_path):
    ui_state = tmp_path / "state" / "ui.json"
    ui_state.parent.mkdir(parents=True)
    ui_state.write_text('{"theme": "nord"}\n', encoding="utf-8")
    quimera_app = _fake_quimera_app(workspace=SimpleNamespace(ui_state_file=ui_state))
    app = _capture_quimera_textual_app(quimera_app, TextualUiBridge())

    async def run_test() -> None:
        async with app.run_test(size=(90, 24)) as pilot:
            await pilot.pause()
            assert app.theme == "nord"

            app.theme = "gruvbox"
            await pilot.pause()

            data = json.loads(ui_state.read_text(encoding="utf-8"))
            assert data["theme"] == "gruvbox"

    asyncio.run(run_test())


def test_textual_app_ignores_stale_persisted_theme_and_runs_without_workspace(tmp_path):
    ui_state = tmp_path / "ui.json"
    ui_state.write_text('{"theme": "tema-removido"}\n', encoding="utf-8")
    quimera_app = _fake_quimera_app(workspace=SimpleNamespace(ui_state_file=ui_state))
    app = _capture_quimera_textual_app(quimera_app, TextualUiBridge())

    minimal_app = _capture_quimera_textual_app(_fake_quimera_app(), TextualUiBridge())

    async def run_test() -> None:
        async with app.run_test(size=(90, 24)) as pilot:
            await pilot.pause()
            assert app.theme == "textual-dark"

        async with minimal_app.run_test(size=(90, 24)) as pilot:
            await pilot.pause()
            minimal_app.theme = "nord"
            await pilot.pause()
            assert minimal_app.theme == "nord"

    asyncio.run(run_test())


def test_command_palette_renders_framed_search_and_list(tmp_path):
    quimera_app = _fake_quimera_app(
        workspace=SimpleNamespace(ui_state_file=tmp_path / "ui.json"),
    )
    app = _capture_quimera_textual_app(quimera_app, TextualUiBridge())

    async def run_test() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            app.action_command_palette()
            await pilot.pause()

            palette = app.screen
            assert type(palette).__name__ == "CommandPalette"
            widgets: dict[str, object] = {}
            for _ in range(40):
                widgets = {
                    (widget.id or type(widget).__name__): widget
                    for widget in palette.walk_children()
                }
                command_list = widgets.get("CommandList")
                if command_list is not None and command_list.region.width > 0:
                    break
                await pilot.pause(0.05)
            search = widgets["--input"]
            command_list = widgets["CommandList"]
            assert 0 < search.region.width <= 80
            assert search.region.x > 0
            assert search.styles.border_top[0] == "round"
            assert command_list.styles.border_top[0] == "round"
            assert command_list.region.x == search.region.x
            assert command_list.region.width == search.region.width

    asyncio.run(run_test())


def test_config_screen_applies_agent_timeouts_to_config_and_live_client(tmp_path):
    """O modal persiste e aplica os limites de idle e execução total."""
    from quimera.config import ConfigManager

    config = ConfigManager(tmp_path / "config.json")
    live_client = SimpleNamespace(idle_timeout=1, max_execution_seconds=2)
    quimera_app = SimpleNamespace(
        config=config,
        threads=1,
        agent_client=live_client,
        idle_timeout_seconds=1,
        prompt_builder=None,
        renderer=None,
    )
    parent_app = Mock()
    parent_app.query_one.return_value = Mock()
    screen = ConfigScreen(quimera_app, parent_app)
    values = {
        "#cfg_user_name": "Alex",
        "#cfg_history_window": "12",
        "#cfg_auto_summarize": "30",
        "#cfg_idle_timeout": "180",
        "#cfg_max_agent_execution": "2",
        "#cfg_workspace_policy": "developer",
        "#cfg_sandbox": "off",
        "#cfg_visibility": "full",
        "#cfg_threads": "2",
        "#cfg_theme": config.theme,
        "#cfg_density": config.density,
    }

    def query_field(selector, _widget_type=None):
        return SimpleNamespace(value=values[selector])

    with (
        patch.object(screen, "query_one", side_effect=query_field),
        patch.object(screen, "dismiss") as dismiss,
    ):
        screen.action_save()

    assert config.idle_timeout_seconds == 180
    assert config.max_agent_execution_hours == 2
    assert config.max_agent_execution_seconds == 7200
    assert live_client.idle_timeout == 180
    assert live_client.max_execution_seconds == 7200
    assert quimera_app.idle_timeout_seconds == 180
    dismiss.assert_called_once_with()


def test_config_screen_applies_sandbox_through_live_facade(tmp_path):
    """O modal usa o setter validado da sessão para ativar o sandbox."""
    from quimera.config import ConfigManager

    config = ConfigManager(tmp_path / "config.json")
    sandbox_setter = Mock(return_value=True)
    quimera_app = SimpleNamespace(
        config=config,
        threads=1,
        agent_client=None,
        idle_timeout_seconds=1,
        prompt_builder=None,
        renderer=None,
        get_sandbox_enabled=Mock(return_value=False),
        set_sandbox_enabled=sandbox_setter,
    )
    parent_app = Mock()
    parent_app.query_one.return_value = Mock()
    screen = ConfigScreen(quimera_app, parent_app)
    values = {
        "#cfg_user_name": "Alex",
        "#cfg_history_window": "12",
        "#cfg_auto_summarize": "30",
        "#cfg_idle_timeout": "180",
        "#cfg_max_agent_execution": "2",
        "#cfg_workspace_policy": "developer",
        "#cfg_sandbox": "on",
        "#cfg_visibility": "full",
        "#cfg_threads": "1",
        "#cfg_theme": config.theme,
        "#cfg_density": config.density,
    }

    with patch.object(
        screen,
        "query_one",
        side_effect=lambda selector, _widget_type=None: SimpleNamespace(
            value=values[selector]
        ),
    ), patch.object(screen, "dismiss"):
        screen.action_save()

    sandbox_setter.assert_called_once_with(True)


def test_config_screen_keeps_open_when_sandbox_activation_fails(tmp_path):
    from quimera.config import ConfigManager

    config = ConfigManager(tmp_path / "config.json")
    quimera_app = SimpleNamespace(
        config=config,
        threads=1,
        get_sandbox_enabled=Mock(return_value=False),
        set_sandbox_enabled=Mock(side_effect=RuntimeError("bwrap inoperante")),
    )
    parent_app = Mock()
    screen = ConfigScreen(quimera_app, parent_app)
    values = {
        "#cfg_user_name": "Alex",
        "#cfg_history_window": "12",
        "#cfg_auto_summarize": "30",
        "#cfg_idle_timeout": "180",
        "#cfg_max_agent_execution": "2",
        "#cfg_workspace_policy": "strict",
        "#cfg_sandbox": "on",
        "#cfg_visibility": "summary",
        "#cfg_threads": "1",
        "#cfg_theme": config.theme,
        "#cfg_density": config.density,
    }

    with patch.object(
        screen,
        "query_one",
        side_effect=lambda selector, _widget_type=None: SimpleNamespace(
            value=values[selector]
        ),
    ), patch.object(screen, "dismiss") as dismiss:
        screen.action_save()

    dismiss.assert_not_called()
    parent_app.notify.assert_called_once_with("bwrap inoperante", severity="error")


def test_config_screen_shows_total_agent_timeout_field(tmp_path):
    """O limite total aparece no modal com o valor persistido."""
    from textual.app import App
    from textual.widgets import Input

    from quimera.config import ConfigManager

    config = ConfigManager(tmp_path / "config.json")
    config.set_max_agent_execution_seconds(5400)
    quimera_app = SimpleNamespace(config=config)
    app = App()

    async def run_test() -> None:
        async with app.run_test(size=(80, 30)) as pilot:
            app.push_screen(ConfigScreen(quimera_app, app))
            await pilot.pause()

            field = app.screen.query_one("#cfg_max_agent_execution", Input)
            assert field.value == "1.5"

    asyncio.run(run_test())


def test_config_screen_accepts_decimal_hours_with_comma(tmp_path):
    """O campo em horas aceita decimal com vírgula e converte para segundos."""
    from quimera.config import ConfigManager

    config = ConfigManager(tmp_path / "config.json")
    live_client = SimpleNamespace(idle_timeout=1, max_execution_seconds=2)
    quimera_app = SimpleNamespace(
        config=config,
        threads=1,
        agent_client=live_client,
        idle_timeout_seconds=1,
        prompt_builder=None,
        renderer=None,
        get_sandbox_enabled=lambda: False,
    )
    parent_app = Mock()
    parent_app.query_one.return_value = Mock()
    screen = ConfigScreen(quimera_app, parent_app)
    values = {
        "#cfg_user_name": "Alex",
        "#cfg_history_window": "12",
        "#cfg_auto_summarize": "30",
        "#cfg_idle_timeout": "180",
        "#cfg_max_agent_execution": "1,5",
        "#cfg_workspace_policy": "developer",
        "#cfg_sandbox": "off",
        "#cfg_visibility": "full",
        "#cfg_threads": "1",
        "#cfg_theme": config.theme,
        "#cfg_density": config.density,
    }

    with patch.object(
        screen,
        "query_one",
        side_effect=lambda selector, _widget_type=None: SimpleNamespace(value=values[selector]),
    ), patch.object(screen, "dismiss"):
        screen.action_save()

    assert config.max_agent_execution_hours == 1.5
    assert config.max_agent_execution_seconds == 5400
    assert live_client.max_execution_seconds == 5400

def test_config_screen_rejects_over_ceiling_and_does_not_save(tmp_path):
    """Acima do teto mostra erro com teto e não salva."""
    from quimera.config import ConfigManager, MAX_AGENT_EXECUTION_HOURS

    config = ConfigManager(tmp_path / "config.json")
    config.set_max_agent_execution_hours(2)
    quimera_app = SimpleNamespace(
        config=config,
        threads=1,
        agent_client=None,
        idle_timeout_seconds=1,
        prompt_builder=None,
        renderer=None,
        get_sandbox_enabled=lambda: False,
    )
    parent_app = Mock()
    parent_app.query_one.return_value = Mock()
    screen = ConfigScreen(quimera_app, parent_app)
    values = {
        "#cfg_user_name": "Alex",
        "#cfg_history_window": "12",
        "#cfg_auto_summarize": "30",
        "#cfg_idle_timeout": "180",
        "#cfg_max_agent_execution": "999",
        "#cfg_workspace_policy": "developer",
        "#cfg_sandbox": "off",
        "#cfg_visibility": "full",
        "#cfg_threads": "1",
        "#cfg_theme": config.theme,
        "#cfg_density": config.density,
    }

    with patch.object(
        screen,
        "query_one",
        side_effect=lambda selector, _widget_type=None: SimpleNamespace(value=values[selector]),
    ), patch.object(screen, "dismiss") as dismiss:
        screen.action_save()

    dismiss.assert_not_called()
    # não salvou o valor inválido
    assert ConfigManager(tmp_path / "config.json").max_agent_execution_hours == 2
    parent_app.notify.assert_called_once()
    msg = parent_app.notify.call_args.args[0]
    assert str(MAX_AGENT_EXECUTION_HOURS) in msg
    assert "máximo" in msg.lower()



def test_config_screen_keeps_close_and_actions_outside_scrollable_fields(tmp_path):
    """Cabeçalho e rodapé ficam fixos enquanto só os campos usam rolagem."""
    from textual.app import App
    from textual.widgets import Button

    from quimera.config import ConfigManager

    config = ConfigManager(tmp_path / "config.json")
    quimera_app = SimpleNamespace(config=config)
    app = App()

    async def run_test() -> None:
        async with app.run_test(size=(80, 30)) as pilot:
            app.push_screen(ConfigScreen(quimera_app, app))
            await pilot.pause()

            screen = app.screen
            dialog = screen.query_one("#config_dialog")
            fields = screen.query_one("#config_fields")
            footer = screen.query_one("#config_footer")
            close_button = screen.query_one("#config_close", Button)

            assert str(close_button.label) == "×"
            assert fields.region.bottom < footer.region.y
            assert footer.region.bottom == dialog.content_region.bottom
            assert fields.virtual_size.height > fields.container_size.height

            footer_region = footer.region
            fields.scroll_end(animate=False)
            await pilot.pause()
            assert footer.region == footer_region

            await pilot.resize_terminal(70, 18)
            await pilot.pause()
            assert fields.region.height >= 3
            assert fields.region.bottom < footer.region.y
            assert footer.region.bottom == dialog.content_region.bottom
            assert footer.region.bottom <= app.size.height

            await pilot.click("#config_close")
            await pilot.pause()
            assert not isinstance(app.screen, ConfigScreen)

    asyncio.run(run_test())


def test_textual_feed_boot_status_replaces_block_in_place():
    model = TextualFeedModel()
    assert model.apply(TextualUiEvent("muted", "Projeto: /tmp/projeto", compact=True))
    first = TextualUiEvent(
        "boot_status",
        {"key": "mcp", "lines": [{"status": "busy", "text": "MCP client 'x': conectando…"}]},
        compact=True,
    )
    assert model.apply(first)
    assert model.hydrate_from_history([{"role": "claude", "content": "resposta antiga"}])

    second = TextualUiEvent(
        "boot_status",
        {"key": "mcp", "lines": [{"status": "ok", "text": "MCP client 'x': conectado"}]},
        compact=True,
    )
    assert model.apply(second) is True

    assert [item.event.kind for item in model.items] == ["muted", "boot_status", "agent_message"]
    assert model.items[1].event is second

    # Payload idêntico não gera redesenho.
    assert model.apply(
        TextualUiEvent(
            "boot_status",
            {"key": "mcp", "lines": [{"status": "ok", "text": "MCP client 'x': conectado"}]},
            compact=True,
        )
    ) is False
    # Outra chave é um bloco novo.
    assert model.apply(TextualUiEvent("boot_status", {"key": "outro", "lines": []}, compact=True))
    assert [item.event.kind for item in model.items] == [
        "muted",
        "boot_status",
        "agent_message",
        "boot_status",
    ]


def test_textual_renderer_show_boot_status_emits_compact_event():
    from quimera.ui.boot_status import BootStatusLine

    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_boot_status(
        "mcp",
        [("ok", "MCP interno iniciado em /tmp/x.sock"), BootStatusLine("error", "falha")],
    )

    assert len(emitted) == 1
    event = emitted[0]
    assert event.kind == "boot_status"
    assert event.compact is True
    assert event.payload == {
        "key": "mcp",
        "lines": [
            {"status": "ok", "text": "MCP interno iniciado em /tmp/x.sock"},
            {"status": "error", "text": "falha"},
        ],
    }


def test_render_boot_status_uses_status_glyphs():
    event = TextualUiEvent(
        "boot_status",
        {
            "key": "mcp",
            "lines": [
                {"status": "ok", "text": "MCP interno iniciado"},
                {"status": "busy", "text": "MCP client 'y': conectando…"},
                {"status": "error", "text": "MCP client 'x': falha"},
            ],
        },
        compact=True,
    )

    from rich.text import Text

    status_text = _render_event(event)
    # Sem régua própria: quem fecha o cabeçalho é o item boot_separator.
    assert isinstance(status_text, Text)

    assert status_text.plain == (
        "● MCP interno iniciado\n◌ MCP client 'y': conectando…\n✗ MCP client 'x': falha"
    )
    styles = {str(span.style) for span in status_text.spans}
    assert {"green", "yellow", "red", "dim"} <= styles


def test_mcp_connections_screen_shows_background_connection_phases(tmp_path):
    from textual.app import App
    from textual.widgets import DataTable, Label

    from quimera.runtime.mcp.client import MCPClientBridge
    from quimera.runtime.tools.mcp_clients import set_bridge

    bridge = MCPClientBridge()
    bridge.mark_connecting("wiki", "http")
    bridge.mark_failed("jira", "Connection refused", transport="stdio")
    set_bridge(bridge)
    config_file = tmp_path / "mcp-config.json"
    config_file.write_text(
        '{"mcp_clients":["wiki=http://localhost:3100/mcp","jira=stdio:jira-cmd"]}',
        encoding="utf-8",
    )
    quimera_app = SimpleNamespace(
        workspace=SimpleNamespace(mcp_connections_file=config_file),
        tool_executor=Mock(),
        mcp_socket_path="/tmp/quimera.sock",
        mcp_http_url="",
        external_mcp_http_server=None,
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(120, 34)) as pilot:
            app.push_screen(MCPConnectionsScreen(quimera_app, app))
            await pilot.pause()

            screen = app.screen
            assert isinstance(screen, MCPConnectionsScreen)
            table = screen.query_one("#mcp_table", DataTable)
            assert table.row_count == 2
            assert str(table.get_row_at(0)[3]) == "conectando…"
            assert str(table.get_row_at(1)[3]) == "falha"
            summary = str(screen.query_one("#mcp_clients_summary", Label).render())
            assert "0/2 conectados" in summary
            assert "1 conectando" in summary

            # Uma transição vinda do conector em background atualiza o hub aberto.
            bridge.mark_failed("wiki", "timeout", transport="http")
            await pilot.pause()
            assert str(table.get_row_at(0)[3]) == "falha"
            summary = str(screen.query_one("#mcp_clients_summary", Label).render())
            assert "conectando" not in summary

            await pilot.click("#mcp_close_top")
            await pilot.pause()
            assert not isinstance(app.screen, MCPConnectionsScreen)

    asyncio.run(run_test())
    set_bridge(None)


def test_render_boot_status_torna_url_de_autorizacao_clicavel():
    url = "https://auth.example.test/authorize?client_id=abc&code_challenge=xyz"
    event = TextualUiEvent(
        "boot_status",
        {
            "key": "mcp",
            "lines": [
                {"status": "busy", "text": "MCP client 'jira': conectando…"},
                {"status": "info", "text": "autorize 'jira' no navegador:", "url": url},
            ],
        },
        compact=True,
    )

    from rich.text import Text

    status_text = _render_event(event)
    assert isinstance(status_text, Text)

    assert status_text.plain == (
        f"◌ MCP client 'jira': conectando…\n· autorize 'jira' no navegador: {url}"
    )
    link_spans = [
        span for span in status_text.spans if getattr(span.style, "link", None) == url
    ]
    assert len(link_spans) == 1
    meta = link_spans[0].style.meta
    assert meta["@click"] == f"app.open_external_url({url!r})"
    assert status_text.plain[link_spans[0].start : link_spans[0].end] == url


def test_textual_renderer_show_boot_status_preserva_url():
    from quimera.ui.boot_status import BootStatusLine

    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_boot_status(
        "mcp", [BootStatusLine("info", "autorize 'jira' no navegador:", url="https://auth")]
    )

    assert emitted[0].payload["lines"] == [
        {"status": "info", "text": "autorize 'jira' no navegador:", "url": "https://auth"}
    ]


def test_textual_app_action_open_external_url_usa_helper_seguro(monkeypatch):
    """O clique no link abre pelo helper (nunca pelo webbrowser da stdlib)."""
    import asyncio

    from quimera.ui.textual import app as textual_app_module

    opened: list[str] = []
    monkeypatch.setattr(textual_app_module, "open_in_browser", lambda url: opened.append(url) or True)
    app = _capture_quimera_textual_app(_fake_quimera_app(), TextualUiBridge())

    async def run_test() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await app.run_action("app.open_external_url('https://auth.example.test/x?a=1')")
            await pilot.pause()
            assert opened == ["https://auth.example.test/x?a=1"]

            copied: list[str] = []
            monkeypatch.setattr(textual_app_module, "open_in_browser", lambda url: False)
            monkeypatch.setattr(app, "copy_to_clipboard", lambda text: copied.append(text))
            await app.run_action("app.open_external_url('https://auth.example.test/y')")
            await pilot.pause()
            assert copied == ["https://auth.example.test/y"]

    asyncio.run(run_test())


def test_mcp_connections_screen_reconnect_nao_bloqueia_e_oferece_autorizacao(tmp_path, monkeypatch):
    """Reconectar roda em background: o hub segue utilizável e pode ser fechado.

    Enquanto o servidor espera a autorização OAuth, a linha de autorização
    aparece com os botões e a URL completa fica no rodapé.
    """
    import asyncio
    import threading

    from textual.app import App
    from textual.widgets import Button, DataTable, Label

    from quimera.runtime.mcp.client import MCPClientBridge, MCPConnectionPhase
    from quimera.runtime.mcp import manager as manager_module
    from quimera.runtime.tools.mcp_clients import set_bridge
    from quimera.ui.textual import mcp_screen as mcp_screen_module

    url = "https://auth.example.test/authorize?client_id=abc&state=" + "s" * 300
    bridge = MCPClientBridge()
    bridge.mark_failed("jira", "recusada", transport="stdio")
    set_bridge(bridge)
    config_file = tmp_path / "mcp-config.json"
    config_file.write_text('{"mcp_clients":["jira=stdio:jira-cmd"]}', encoding="utf-8")
    quimera_app = SimpleNamespace(
        workspace=SimpleNamespace(mcp_connections_file=config_file),
        tool_executor=Mock(),
        mcp_socket_path="/tmp/quimera.sock",
        mcp_http_url="",
        external_mcp_http_server=None,
    )
    release = threading.Event()
    started: list[str] = []

    def fake_connect(bridge_arg, spec, **kwargs):
        # Handshake "preso" em OAuth até o teste liberar.
        started.append(spec)
        bridge_arg.mark_connecting("jira", "stdio")
        bridge_arg.set_auth_url("jira", url)
        release.wait(5)
        bridge_arg._set_state("jira", phase=MCPConnectionPhase.CONNECTED, detail="", auth_url="", tools=3)
        return True

    monkeypatch.setattr(manager_module, "connect_mcp_client_spec", fake_connect)
    opened: list[str] = []
    monkeypatch.setattr(mcp_screen_module, "open_in_browser", lambda target: opened.append(target) or True)

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(120, 34)) as pilot:
            app.push_screen(MCPConnectionsScreen(quimera_app, app))
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, MCPConnectionsScreen)
            await pilot.click("#mcp_tab_servers")
            await pilot.pause()
            table = screen.query_one("#mcp_table", DataTable)
            assert str(table.get_row_at(0)[3]) == "falha"
            assert screen.query_one("#mcp_auth_row").display is False

            await pilot.click("#mcp_reconnect")
            await pilot.pause()
            await asyncio.sleep(0.2)
            await pilot.pause()

            assert started == ["jira=stdio:jira-cmd"]
            # Nada bloqueado: botões ativos e a tabela já mostra a autorização.
            assert screen._busy is False
            assert screen.query_one("#mcp_reconnect", Button).disabled is False
            assert screen.query_one("#mcp_disconnect", Button).disabled is False
            assert str(table.get_row_at(0)[3]) == "autorização pendente"
            assert screen.query_one("#mcp_auth_row").display is True
            assert "'jira' aguarda autorização" in str(
                screen.query_one("#mcp_auth_label", Label).render()
            )
            # A tabela reconstruída manteve a seleção e o rodapé mostra a URL.
            activity = str(screen.query_one("#mcp_activity", Label).render())
            assert "jira: autorização pendente" in activity

            await pilot.click("#mcp_authorize")
            await pilot.pause()
            assert opened == [url]

            copied: list[str] = []
            monkeypatch.setattr(app, "copy_to_clipboard", lambda text: copied.append(text))
            await pilot.click("#mcp_copy_auth")
            await pilot.pause()
            assert copied == [url]
            assert url in str(screen.query_one("#mcp_activity", Label).render())

            # A conexão termina com o hub aberto: linha de autorização some,
            # estado vira conectado e o usuário é avisado.
            release.set()
            await asyncio.sleep(0.2)
            await pilot.pause()
            assert str(table.get_row_at(0)[3]) == "conectado"
            assert screen.query_one("#mcp_auth_row").display is False
            assert any(
                "MCP 'jira' conectado · 3 tool(s)." in notification.message
                for notification in app._notifications
            )

            # E o hub fecha normalmente (antes ficava preso em _busy).
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, MCPConnectionsScreen)

    try:
        asyncio.run(run_test())
    finally:
        release.set()
        set_bridge(None)


def test_mcp_server_editor_salva_e_conecta_em_background(tmp_path):
    import asyncio

    from textual.app import App
    from textual.widgets import Input, Select

    from quimera.ui.textual.mcp_screen import MCPServerEditorScreen

    manager = Mock()
    manager.upsert_in_background = Mock()
    results: list[str | None] = []

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(100, 28)) as pilot:
            app.push_screen(MCPServerEditorScreen(manager, app), results.append)
            await pilot.pause()
            screen = app.screen
            screen.query_one("#mcp_editor_name", Input).value = "jira"
            screen.query_one("#mcp_editor_transport", Select).value = "remote"
            screen.query_one("#mcp_editor_endpoint", Input).value = "https://mcp.example.test/mcp"
            screen.action_save()
            await pilot.pause()
            assert not isinstance(app.screen, MCPServerEditorScreen)

    asyncio.run(run_test())

    manager.upsert_in_background.assert_called_once_with(
        "jira=remote:https://mcp.example.test/mcp", env_spec="", scope="local", previous_name=None
    )
    manager.upsert.assert_not_called()
    assert results == ["jira"]


def test_mcp_server_editor_mostra_ambiente_salvo_e_grava_o_campo_inteiro():
    """O campo Ambiente nasce com as variáveis persistidas; o que está nele é o que fica salvo."""
    import asyncio

    from textual.app import App
    from textual.widgets import Input

    from quimera.ui.textual.mcp_screen import MCPServerEditorScreen

    manager = Mock()
    manager.env_text_for.return_value = "TOKEN=abc,DISPLAY=:99"
    info = SimpleNamespace(
        name="cua", transport="stdio", endpoint="node cua.mjs", connected=True
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(100, 40)) as pilot:
            app.push_screen(MCPServerEditorScreen(manager, app, info))
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, MCPServerEditorScreen)
            env_input = screen.query_one("#mcp_editor_env", Input)
            assert env_input.value == "TOKEN=abc,DISPLAY=:99"
            manager.env_text_for.assert_called_once_with("cua")

            env_input.value = "TOKEN=abc,DISPLAY=:99,EXTRA=1"
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert not isinstance(app.screen, MCPServerEditorScreen)

    asyncio.run(run_test())

    manager.upsert_in_background.assert_called_once_with(
        "cua=stdio:node cua.mjs",
        env_spec="cua=TOKEN=abc,DISPLAY=:99,EXTRA=1",
        scope="local",
        previous_name="cua",
    )
    manager.remove.assert_not_called()


def test_mcp_server_editor_campo_vazio_remove_ambiente_e_renomear_leva_o_ambiente():
    """Limpar o campo apaga as variáveis; renomear grava o ambiente sob o novo nome."""
    import asyncio

    from textual.app import App
    from textual.widgets import Input

    from quimera.ui.textual.mcp_screen import MCPServerEditorScreen

    manager = Mock()
    manager.env_text_for.return_value = "TOKEN=abc"
    info = SimpleNamespace(
        name="cua", transport="stdio", endpoint="node cua.mjs", connected=True
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(100, 40)) as pilot:
            app.push_screen(MCPServerEditorScreen(manager, app, info))
            await pilot.pause()
            app.screen.query_one("#mcp_editor_env", Input).value = ""
            app.screen.action_save()
            await pilot.pause()
            assert not isinstance(app.screen, MCPServerEditorScreen)
            manager.upsert_in_background.assert_called_once_with(
                "cua=stdio:node cua.mjs", env_spec="", scope="local", previous_name="cua"
            )
            manager.remove.assert_not_called()

            manager.reset_mock()
            app.push_screen(MCPServerEditorScreen(manager, app, info))
            await pilot.pause()
            assert app.screen.query_one("#mcp_editor_env", Input).value == "TOKEN=abc"
            app.screen.query_one("#mcp_editor_name", Input).value = "cua2"
            app.screen.action_save()
            await pilot.pause()
            assert not isinstance(app.screen, MCPServerEditorScreen)
            # O ambiente entra sob o novo nome; o manager recebe o nome antigo e
            # cuida da troca (ativação e sessão), sem o editor remover nada.
            manager.upsert_in_background.assert_called_once_with(
                "cua2=stdio:node cua.mjs", env_spec="cua2=TOKEN=abc", scope="local", previous_name="cua"
            )
            manager.remove.assert_not_called()

    asyncio.run(run_test())


def test_mcp_server_editor_rejeita_ambiente_malformado():
    """Parte sem KEY= não é descartada em silêncio: o editor avisa e nada é gravado."""
    import asyncio

    from textual.app import App
    from textual.widgets import Input

    from quimera.ui.textual.mcp_screen import MCPServerEditorScreen

    manager = Mock()
    manager.env_text_for.return_value = ""
    parent = Mock()
    info = SimpleNamespace(
        name="cua", transport="stdio", endpoint="node cua.mjs", connected=True
    )

    async def run_test() -> None:
        app = App()
        async with app.run_test(size=(100, 40)) as pilot:
            app.push_screen(MCPServerEditorScreen(manager, parent, info))
            await pilot.pause()
            app.screen.query_one("#mcp_editor_env", Input).value = "TOKEN=abc,DISPLAY"
            app.screen.action_save()
            await pilot.pause()
            assert isinstance(app.screen, MCPServerEditorScreen)

    asyncio.run(run_test())

    manager.upsert_in_background.assert_not_called()
    message = parent.notify.call_args.args[0]
    assert "KEY=valor" in message and "DISPLAY" in message


def _boot_header_events() -> list[TextualUiEvent]:
    """Cabeçalho de boot como o renderer o emite: logo, linhas e bloco MCP."""
    return [
        TextualUiEvent("banner", "Quimera", compact=True, boot=True),
        TextualUiEvent("muted", "Projeto: /tmp/projeto", compact=True, boot=True),
        TextualUiEvent(
            "boot_status",
            {"key": "mcp", "lines": [{"status": "busy", "text": "MCP client 'x': conectando…"}]},
            compact=True,
            boot=True,
        ),
        TextualUiEvent("muted", "Audit de render:\n  /tmp/render.jsonl", compact=True, boot=True),
    ]


def test_textual_renderer_marks_only_boot_header_events_as_boot():
    from quimera.ui.boot_status import BootStatusLine

    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_banner("Quimera")
    renderer.show_boot_message("Projeto: /tmp/projeto")
    renderer.show_boot_status("mcp", [BootStatusLine("ok", "MCP interno iniciado")])
    renderer.show_system_neutral("mensagem neutra durante o chat")
    renderer.show_system("mensagem de sistema durante o chat")
    renderer.show_plain("mensagem simples durante o chat")
    renderer.show_message("claude", "resposta")

    assert [event.kind for event in emitted] == [
        "banner", "muted", "boot_status", "muted", "system", "plain", "agent_message",
    ]
    assert [event.boot for event in emitted] == [True, True, True, False, False, False, False]


def test_textual_renderer_show_boot_message_strips_edge_newlines():
    """Um ``\\n`` final não vira linha vazia entre o cabeçalho e a régua."""
    bridge = TextualUiBridge()
    emitted = []
    bridge.emit = emitted.append
    renderer = TextualRenderer(bridge)

    renderer.show_boot_message("\r\n\x1b[2mAudit de render:\x1b[0m\n  /tmp/render.jsonl\r\n")

    assert emitted[0].payload == "Audit de render:\n  /tmp/render.jsonl"
    assert emitted[0].boot is True
    assert emitted[0].compact is True


def test_textual_feed_clear_chat_keeps_boot_header_and_drops_chat():
    model = TextualFeedModel()
    header = _boot_header_events()
    for event in header:
        assert model.apply(event)
    assert model.hydrate_from_history(
        [
            {"role": "user", "content": "mensagem antiga"},
            {"role": "claude", "content": "resposta antiga"},
        ]
    )
    model.apply(TextualUiEvent("user_message", {"content": "revise"}))
    model.apply(TextualUiEvent("agent_update", {"label": "claude", "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent("agent_update", {"content": "pensando"}, agent="claude"))
    model.apply(TextualUiEvent("tool_preview", {"content": "tool: read_file"}, agent="claude"))
    assert model.has_transients
    assert len(model.items) > len(header)

    model.clear_chat()

    assert [item.event for item in model.items[:-1]] == header
    assert model.items[-1].event.kind == "boot_separator"
    assert [item.event.boot for item in model.items] == [True] * 5
    assert model.boot_items() == model.items
    assert not model.has_transients
    assert model.transient_items() == []


def test_textual_feed_clear_chat_resets_agent_state_for_the_next_turn():
    model = TextualFeedModel()
    for event in _boot_header_events():
        model.apply(event)
    model.apply(TextualUiEvent("agent_update", {"label": "claude", "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent("agent_update", {"content": "metade"}, agent="claude"))
    model.apply(TextualUiEvent("agent_message", {"content": "resposta final"}, agent="claude"))
    model.apply(TextualUiEvent("turn_summary", {"tools": []}, agent="claude"))

    model.clear_chat()

    # Nada do turno anterior sobrevive: o stream recomeça do zero e o resumo
    # pendente não vira rodapé da próxima resposta.
    assert model.apply(TextualUiEvent("agent_update", {"label": "claude", "content": "gerando..."}, agent="claude"))
    assert model.apply(TextualUiEvent("agent_update", {"content": "nova"}, agent="claude"))
    transient = model.transient_items()
    assert len(transient) == 1
    assert transient[0][1].event.payload["content"] == "nova"
    assert model.apply(TextualUiEvent("agent_message", {"content": "resposta nova"}, agent="claude"))
    assert "turn_summary" not in model.items[-1].event.payload
    assert [item.event.kind for item in model.items] == [
        "banner", "muted", "boot_status", "muted", "boot_separator", "agent_message",
    ]


def test_textual_feed_clear_chat_forgets_the_kept_partial_answer():
    model = TextualFeedModel()
    for event in _boot_header_events():
        model.apply(event)
    model.apply(_answer_update("metade"))
    model.apply(_pending_question())

    model.clear_chat()

    # O trecho fixado saiu com o chat: a atualização cumulativa volta inteira.
    assert model.apply(_answer_update("metade e resto"))
    transient = model.transient_items()
    assert len(transient) == 1
    assert transient[0][1].event.payload["content"] == "metade e resto"


def test_textual_feed_clear_chat_keeps_finalized_agents_so_late_events_stay_ignored():
    model = TextualFeedModel()
    for event in _boot_header_events():
        model.apply(event)
    model.apply(TextualUiEvent("agent_update", {"label": "claude", "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent("agent_message", {"content": "resposta"}, agent="claude"))
    model.apply(
        TextualUiEvent(
            "agent_lifecycle",
            _agent_lifecycle_payload("concluído", status=AgentLifecycleStatus.COMPLETED),
            agent="claude",
        )
    )

    model.clear_chat()

    # Evento atrasado de uma run já encerrada não vira transitório fantasma.
    assert model.apply(TextualUiEvent("pending_input", {"label": "claude"}, agent="claude")) is False
    assert not model.has_transients
    assert len(model.items) == 5
    # A próxima run reabre normalmente.
    assert model.apply(TextualUiEvent("agent_update", {"label": "claude", "content": "gerando..."}, agent="claude"))
    assert model.apply(TextualUiEvent("agent_update", {"content": "nova run"}, agent="claude"))
    assert model.transient_items()[0][1].event.payload["content"] == "nova run"


def test_textual_feed_boot_status_still_updates_in_place_after_clear_chat():
    model = TextualFeedModel()
    for event in _boot_header_events():
        model.apply(event)
    model.apply(TextualUiEvent("user_message", {"content": "oi"}))
    model.clear_chat()

    connected = TextualUiEvent(
        "boot_status",
        {"key": "mcp", "lines": [{"status": "ok", "text": "MCP client 'x': conectado"}]},
        compact=True,
        boot=True,
    )
    assert model.apply(connected) is True

    assert [item.event.kind for item in model.items] == ["banner", "muted", "boot_status", "muted", "boot_separator"]
    assert model.items[2].event is connected

    model.apply(TextualUiEvent("user_message", {"content": "de novo"}))
    assert [item.event.kind for item in model.items] == [
        "banner", "muted", "boot_status", "muted", "boot_separator", "user_message",
    ]
    assert model.items[-1].event.boot is False


def test_textual_feed_clear_chat_keeps_boot_items_emitted_after_chat_started():
    model = TextualFeedModel()
    model.apply(TextualUiEvent("banner", "Quimera", compact=True, boot=True))
    model.apply(TextualUiEvent("user_message", {"content": "oi"}))
    late = TextualUiEvent("boot_status", {"key": "tarde", "lines": []}, compact=True, boot=True)
    model.apply(late)

    # O item tardio entra no cabeçalho, acima da régua, e não no meio do chat.
    assert [item.event.kind for item in model.items] == [
        "banner", "boot_status", "boot_separator", "user_message",
    ]

    model.clear_chat()

    assert [item.event.kind for item in model.items] == ["banner", "boot_status", "boot_separator"]
    assert model.items[1].event is late


def test_render_boot_separator_is_the_header_rule():
    from rich.rule import Rule

    renderable = _render_event(TextualUiEvent("boot_separator", compact=True, boot=True))

    assert isinstance(renderable, Rule)
    assert renderable.style == "dim cyan"


def test_textual_feed_boot_separator_closes_the_header_below_every_boot_line():
    """A régua fica abaixo de todas as linhas de boot, inclusive as emitidas
    depois do bloco MCP (caminhos de log e audit), e nunca se duplica."""
    model = TextualFeedModel()

    def kinds() -> list[str]:
        return [item.event.kind for item in model.items]

    assert model.apply(TextualUiEvent("banner", "Quimera", compact=True, boot=True))
    assert kinds() == ["banner", "boot_separator"]

    assert model.apply(TextualUiEvent("muted", "Projeto: /tmp/projeto", compact=True, boot=True))
    assert kinds() == ["banner", "muted", "boot_separator"]

    connecting = TextualUiEvent(
        "boot_status",
        {"key": "mcp", "lines": [{"status": "busy", "text": "MCP client 'x': conectando…"}]},
        compact=True,
        boot=True,
    )
    assert model.apply(connecting)
    assert kinds() == ["banner", "muted", "boot_status", "boot_separator"]

    assert model.apply(
        TextualUiEvent("muted", "Audit de render:\n  /tmp/render.jsonl", compact=True, boot=True)
    )
    assert kinds() == ["banner", "muted", "boot_status", "muted", "boot_separator"]

    separator = model.items[-1].event
    assert separator.boot is True
    assert separator.compact is True
    assert model.boot_items() == model.items

    # O bloco MCP segue atualizável no lugar, sem mexer na régua.
    connected = TextualUiEvent(
        "boot_status",
        {"key": "mcp", "lines": [{"status": "ok", "text": "MCP client 'x': conectado"}]},
        compact=True,
        boot=True,
    )
    assert model.apply(connected)
    assert kinds() == ["banner", "muted", "boot_status", "muted", "boot_separator"]
    assert model.items[2].event is connected

    model.apply(TextualUiEvent("user_message", {"content": "oi"}))
    assert kinds() == [
        "banner", "muted", "boot_status", "muted", "boot_separator", "user_message",
    ]
    assert model.items[-1].event.payload == {"content": "oi"}


@pytest.mark.parametrize(
    "late",
    [
        TextualUiEvent("muted", "Log da sessão: /tmp/app.log", compact=True, boot=True),
        TextualUiEvent(
            "boot_status",
            {"key": "outro", "lines": [{"status": "ok", "text": "bloco novo"}]},
            compact=True,
            boot=True,
        ),
    ],
    ids=["linha", "bloco_novo"],
)
def test_textual_feed_late_boot_item_enters_the_header_and_reindexes_transients(late):
    model = TextualFeedModel()
    for event in _boot_header_events():
        model.apply(event)
    model.apply(TextualUiEvent("user_message", {"content": "revise"}))
    model.apply(TextualUiEvent("agent_update", {"label": "claude", "content": "gerando..."}, agent="claude"))
    model.apply(TextualUiEvent("agent_update", {"content": "pensando"}, agent="claude"))
    ((index_before, _),) = model.transient_items()

    assert model.apply(late)

    assert [item.event.kind for item in model.items][:6] == [
        "banner", "muted", "boot_status", "muted", late.kind, "boot_separator",
    ]
    assert model.items[4].event is late
    assert model.items[6].event.kind == "user_message"
    assert sum(item.event.kind == "boot_separator" for item in model.items) == 1

    # O slot transitório desceu uma posição e o próximo chunk atualiza esse
    # slot, não o turno humano que ficou acima dele.
    ((index_after, transient_after),) = model.transient_items()
    assert index_after == index_before + 1
    assert transient_after.transient
    assert model.apply(TextualUiEvent("agent_update", {"content": " mais"}, agent="claude"))
    ((index_final, transient_final),) = model.transient_items()
    assert index_final == index_after
    assert transient_final.event.payload["content"].endswith("mais")
    assert model.items[index_final - 1].event.payload["content"] == "revise"
    assert model.items[index_final] is transient_final


def test_textual_unified_feed_keeps_boot_slots_mounted_when_chat_is_cleared():
    """O widget preserva os slots do cabeçalho; só os slots do chat saem."""
    from textual.app import App, ComposeResult

    class FeedApp(App):
        def compose(self) -> ComposeResult:
            yield _UnifiedFeed(id="feed")

    model = TextualFeedModel()
    for event in _boot_header_events():
        model.apply(event)
    model.apply(TextualUiEvent("user_message", {"content": "oi"}))
    model.apply(TextualUiEvent("agent_message", {"content": "olá"}, agent="claude"))

    def entries():
        return [
            (item.seq, item.transient, _render_event(item.event), bool(item.event.compact))
            for item in model.items
        ]

    async def run_test() -> None:
        app = FeedApp()
        async with app.run_test(size=(80, 24)) as pilot:
            feed = app.query_one("#feed", _UnifiedFeed)
            feed.sync_entries(entries())
            await pilot.pause()
            assert len(feed.children) == 7
            boot_slots = list(feed.children)[:5]

            model.clear_chat()
            feed.sync_entries(entries())
            await pilot.pause()

            assert list(feed.children) == boot_slots
            assert all(slot.is_attached for slot in boot_slots)
            assert feed._entry_tokens == [item.seq for item in model.items]

            model.apply(TextualUiEvent("user_message", {"content": "de novo"}))
            feed.sync_entries(entries())
            await pilot.pause()
            assert list(feed.children)[:5] == boot_slots
            assert len(feed.children) == 6

    asyncio.run(run_test())


def test_textual_unified_feed_keeps_short_content_at_the_top_while_anchored():
    """Conteúdo mais baixo que a janela fica no topo, mesmo com o feed ancorado.

    O compositor do Textual recola a âncora gravando ``scroll_y`` com
    ``set_reactive`` (sem ``validate_scroll_y``); com conteúdo curto o valor
    saía negativo e o cabeçalho descia até o fundo do feed, com espaço vazio
    em cima: no boot em terminal alto, depois de ``/clear`` e quando o
    terminal cresce ao ocultar o teclado virtual.
    """
    from textual.app import App, ComposeResult

    class FeedApp(App):
        def compose(self) -> ComposeResult:
            yield _UnifiedFeed(id="feed")

    def entries(chat: int):
        boot = [(index, False, f"boot {index}", True) for index in range(5)]
        return boot + [(100 + index, False, f"chat {index}", True) for index in range(chat)]

    async def run_test() -> None:
        app = FeedApp()
        async with app.run_test(size=(60, 30)) as pilot:
            feed = app.query_one("#feed", _UnifiedFeed)
            assert feed.is_anchored

            # Boot em terminal alto: só o cabeçalho, bem mais baixo que a janela.
            feed.sync_entries(entries(chat=0))
            await pilot.pause()
            await pilot.pause()
            assert feed.scroll_y == 0
            assert feed.children[0].region.y == feed.content_region.y

            # A âncora continua seguindo o fim quando o chat passa da janela.
            feed.sync_entries(entries(chat=60))
            await pilot.pause()
            await pilot.pause()
            assert feed.scroll_y == feed.max_scroll_y > 0

            # /clear: só o cabeçalho de novo, no topo e não no fundo.
            feed.sync_entries(entries(chat=0))
            await pilot.pause()
            await pilot.pause()
            assert feed.scroll_y == 0
            assert feed.children[0].region.y == feed.content_region.y

            # Teclado virtual: a janela encolhe e volta a crescer com o mesmo
            # conteúdo curto; o cabeçalho permanece no topo nos dois sentidos.
            await pilot.resize_terminal(60, 8)
            await pilot.pause()
            await pilot.pause()
            assert feed.scroll_y == 0
            assert feed.children[0].region.y == feed.content_region.y

            await pilot.resize_terminal(60, 40)
            await pilot.pause()
            await pilot.pause()
            assert feed.scroll_y == 0
            assert feed.children[0].region.y == feed.content_region.y

    asyncio.run(run_test())


def test_textual_app_clear_and_keyboard_resize_keep_boot_header_at_the_top():
    """App real: /clear em terminal alto e o vai-e-vem do teclado virtual."""
    bridge = TextualUiBridge()
    app = _capture_quimera_textual_app(_fake_quimera_app(), bridge)

    async def run_test() -> None:
        async with app.run_test(size=(80, 45)) as pilot:
            await pilot.pause()
            feed = app.query_one("#feed", _UnifiedFeed)

            for event in _boot_header_events():
                bridge.emit(event)
            app._drain_bridge_events()
            await pilot.pause()
            await pilot.pause()
            # Cabeçalho bem mais baixo que a janela (virtual_size nunca fica abaixo do container).
            assert feed.children[-1].region.bottom < feed.content_region.bottom
            assert feed.scroll_y == 0
            assert feed.children[0].region.y == feed.content_region.y

            for index in range(12):
                bridge.emit(TextualUiEvent("user_message", {"content": f"pergunta {index}"}))
                bridge.emit(
                    TextualUiEvent(
                        "agent_message",
                        {"content": f"resposta {index}\nlinha 2\nlinha 3"},
                        agent="claude",
                    )
                )
            app._drain_bridge_events()
            await pilot.pause()
            await pilot.pause()
            assert feed.scroll_y == feed.max_scroll_y > 0

            bridge.emit(TextualUiEvent("clear"))
            app._drain_bridge_events()
            await pilot.pause()
            await pilot.pause()
            assert [item.event.kind for item in app._feed_model.items][-1] == "boot_separator"
            assert feed.scroll_y == 0
            assert feed.children[0].region.y == feed.content_region.y

            # Teclado aparece (janela encolhe) e some (janela cresce).
            await pilot.resize_terminal(80, 18)
            await pilot.pause()
            await pilot.pause()
            assert feed.scroll_y == 0
            assert feed.children[0].region.y == feed.content_region.y

            await pilot.resize_terminal(80, 45)
            await pilot.pause()
            await pilot.pause()
            assert feed.scroll_y == 0
            assert feed.children[0].region.y == feed.content_region.y

    asyncio.run(run_test())


def test_textual_unified_feed_slots_follow_the_model_when_a_late_boot_line_enters_the_header():
    """Linha de boot tardia entra acima da régua; os slots seguem o modelo posição a posição."""
    from textual.app import App, ComposeResult

    class FeedApp(App):
        def compose(self) -> ComposeResult:
            yield _UnifiedFeed(id="feed")

    model = TextualFeedModel()
    for event in _boot_header_events():
        model.apply(event)
    model.apply(TextualUiEvent("user_message", {"content": "oi"}))
    model.apply(TextualUiEvent("agent_message", {"content": "olá"}, agent="claude"))

    def entries():
        return [
            (item.seq, item.transient, _render_event(item.event), bool(item.event.compact))
            for item in model.items
        ]

    async def run_test() -> None:
        app = FeedApp()
        async with app.run_test(size=(80, 24)) as pilot:
            feed = app.query_one("#feed", _UnifiedFeed)
            feed.sync_entries(entries())
            await pilot.pause()
            assert len(feed.children) == 7

            model.apply(
                TextualUiEvent("muted", "Log da sessão: /tmp/app.log", compact=True, boot=True)
            )
            feed.sync_entries(entries())
            await pilot.pause()

            assert [item.event.kind for item in model.items] == [
                "banner", "muted", "boot_status", "muted", "muted", "boot_separator",
                "user_message", "agent_message",
            ]
            assert len(feed.children) == 8
            assert feed._entry_tokens == [item.seq for item in model.items]
            assert [slot.has_class("-compact") for slot in feed.children] == [
                True, True, True, True, True, True, False, False,
            ]

    asyncio.run(run_test())


def _textual_app_with_mock_widgets(bridge: TextualUiBridge):
    """App Textual real com widgets substituídos, no padrão dos testes de rajada."""
    captured_apps = []
    quimera_app = SimpleNamespace(
        renderer=None,
        input_gate=SimpleNamespace(_build_toolbar_renderable=Mock(return_value="toolbar")),
    )

    def capture_app(app, *args, **kwargs):
        captured_apps.append(app)

    with patch("textual.app.App.run", capture_app):
        run_textual_quimera_app(quimera_app, bridge)

    app = captured_apps[0]
    feed = SimpleNamespace(
        is_vertical_scroll_end=False,
        sync_entries=Mock(),
        anchor=Mock(),
    )
    widgets = {
        "#feed": feed,
        "#toolbar": SimpleNamespace(size=SimpleNamespace(width=80), update=Mock()),
        "#status_bar": SimpleNamespace(display=True, update=Mock()),
        "#agent_status": SimpleNamespace(display=True, update=Mock()),
        "#breadcrumb": SimpleNamespace(update=Mock()),
    }
    app.query_one = Mock(side_effect=lambda selector, *_: widgets[selector])
    app.refresh = Mock()
    app.call_after_refresh = Mock()
    return app, feed


def _synced_kinds(app, feed) -> list[str]:
    tokens = [entry[0] for entry in feed.sync_entries.call_args.args[0]]
    by_token = {item.seq: item.event.kind for item in app._feed_model.items}
    return [by_token[token] for token in tokens]


def test_textual_app_clear_event_keeps_boot_header_and_clears_chat():
    bridge = TextualUiBridge()
    app, feed = _textual_app_with_mock_widgets(bridge)
    for event in _boot_header_events():
        bridge.emit(event)
    bridge.emit(TextualUiEvent("user_message", {"content": "revise"}))
    bridge.emit(TextualUiEvent("agent_update", {"label": "claude", "content": "gerando..."}, agent="claude"))
    bridge.emit(TextualUiEvent("agent_update", {"content": "pensando"}, agent="claude"))
    bridge.emit(TextualUiEvent("tool_preview", {"content": "tool: read_file"}, agent="claude"))
    app._drain_bridge_events()
    assert _synced_kinds(app, feed)[:5] == [
        "banner", "muted", "boot_status", "muted", "boot_separator",
    ]
    assert len(_synced_kinds(app, feed)) > 5
    assert app._active_tool_previews
    cached_boot_renderables = [
        app._feed_renderable_cache[item.seq] for item in app._feed_model.boot_items()
    ]

    bridge.emit(TextualUiEvent("clear"))
    app._drain_bridge_events()

    assert _synced_kinds(app, feed) == ["banner", "muted", "boot_status", "muted", "boot_separator"]
    assert feed.sync_entries.call_args.kwargs == {"force": False}
    feed.anchor.assert_called()
    assert app._active_tool_previews == {}
    assert app.active_agent is None
    # O cabeçalho não é re-renderizado: os renderables em cache continuam os mesmos.
    assert [
        app._feed_renderable_cache[item.seq] for item in app._feed_model.boot_items()
    ] == cached_boot_renderables
    assert set(app._feed_renderable_cache) == {item.seq for item in app._feed_model.items}
    app.refresh.assert_called_with(layout=True)

    # O bloco MCP segue atualizável no lugar e o chat novo entra abaixo do cabeçalho.
    bridge.emit(
        TextualUiEvent(
            "boot_status",
            {"key": "mcp", "lines": [{"status": "ok", "text": "MCP client 'x': conectado"}]},
            compact=True,
            boot=True,
        )
    )
    bridge.emit(TextualUiEvent("user_message", {"content": "de novo"}))
    app._drain_bridge_events()
    assert _synced_kinds(app, feed) == ["banner", "muted", "boot_status", "muted", "boot_separator", "user_message"]
    assert app._feed_model.items[2].event.payload["lines"][0]["status"] == "ok"


def test_textual_app_ctrl_l_action_clears_chat_like_the_clear_event():
    bridge = TextualUiBridge()
    app, feed = _textual_app_with_mock_widgets(bridge)
    for event in _boot_header_events():
        bridge.emit(event)
    bridge.emit(TextualUiEvent("user_message", {"content": "revise"}))
    app._drain_bridge_events()

    app.action_clear_feed()

    assert _synced_kinds(app, feed) == ["banner", "muted", "boot_status", "muted", "boot_separator"]
    assert [b[0] for b in app.BINDINGS if b[1] == "clear_feed"] == ["ctrl+l"]
    assert [b[2] for b in app.BINDINGS if b[1] == "clear_feed"] == ["Limpar chat"]


# ---------------------------------------------------------------------------
# Screenshot da TUI e audit de render no modo Textual
# ---------------------------------------------------------------------------


class _FakeAuditLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.closed = False

    def log_event(self, event: str, **payload) -> None:
        self.events.append((event, payload))

    def close(self) -> None:
        self.closed = True


def _quimera_app_with_renderer(renderer) -> SimpleNamespace:
    """Fake do core com renderer: o app real liga o profile resolver no boot."""
    return SimpleNamespace(
        renderer=renderer,
        input_gate=None,
        run=threading.Event().wait,
        _resolve_profile_style=lambda *args, **kwargs: None,
    )


def test_textual_screenshot_returns_screen_text_svg_and_feed_geometry():
    """App real: a captura devolve as linhas visíveis e a geometria do feed."""
    from quimera.ui.textual.screenshot import capture_textual_screenshot

    bridge = TextualUiBridge()
    app = _capture_quimera_textual_app(_fake_quimera_app(), bridge)

    async def run_test() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for event in _boot_header_events():
                bridge.emit(event)
            bridge.emit(TextualUiEvent("user_message", {"content": "pergunta"}))
            bridge.emit(
                TextualUiEvent("agent_message", {"content": "resposta\nlinha 2"}, agent="claude")
            )
            app._drain_bridge_events()
            await pilot.pause()
            await pilot.pause()
            feed = app.query_one("#feed", _UnifiedFeed)

            shot = capture_textual_screenshot(app, title="captura-de-teste")

            assert (shot.width, shot.height) == (80, 24)
            assert len(shot.lines) == 24
            assert "Projeto: /tmp/projeto" in shot.text
            assert "pergunta" in shot.text
            assert "resposta" in shot.text
            assert "\x1b" not in shot.text
            assert not any(line.endswith(" ") for line in shot.lines)
            assert shot.svg.startswith("<svg")
            assert "captura-de-teste" in shot.svg
            assert shot.feed["scroll_y"] == feed.scroll_y == 0
            assert shot.feed["max_scroll_y"] == feed.max_scroll_y
            assert shot.feed["slots"] == len(feed.children)
            assert shot.feed["first_slot_y"] == shot.feed["content_y"] == feed.content_region.y
            assert shot.feed["container_height"] == feed.container_size.height
            assert shot.feed["last_slot_bottom"] == feed.children[-1].region.bottom

    asyncio.run(run_test())


def test_textual_renderer_captures_screenshot_from_a_worker_thread_and_refuses_without_app():
    """A tool roda fora da thread do Textual: a ponte passa por call_from_thread."""
    bridge = TextualUiBridge()
    renderer = TextualRenderer(bridge)
    app = _capture_quimera_textual_app(_quimera_app_with_renderer(renderer), bridge)
    assert renderer.supports_screenshot is True

    async def run_test() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for event in _boot_header_events():
                bridge.emit(event)
            app._drain_bridge_events()
            await pilot.pause()
            await pilot.pause()

            loop = asyncio.get_running_loop()
            shot = await loop.run_in_executor(None, renderer.capture_screenshot)

            assert (shot.width, shot.height) == (80, 24)
            assert "Projeto: /tmp/projeto" in shot.text
            # Na própria thread do app a captura é direta.
            same = renderer.capture_screenshot(title="x")
            assert same.text == shot.text

    asyncio.run(run_test())

    with pytest.raises(RuntimeError, match="não está ativa"):
        renderer.capture_screenshot()


def test_renderer_base_declares_no_screenshot_support():
    from quimera.ui.base import RendererBase

    class Minimal(RendererBase):
        def show_system(self, message):
            return None

    renderer = Minimal()
    assert RendererBase.supports_screenshot is False
    with pytest.raises(RuntimeError):
        renderer.capture_screenshot()


def test_textual_renderer_audit_logger_is_attached_later_and_closed_with_the_renderer():
    bridge = TextualUiBridge()
    renderer = TextualRenderer(bridge)
    renderer.log_debug_event("ignorado", a=1)  # sem logger: no-op

    audit = _FakeAuditLogger()
    renderer.set_audit_logger(audit)
    renderer.log_debug_event("deferred_enqueue", agent="claude")
    assert audit.events == [("deferred_enqueue", {"agent": "claude"})]

    renderer.close()
    assert audit.closed is True
    renderer.log_debug_event("depois_do_close")
    assert len(audit.events) == 1


def test_textual_app_audit_events_cover_scroll_clamp_clear_and_resize():
    """Com --debug, a TUI registra o que antes só se via a olho: clamp, /clear, resize."""
    bridge = TextualUiBridge()
    renderer = TextualRenderer(bridge)
    audit = _FakeAuditLogger()
    renderer.set_audit_logger(audit)
    app = _capture_quimera_textual_app(_quimera_app_with_renderer(renderer), bridge)

    def events_named(name: str) -> list[dict]:
        return [payload for event, payload in audit.events if event == name]

    async def run_test() -> None:
        async with app.run_test(size=(80, 45)) as pilot:
            await pilot.pause()
            for event in _boot_header_events():
                bridge.emit(event)
            app._drain_bridge_events()
            await pilot.pause()
            await pilot.pause()
            feed = app.query_one("#feed", _UnifiedFeed)

            # Cabeçalho curto numa janela alta: o compositor grava scroll
            # negativo a cada reflow; o clamp entra no log uma vez por
            # geometria e por reactive, não a cada frame.
            clamps = events_named("tui_scroll_clamped")
            assert clamps, audit.events
            assert all(payload["value"] < 0 for payload in clamps)
            assert {payload["reactive"] for payload in clamps} <= {"scroll_y", "scroll_target_y"}
            signatures = [
                (p["reactive"], p["value"], p["container_height"], p["virtual_height"], p["slots"])
                for p in clamps
            ]
            assert len(signatures) == len(set(signatures))
            assert feed.scroll_y == 0
            audit.events.clear()
            feed.refresh(layout=True)
            await pilot.pause()
            await pilot.pause()
            assert events_named("tui_scroll_clamped") == []

            bridge.emit(TextualUiEvent("clear"))
            app._drain_bridge_events()
            await pilot.pause()
            await pilot.pause()
            clear_events = events_named("tui_clear_chat")
            assert len(clear_events) == 1
            assert clear_events[0]["kept_items"] == len(app._feed_model.items)
            assert clear_events[0]["scroll_y"] == 0
            assert clear_events[0]["slots"] == len(feed.children)
            audit.events.clear()

            await pilot.resize_terminal(80, 18)
            await pilot.pause()
            await pilot.pause()
            resize_events = events_named("tui_resize")
            assert resize_events, audit.events
            last = resize_events[-1]
            assert (last["width"], last["height"]) == (80, 18)
            # Geometria lida depois do reflow: descreve a janela nova.
            assert last["container_height"] == feed.container_size.height < 18
            assert last["scroll_y"] == 0
            assert last["slots"] == len(feed.children)

    asyncio.run(run_test())
    renderer.close()
    assert audit.closed is True


def test_textual_bridge_screenshot_wait_is_bounded_when_the_app_loop_stalls():
    """Loop do Textual parado sem fechar: a thread da tool não fica presa."""
    import time

    bridge = TextualUiBridge()

    class StalledApp:
        def call_from_thread(self, callback, *args, **kwargs):
            time.sleep(5)  # simula um loop que nunca executa o callback
            return None

    bridge.attach_textual_app(StalledApp())
    # attach registra a thread atual como a do app; -1 força o ramo "outra
    # thread" (call_from_thread) sem precisar de uma thread real no teste.
    bridge._textual_thread_id = -1

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="não respondeu"):
        bridge.capture_screenshot(timeout=0.2)
    assert time.monotonic() - started < 2.0


def test_textual_bridge_screenshot_propagates_app_errors_from_the_worker():
    bridge = TextualUiBridge()

    class ClosingApp:
        def call_from_thread(self, callback, *args, **kwargs):
            raise RuntimeError("App is not running")

    bridge.attach_textual_app(ClosingApp())
    bridge._textual_thread_id = -1  # idem: força o ramo call_from_thread

    with pytest.raises(RuntimeError, match="App is not running"):
        bridge.capture_screenshot(timeout=1.0)


def test_textual_bridge_screenshot_turns_cancelled_callback_into_runtime_error():
    """App fechando durante a espera: CancelledError (BaseException) vira RuntimeError."""
    import asyncio as _asyncio

    bridge = TextualUiBridge()

    class ClosingApp:
        def call_from_thread(self, callback, *args, **kwargs):
            raise _asyncio.CancelledError()

    bridge.attach_textual_app(ClosingApp())
    bridge._textual_thread_id = -1

    with pytest.raises(RuntimeError, match="encerrada"):
        bridge.capture_screenshot(timeout=1.0)
