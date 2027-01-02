"""
Testes para o driver OpenAI-compatible (Ollama/Qwen e afins).
O cliente OpenAI é sempre mockado — não há chamada de rede real.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest

from quimera.domain.agent_run_scope import (
    AgentRunScope,
    bind_agent_run_scope,
    current_agent_run_scope,
)
from quimera.runtime.drivers import openai_compat as openai_compat_module
from quimera.runtime.drivers.openai_compat import (
    APIExecutionError,
    _MAX_TOOL_LOOP_MESSAGES,
    _MAX_TOOL_LOOP_CHARS,
    _MAX_TOOL_RESULT_CHARS,
    DEFAULT_MAX_CONNECTIONS,
    MAX_TOOL_HOPS_BY_RELIABILITY,
    OpenAICompatDriver,
    ToolLoopBudget,
    _api_retry_after,
    _categorize_api_exception,
    _parse_retry_after,
    _prune_tool_loop_messages,
    _prune_request_messages,
    _sanitize_assistant_text,
    _strip_thinking,
)
from quimera.runtime.drivers.repl import (
    DriverRepl,
    _header,
    _on_tool_call,
    _on_tool_result,
    _resolve_profile_connection,
    _resolve_profile_driver,
)
from quimera.runtime.drivers.tool_schemas import TOOL_SCHEMAS, resolve_tool_schemas
from quimera.runtime.approval import ApprovalManager, AutoApprovalHandler
from quimera.runtime.config import ToolRuntimeConfig
from quimera.runtime.errors import ToolPolicyViolationError, ToolValidationError
from quimera.runtime.executor import ToolExecutor
from quimera.runtime.models import ToolCall, ToolResult
from quimera.profiles.base import OpenAIConnection
from quimera.prompt_templates import PromptText
from quimera.workspace import Workspace


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_chunk(
    content=None, diff=None, reasoning=None, reasoning_content=None, tool_calls=None
):
    """Chunk de streaming OpenAI-compatible."""
    delta = SimpleNamespace(
        content=content,
        diff=diff,
        reasoning=reasoning,
        reasoning_content=reasoning_content,
        tool_calls=tool_calls,
    )
    choice = SimpleNamespace(delta=delta)
    return SimpleNamespace(choices=[choice])


def _make_tool_call_delta(index, tc_id=None, name=None, arguments=None):
    func = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(index=index, id=tc_id, function=func)


def _make_streaming_response(content=None, tool_calls=None):
    """Monta um stream OpenAI-compatible equivalente a uma resposta completa."""
    chunks = []
    if content is not None:
        chunks.append(_make_chunk(content=content))
    for index, tool_call in enumerate(tool_calls or []):
        function = tool_call.function
        chunks.append(
            _make_chunk(
                tool_calls=[
                    _make_tool_call_delta(
                        index,
                        tc_id=tool_call.id,
                        name=function.name,
                        arguments=function.arguments,
                    )
                ]
            )
        )
    if not chunks:
        chunks.append(_make_chunk(content=None))
    return iter(chunks)


def _make_tool_call(tc_id, name, arguments_json):
    """Tool call estruturada para resposta não-streaming."""
    func = SimpleNamespace(name=name, arguments=arguments_json)
    return SimpleNamespace(id=tc_id, function=func)


def _make_driver(
    model="qwen3-coder:30b",
    base_url="http://localhost:11434/v1",
    max_connections=DEFAULT_MAX_CONNECTIONS,
    max_model_requests=None,
    context_window=None,
    context_reserve_tokens=None,
):
    """Cria um driver com o cliente OpenAI mockado."""
    with patch("quimera.runtime.drivers.openai_compat.OpenAI") as MockOpenAI:
        mock_client = MagicMock()
        MockOpenAI.return_value = mock_client
        driver = OpenAICompatDriver(
            model=model,
            base_url=base_url,
            max_connections=max_connections,
            max_model_requests=max_model_requests,
            context_window=context_window,
            context_reserve_tokens=context_reserve_tokens,
        )
    driver._client = mock_client
    return driver, mock_client


def _setup_stream(mock_client, chunks):
    """Configura streaming (somente para chamadas sem tools)."""
    mock_client.chat.completions.create.return_value = iter(chunks)


def _prompt(text="prompt"):
    """Prompt mínimo estruturado para testes do driver."""
    return _rendered(f'<current_turn title="Pedido atual">{text}</current_turn>')


def _rendered(text="", kind="chat"):
    return PromptText(text, kind)


@pytest.fixture(autouse=True)
def _clear_backend_semaphore_registry():
    with openai_compat_module._BACKEND_SEMAPHORE_LOCK:
        openai_compat_module._BACKEND_SEMAPHORES.clear()
    yield
    with openai_compat_module._BACKEND_SEMAPHORE_LOCK:
        openai_compat_module._BACKEND_SEMAPHORES.clear()


# ---------------------------------------------------------------------------
# Testes de tool_schemas
# ---------------------------------------------------------------------------


def test_all_schemas_have_required_fields():
    """Verifica que Test all schemas have required fields."""
    required_keys = {"type", "function"}
    function_keys = {"name", "description", "parameters"}
    for schema in TOOL_SCHEMAS:
        assert required_keys <= schema.keys(), (
            f"Schema sem campos obrigatórios: {schema}"
        )
        assert function_keys <= schema["function"].keys(), (
            f"Function schema incompleto: {schema}"
        )


def test_schema_names_match_registered_tools():
    """Verifica que Test schema names match registered tools."""
    expected = {
        "list_files",
        "read_file",
        "write_file",
        "replace_text",
        "apply_patch",
        "grep_search",
        "inspect_symbols",
        "run_shell",
        "exec_command",
        "write_stdin",
        "poll_command_session",
        "close_command_session",
        "create_task",
        "delegate_task",
        "list_tasks",
        "cancel_task",
        "list_jobs",
        "get_job",
        "save_memory",
        "retrieve_memory",
        "delete_memory",
        "list_memory_namespaces",
        "remove_file",
        "search_web",
        "fetch_webpage",
        "send_http_request",
        "write_todos",
        "list_todos",
        "list_agents",
        "rate_delegation",
        "ask_user",
        "update_shared_state",
        "search_tools",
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
        # Host diagnostics
        "list_host_processes",
        "inspect_host_process",
        "sample_host_process",
        "get_host_memory",
        "capture_tui_screenshot",
        # Git tools
        "get_git_status",
        "get_git_log",
        "get_git_diff",
        "list_git_branches",
        "fetch_git_remote",
        "stage_git_files",
        "create_git_commit",
        "checkout_git_branch",
        "push_git_commits",
        # Workflows distribuídos
        "create_workflow",
        "start_workflow",
        "get_workflow_status",
        "control_workflow",
        "replan_workflow",
        "cancel_workflow",
        "finish_workflow",
    }
    actual = {s["function"]["name"] for s in TOOL_SCHEMAS}
    assert actual == expected


def test_delegate_schema_mentions_existing_profiles():
    """Descrição do delegate deve orientar para perfis existentes, não exemplos obsoletos."""
    schema = next(s for s in TOOL_SCHEMAS if s["function"]["name"] == "delegate_task")
    text = json.dumps(schema["function"], ensure_ascii=False)

    assert "list_agents" in text


def test_list_agents_schema_explains_temporary_unavailability():
    schema = next(s for s in TOOL_SCHEMAS if s["function"]["name"] == "list_agents")
    description = schema["function"]["description"]

    assert "available=false" in description
    assert "retry_after_s" in description
    assert "Agentes sem available estão disponíveis" in description


def test_delegate_schema_includes_role_and_access_list():
    """Schema do delegate expõe role/access_list na raiz e nos steps."""
    schema = next(s for s in TOOL_SCHEMAS if s["function"]["name"] == "delegate_task")
    properties = schema["function"]["parameters"]["properties"]
    step_properties = properties["steps"]["items"]["properties"]

    assert properties["role"]["enum"] == [
        "planner",
        "executor",
        "reviewer",
        "verifier",
        "synthesizer",
    ]
    assert properties["access_list"]["items"]["type"] == "string"
    assert step_properties["role"]["enum"] == [
        "planner",
        "executor",
        "reviewer",
        "verifier",
        "synthesizer",
    ]
    assert step_properties["access_list"]["items"]["type"] == "string"


def test_orchestrator_tool_profile_exposes_read_only_and_delegation_tools():
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(db_path="/tmp/tasks.db", workspace=SimpleNamespace(tasks_db="/tmp/tasks.db"))
    mock_executor.policy = SimpleNamespace(blocked_tools=[], allowed_tools=None)
    mock_executor._wiring.orchestrator_provider = lambda: "orch"
    mock_executor.is_delegate_available.return_value = True
    mock_executor.is_tasks_available.return_value = True
    mock_executor.is_workflows_available.return_value = True
    mock_executor.is_ask_user_available.return_value = True
    mock_executor.is_update_state_available.return_value = True
    mock_executor.is_capture_tui_screenshot_available.return_value = True
    mock_executor.registry.names.return_value = [
        schema["function"]["name"] for schema in TOOL_SCHEMAS
    ]

    actual = {
        schema["function"]["name"]
        for schema in resolve_tool_schemas(mock_executor, agent_name="ORCH")
    }

    assert {"read_file", "list_files", "grep_search", "search_tools"} <= actual
    assert {"delegate_task", "list_agents", "rate_delegation"} <= actual
    assert not {"write_file", "apply_patch", "run_shell", "exec_command"} & actual


def test_resolve_tool_schemas_hides_task_tools_without_db():
    """Verifica que Test resolve tool schemas hides task tools without db."""
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(db_path=None)
    mock_executor.policy = SimpleNamespace(blocked_tools=[])
    mock_executor.registry.names.return_value = [
        "list_files",
        "read_file",
        "write_file",
        "apply_patch",
        "grep_search",
        "run_shell",
        "exec_command",
        "write_stdin",
        "close_command_session",
        "list_tasks",
        "list_jobs",
        "get_job",
        "remove_file",
    ]

    actual = {s["function"]["name"] for s in resolve_tool_schemas(mock_executor)}
    assert actual == {
        "list_files",
        "read_file",
        "write_file",
        "apply_patch",
        "grep_search",
        "run_shell",
        "exec_command",
        "write_stdin",
        "close_command_session",
        "remove_file",
    }


def test_resolve_tool_schemas_hides_blocked_tools_from_active_mode():
    """Verifica que Test resolve tool schemas hides blocked tools from active mode."""
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(db_path="/tmp/tasks.db")
    mock_executor.policy = SimpleNamespace(
        blocked_tools=["run_shell", "exec_command", "apply_patch"]
    )
    mock_executor.is_delegate_available.return_value = True
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]

    actual = {s["function"]["name"] for s in resolve_tool_schemas(mock_executor)}
    assert "run_shell" not in actual
    assert "exec_command" not in actual
    assert "apply_patch" not in actual
    assert "read_file" in actual
    assert "list_files" in actual


def test_resolve_tool_schemas_honors_active_mode_allowlist():
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(db_path="/tmp/tasks.db")
    mock_executor.policy = SimpleNamespace(
        blocked_tools=[], allowed_tools=["read_file", "grep_search"]
    )
    mock_executor.is_delegate_available.return_value = True
    mock_executor.registry.names.return_value = [
        schema["function"]["name"] for schema in TOOL_SCHEMAS
    ]

    actual = {
        schema["function"]["name"] for schema in resolve_tool_schemas(mock_executor)
    }

    assert actual == {"read_file", "grep_search"}


def test_resolve_tool_schemas_hides_delegate_when_not_bound():
    """Verifica que Test resolve tool schemas hides call agent when not bound."""
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(db_path="/tmp/tasks.db")
    mock_executor.policy = SimpleNamespace(blocked_tools=[])
    mock_executor.is_delegate_available.return_value = False
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]

    actual = {s["function"]["name"] for s in resolve_tool_schemas(mock_executor)}
    assert "delegate_task" not in actual
    assert "list_agents" not in actual


def test_resolve_tool_schemas_hides_tasks_when_not_bound():
    """Oculta criação de tasks quando o serviço da aplicação não foi ligado."""
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        workspace=SimpleNamespace(tasks_db="/tmp/tasks.db")
    )
    mock_executor.policy = SimpleNamespace(blocked_tools=[])
    mock_executor.is_delegate_available.return_value = True
    mock_executor.is_tasks_available.return_value = False
    mock_executor.registry.names.return_value = [
        schema["function"]["name"] for schema in TOOL_SCHEMAS
    ]

    actual = {
        schema["function"]["name"] for schema in resolve_tool_schemas(mock_executor)
    }

    assert "create_task" not in actual
    assert "list_tasks" in actual


def test_required_args_are_lists():
    """Verifica que Test required args are lists."""
    for schema in TOOL_SCHEMAS:
        params = schema["function"]["parameters"]
        assert isinstance(params.get("required"), list), (
            f"'required' deve ser lista em: {schema['function']['name']}"
        )


# ---------------------------------------------------------------------------
# Testes de _strip_thinking
# ---------------------------------------------------------------------------


def test_strip_thinking_removes_block():
    """Verifica que Test strip thinking removes block."""
    text = "<think>raciocínio interno</think>Resposta final."
    assert _strip_thinking(text) == "Resposta final."


def test_strip_thinking_multiline():
    """Verifica que Test strip thinking multiline."""
    text = "<think>\nlinha 1\nlinha 2\n</think>\nResposta."
    assert _strip_thinking(text) == "Resposta."


def test_strip_thinking_no_block():
    """Verifica que Test strip thinking no block."""
    text = "Resposta sem bloco think."
    assert _strip_thinking(text) == text


def test_strip_thinking_multiple_blocks():
    """Verifica que Test strip thinking multiple blocks."""
    text = "<think>a</think>Texto<think>b</think>Final"
    assert _strip_thinking(text) == "TextoFinal"


def test_strip_thinking_removes_unclosed_case_insensitive_block():
    """Reasoning truncado não pode vazar quando falta a tag de fechamento."""
    assert _strip_thinking("Resposta.\n<THINKING>segredo interno") == "Resposta."


def test_sanitize_assistant_text_preserves_function_like_text():
    """Verifica que Test sanitize assistant text preserves function like text."""
    text = "<think>x</think></function>\nResposta final\n</tool_call>"
    assert _sanitize_assistant_text(text) == "</function>\nResposta final\n</tool_call>"


def test_run_sends_quimera_current_turn_as_final_user_message_to_openai_api():
    """Verifica que Test run sends quimera current turn as final user message to openai api."""
    driver, mock_client = _make_driver()
    _setup_stream(mock_client, [_make_chunk(content="ok")])
    prompt = (
        '<recent_conversation title="Conversa recente">\n'
        "USER: Leia o README\n"
        "</recent_conversation>\n"
        '<current_turn title="Pedido atual de >>>">\n'
        "Liste arquivos atuais\n"
        "</current_turn>"
    )

    result = driver.run(_rendered(prompt), tool_executor=None)

    assert result == "ok"
    messages = mock_client.chat.completions.create.call_args[1]["messages"]
    assert messages[-1] == {"role": "user", "content": "Liste arquivos atuais"}
    assert "Leia o README" in messages[-2]["content"]


def test_base_driver_restores_recent_conversation_roles():
    """O driver genérico também restaura papéis reais do histórico.

    Sem o split, a conversa inteira chega achatada em um único bloco user e o
    modelo nunca vê as próprias falas no papel assistant — fonte de confusão
    de identidade em salas multiagente.
    """
    driver, _mock_client = _make_driver()
    prompt = _rendered(
        '<header title="Identificação">\n'
        "Você é deepseek-v4.\nUsuário humano: ALEX\n"
        "</header>\n"
        '<recent_conversation title="Conversa recente">\n'
        "[ALEX]: pedido anterior\n[DEEPSEEK-V4]: resposta anterior\n"
        "</recent_conversation>\n"
        '<current_turn title="Pedido atual de ALEX">continue</current_turn>'
    )

    messages = driver._build_messages_from_prompt(prompt)

    assert [message["role"] for message in messages] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert messages[2]["content"] == "resposta anterior"


def test_prune_tool_loop_messages_keeps_head_and_recent_tail():
    """Verifica que Test prune tool loop messages keeps head and recent tail."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
    ]
    for i in range(_MAX_TOOL_LOOP_MESSAGES + 6):
        if i % 2 == 0:
            messages.append(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call_{i}",
                            "type": "function",
                            "function": {"name": "foo", "arguments": "{}"},
                        }
                    ],
                }
            )
        else:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": f"call_{i - 1}",
                    "content": f"result_{i - 1}",
                }
            )

    pruned = _prune_tool_loop_messages(messages)

    assert len(pruned) <= _MAX_TOOL_LOOP_MESSAGES
    assert pruned[:2] == messages[:2]
    # Pares removidos ficam registrados no ledger logo após o prefixo.
    ledger = pruned[2]
    assert ledger["role"] == "user"
    assert ledger["content"].startswith(openai_compat_module._LEDGER_HEADER)
    assert "foo(" in ledger["content"]
    # The tail should contain the most recent valid pairs
    assert all(msg.get("role") in {"assistant", "tool"} for msg in pruned[3:])
    # A cauda termina no par mais recente do histórico original.
    assert pruned[-1]["tool_call_id"] == messages[-1]["tool_call_id"]
    # Verify invariant: every tool has a matching assistant tool_call
    for index, msg in enumerate(pruned[3:], start=3):
        if msg.get("role") != "tool":
            continue
        assert index > 0
        previous = pruned[index - 1]
        if previous.get("role") == "tool":
            previous = pruned[index - 2]
        assert previous.get("role") == "assistant"
        assert previous.get("tool_calls")
        tool_ids = {call.get("id") for call in previous["tool_calls"]}
        assert msg.get("tool_call_id") in tool_ids


def test_prune_tool_loop_messages_preserves_assistant_for_multi_tool_results():
    """Verifica que Test prune tool loop messages preserves assistant for multi tool results."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
    ]
    for i in range(6):
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": f"call_{i}_a"}, {"id": f"call_{i}_b"}],
            }
        )
        messages.append(
            {"role": "tool", "tool_call_id": f"call_{i}_a", "content": '{"ok": true}'}
        )
        messages.append(
            {"role": "tool", "tool_call_id": f"call_{i}_b", "content": '{"ok": true}'}
        )

    pruned = _prune_tool_loop_messages(messages)

    assert pruned[:2] == messages[:2]
    assert len(pruned) <= len(messages)

    for index, msg in enumerate(pruned):
        if msg.get("role") != "tool":
            continue
        assert index > 0
        previous = pruned[index - 1]
        if previous.get("role") == "tool":
            previous = pruned[index - 2]
        assert previous.get("role") == "assistant"
        assert previous.get("tool_calls")


def test_prune_tool_loop_messages_caps_oversized_final_tool_segment():
    """Verifica que Test prune tool loop messages caps oversized final tool segment."""
    total_calls = _MAX_TOOL_LOOP_MESSAGES
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": f"call_{i}"} for i in range(total_calls)],
        },
    ]
    messages.extend(
        {"role": "tool", "tool_call_id": f"call_{i}", "content": '{"ok": true}'}
        for i in range(total_calls)
    )

    pruned = _prune_tool_loop_messages(messages)

    assert len(pruned) == _MAX_TOOL_LOOP_MESSAGES
    assert pruned[:2] == messages[:2]
    assert pruned[2]["role"] == "assistant"

    retained_tool_ids = [msg["tool_call_id"] for msg in pruned[3:]]
    expected_kept_count = _MAX_TOOL_LOOP_MESSAGES - 3
    expected_start = total_calls - expected_kept_count
    assert retained_tool_ids == [
        f"call_{i}" for i in range(expected_start, total_calls)
    ]
    assert [call["id"] for call in pruned[2]["tool_calls"]] == retained_tool_ids


# ---------------------------------------------------------------------------
# Testes de invariantes do _prune_tool_loop_messages
# ---------------------------------------------------------------------------


def test_prune_tool_loop_messages_removes_orphan_tool():
    """Tool messages without preceding assistant with matching tool_call_id are removed."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
        {"role": "tool", "tool_call_id": "call_1", "content": "result"},
    ]
    pruned = _prune_tool_loop_messages(messages)
    assert len(pruned) == 2
    assert pruned[0]["role"] == "system"
    assert pruned[1]["role"] == "user"


def test_prune_tool_loop_messages_removes_assistant_without_tool_results():
    """Assistant with tool_calls but no matching tool results is removed."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "foo", "arguments": "{}"},
                }
            ],
        },
    ]
    pruned = _prune_tool_loop_messages(messages)
    assert len(pruned) == 2
    assert pruned[0]["role"] == "system"
    assert pruned[1]["role"] == "user"


def test_prune_tool_loop_messages_filters_mismatched_tool_calls():
    """Assistant tool_calls without corresponding tool results are filtered out."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_a",
                    "type": "function",
                    "function": {"name": "foo", "arguments": "{}"},
                },
                {
                    "id": "call_b",
                    "type": "function",
                    "function": {"name": "bar", "arguments": "{}"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_a", "content": "result_a"},
    ]
    pruned = _prune_tool_loop_messages(messages)
    assert len(pruned) == 4
    assistant = pruned[2]
    assert assistant["role"] == "assistant"
    assert len(assistant["tool_calls"]) == 1
    assert assistant["tool_calls"][0]["id"] == "call_a"
    assert pruned[3]["role"] == "tool"
    assert pruned[3]["tool_call_id"] == "call_a"


def test_prune_tool_loop_messages_removes_orphan_tool_after_regular_assistant():
    """Tool órfã é removida; assistant de conversa (sem tool_calls) é preservado."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
        {"role": "assistant", "content": "just text"},
        {"role": "tool", "tool_call_id": "call_1", "content": "result"},
    ]
    pruned = _prune_tool_loop_messages(messages)
    assert len(pruned) == 3
    assert pruned[0]["role"] == "system"
    assert pruned[1]["role"] == "user"
    assert pruned[2] == {"role": "assistant", "content": "just text"}


def test_prune_tool_loop_messages_keeps_only_complete_pairs():
    """Only complete (assistant + tool results) pairs are kept; incomplete pairs dropped."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "foo", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "result1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "bar", "arguments": "{}"},
                }
            ],
        },
        # missing tool result for call_2
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_3",
                    "type": "function",
                    "function": {"name": "baz", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_3", "content": "result3"},
    ]
    pruned = _prune_tool_loop_messages(messages)
    # Should keep system, user, pair1 (assistant+tool), pair3 (assistant+tool)
    # pair2 is incomplete (no tool result) so dropped entirely
    assert len(pruned) == 6
    assert pruned[0]["role"] == "system"
    assert pruned[1]["role"] == "user"
    assert pruned[2]["role"] == "assistant"
    assert pruned[2]["tool_calls"][0]["id"] == "call_1"
    assert pruned[3]["role"] == "tool"
    assert pruned[3]["tool_call_id"] == "call_1"
    assert pruned[4]["role"] == "assistant"
    assert pruned[4]["tool_calls"][0]["id"] == "call_3"
    assert pruned[5]["role"] == "tool"
    assert pruned[5]["tool_call_id"] == "call_3"


def test_prune_tool_loop_messages_enforces_invariants_within_limit():
    """_clean_message_sequence enforces invariants even when under message limit."""
    from quimera.runtime.drivers.openai_compat import _clean_message_sequence

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
        {"role": "tool", "tool_call_id": "orphan", "content": "result"},  # orphan
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_a",
                    "type": "function",
                    "function": {"name": "foo", "arguments": "{}"},
                }
            ],
        },
        # no tool result for call_a
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_b",
                    "type": "function",
                    "function": {"name": "bar", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_b", "content": "result_b"},
    ]
    pruned = _clean_message_sequence(messages)
    # Should keep system, user, and only the complete pair (call_b)
    assert len(pruned) == 4
    assert pruned[0]["role"] == "system"
    assert pruned[1]["role"] == "user"
    assert pruned[2]["role"] == "assistant"
    assert pruned[2]["tool_calls"][0]["id"] == "call_b"
    assert pruned[3]["role"] == "tool"
    assert pruned[3]["tool_call_id"] == "call_b"


def test_prune_tool_loop_messages_preserves_invariant_every_tool_has_assistant():
    """Invariant: every tool message has a preceding assistant with matching tool_call_id."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
    ]
    for i in range(15):
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "foo", "arguments": "{}"},
                    }
                ],
            }
        )
        messages.append(
            {"role": "tool", "tool_call_id": f"call_{i}", "content": f"result_{i}"}
        )
    # Add some invalid messages
    messages.append(
        {"role": "tool", "tool_call_id": "orphan", "content": "orphan_result"}
    )
    messages.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "no_result",
                    "type": "function",
                    "function": {"name": "baz", "arguments": "{}"},
                }
            ],
        }
    )

    pruned = _prune_tool_loop_messages(messages)

    # Verify invariant holds for all tool messages
    for index, msg in enumerate(pruned):
        if msg.get("role") != "tool":
            continue
        assert index > 0, "Tool message cannot be first"
        previous = pruned[index - 1]
        if previous.get("role") == "tool":
            previous = pruned[index - 2]
        assert previous.get("role") == "assistant", (
            f"Tool {msg['tool_call_id']} not preceded by assistant"
        )
        assert previous.get("tool_calls"), "Assistant has no tool_calls"
        tool_ids = {call.get("id") for call in previous["tool_calls"]}
        assert msg.get("tool_call_id") in tool_ids, (
            f"Tool {msg['tool_call_id']} not in assistant's tool_calls"
        )


def test_prune_tool_loop_messages_preserves_invariant_every_tool_call_has_result():
    """Invariant: every assistant tool_call has a corresponding tool result."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
    ]
    for i in range(15):
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "foo", "arguments": "{}"},
                    }
                ],
            }
        )
        messages.append(
            {"role": "tool", "tool_call_id": f"call_{i}", "content": f"result_{i}"}
        )
    # Add assistant with tool_call but no result
    messages.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "no_result",
                    "type": "function",
                    "function": {"name": "baz", "arguments": "{}"},
                }
            ],
        }
    )

    pruned = _prune_tool_loop_messages(messages)

    # Verify invariant holds for all assistant messages
    for msg in pruned:
        if msg.get("role") != "assistant":
            continue
        if not msg.get("tool_calls"):
            continue
        tool_call_ids = {call.get("id") for call in msg["tool_calls"]}
        # Find corresponding tool results
        result_ids = set()
        for m in pruned:
            if m.get("role") == "tool":
                result_ids.add(m.get("tool_call_id"))
        for tcid in tool_call_ids:
            assert tcid in result_ids, f"Assistant tool_call {tcid} has no tool result"


def test_prune_tool_loop_messages_caps_aggregate_characters_without_orphans():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
    ]
    for index in range(12):
        call_id = f"call_{index}"
        messages.extend(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "read_file", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": "x" * 30_000,
                },
            ]
        )

    pruned = _prune_tool_loop_messages(messages)

    serialized_size = sum(
        len(json.dumps(message, ensure_ascii=False, default=str)) for message in pruned
    )
    assert serialized_size <= _MAX_TOOL_LOOP_CHARS
    # Nenhum par é removido: os antigos são compactados com marcador,
    # preservando a memória do que já foi executado.
    assert len(pruned) == len(messages)
    tool_messages = [m for m in pruned if m.get("role") == "tool"]
    assert any(
        m["content"].endswith(openai_compat_module._COMPACTION_NOTE)
        for m in tool_messages
    )
    # Os pares mais recentes permanecem com conteúdo integral.
    assert tool_messages[-1]["content"] == "x" * 30_000
    for index, message in enumerate(pruned):
        if message.get("role") != "tool":
            continue
        assistant = pruned[index - 1]
        assert assistant["role"] == "assistant"
        assert message["tool_call_id"] in {
            call["id"] for call in assistant["tool_calls"]
        }


def test_clean_message_sequence_preserves_interleaved_conversation():
    """Regressão: histórico com papéis reais (codexcloud) não perde a conversa.

    Antes, tudo após o primeiro assistant de conversa era descartado na
    reconstrução head+pares — inclusive o turno atual do usuário.
    """
    from quimera.runtime.drivers.openai_compat import _clean_message_sequence

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "primeira pergunta"},
        {"role": "assistant", "content": "primeira resposta"},
        {"role": "user", "content": "turno atual"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "resultado"},
    ]
    assert _clean_message_sequence(messages) == messages
    assert _prune_tool_loop_messages(messages) == messages


def test_prune_compacts_old_pairs_and_keeps_recent_window_full():
    """Pares antigos são compactados com marcador; janela recente fica integral."""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
    ]
    for i in range(12):
        messages.append(
            {
                "role": "assistant",
                "content": "análise " * 1000,
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": f"f{i}.py"}),
                        },
                    }
                ],
            }
        )
        messages.append(
            {"role": "tool", "tool_call_id": f"call_{i}", "content": "y" * 30_000}
        )

    pruned = _prune_tool_loop_messages(messages)

    # Nenhum par é removido; os antigos são compactados.
    assert len(pruned) == len(messages)
    tool_messages = [m for m in pruned if m.get("role") == "tool"]
    oldest_tool = tool_messages[0]
    assert oldest_tool["content"].startswith("y" * 100)
    assert oldest_tool["content"].endswith(openai_compat_module._COMPACTION_NOTE)
    assert len(oldest_tool["content"]) < 1_000
    assert tool_messages[-1]["content"] == "y" * 30_000
    # tool_calls (a memória do que foi feito) permanecem íntegros no par compactado.
    old_assistant = pruned[2]
    assert old_assistant["tool_calls"][0]["function"]["arguments"] == json.dumps(
        {"path": "f0.py"}
    )
    # Idempotência: compactar de novo não muda nada.
    assert _prune_tool_loop_messages(pruned) == pruned


def test_prune_records_dropped_calls_in_ledger_and_accumulates():
    """Pares removidos entram no ledger e o ledger sobrevive a novas podas."""

    def _pair(i):
        return [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {
                            "name": "grep_search",
                            "arguments": json.dumps(
                                {"q": f"padrão-{i}"}, ensure_ascii=False
                            ),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": f"call_{i}", "content": "ok"},
        ]

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
    ]
    for i in range(130):
        messages.extend(_pair(i))

    pruned = _prune_tool_loop_messages(messages)

    assert len(pruned) <= _MAX_TOOL_LOOP_MESSAGES
    ledger = pruned[2]
    assert ledger["role"] == "user"
    assert ledger["content"].startswith(openai_compat_module._LEDGER_HEADER)
    assert "padrão-0" in ledger["content"]
    assert pruned[-1]["tool_call_id"] == "call_129"

    extended = list(pruned)
    for i in range(130, 140):
        extended.extend(_pair(i))
    repruned = _prune_tool_loop_messages(extended)

    ledger2 = repruned[2]
    assert ledger2["content"].startswith(openai_compat_module._LEDGER_HEADER)
    # Entradas antigas do ledger são preservadas e as novas remoções acumulam.
    assert "padrão-0" in ledger2["content"]
    assert "padrão-12" in ledger2["content"]
    assert repruned[-1]["tool_call_id"] == "call_139"


def test_prune_tool_loop_messages_honors_custom_budget():
    """Um orçamento maior mantém intacto o que o default já podaria (e vice-versa)."""
    messages = [{"role": "user", "content": "user"}]
    for i in range(4):
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "foo", "arguments": "{}"},
                    }
                ],
            }
        )
        messages.append(
            {"role": "tool", "tool_call_id": f"call_{i}", "content": "x" * 400}
        )

    # Dentro do orçamento default nada muda.
    assert _prune_tool_loop_messages(list(messages)) == messages

    tight = ToolLoopBudget(max_messages=5, max_chars=1_200, recent_window_chars=600)
    pruned = _prune_tool_loop_messages(list(messages), tight)

    assert len(pruned) <= tight.max_messages
    ledger = pruned[1]
    assert ledger["content"].startswith(openai_compat_module._LEDGER_HEADER)
    assert pruned[-1]["tool_call_id"] == "call_3"


def test_driver_loop_budget_defaults_and_override():
    custom = ToolLoopBudget(
        max_messages=480,
        max_chars=720_000,
        recent_window_chars=360_000,
        max_tool_result_chars=48_000,
    )
    with patch("quimera.runtime.drivers.openai_compat.OpenAI"):
        default_driver = OpenAICompatDriver(model="m", base_url="http://x")
        custom_driver = OpenAICompatDriver(
            model="m", base_url="http://x", loop_budget=custom
        )

    assert default_driver._loop_budget == ToolLoopBudget(
        max_messages=_MAX_TOOL_LOOP_MESSAGES,
        max_chars=_MAX_TOOL_LOOP_CHARS,
        max_tool_result_chars=_MAX_TOOL_RESULT_CHARS,
    )
    assert custom_driver._loop_budget == custom


def test_run_tool_budget_guidance_is_ephemeral_and_keeps_user_role_clean():
    """O budget aparece no início, sem virar histórico nem mensagem user."""
    driver, mock_client = _make_driver()
    responses = iter(
        [
            _make_streaming_response(
                content="",
                tool_calls=[_make_tool_call("call_a", "run_shell", '{"command":"ls"}')],
            ),
            _make_streaming_response(content="Done.", tool_calls=None),
        ]
    )
    observed = []

    def side_effect(*args, **kwargs):
        observed.append([dict(m) for m in kwargs["messages"]])
        return next(responses)

    mock_client.chat.completions.create.side_effect = side_effect
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="run_shell", content="file.py"
    )

    driver.run(_prompt("liste arquivos"), tool_executor=mock_executor)

    assert len(observed) == 2
    assert "Orçamento de ferramentas:" in observed[0][0]["content"]
    assert "256 rodadas" in observed[0][0]["content"]
    assert "Orçamento de ferramentas:" not in json.dumps(
        observed[1],
        ensure_ascii=False,
    )
    for messages in observed:
        assert [
            message["content"] for message in messages if message.get("role") == "user"
        ] == ["liste arquivos"]
        serialized = json.dumps(messages, ensure_ascii=False)
        assert "max_model_requests" not in serialized
        assert "remaining_model_requests" not in serialized


def test_run_tool_budget_guidance_appears_at_start_middle_and_final_stretch():
    """O runtime apresenta o limite três vezes, sem repetir a cada request."""
    driver, mock_client = _make_driver(max_model_requests=21)
    call_count = {"n": 0}

    def side_effect(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] <= 17:
            return _make_streaming_response(
                content="",
                tool_calls=[
                    _make_tool_call(
                        f"call_{call_count['n']}",
                        "run_shell",
                        json.dumps({"command": f"ls {call_count['n']}"}),
                    )
                ],
            )
        return _make_streaming_response(content="Done.", tool_calls=None)

    mock_client.chat.completions.create.side_effect = side_effect
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="run_shell", content="ok"
    )

    result = driver.run(_prompt("investigue"), tool_executor=mock_executor)

    assert result == "Done."
    guidance_by_hop = {
        index: call.kwargs["messages"][0]["content"]
        for index, call in enumerate(mock_client.chat.completions.create.call_args_list)
        if "orçamento de ferramentas" in call.kwargs["messages"][0]["content"].lower()
    }
    assert set(guidance_by_hop) == {0, 10, 16}
    assert "até 20 rodadas" in guidance_by_hop[0]
    assert "10 de 20 rodadas" in guidance_by_hop[10]
    assert "restam 4 de 20 rodadas" in guidance_by_hop[16]
    assert "max_model_requests" not in json.dumps(
        mock_client.chat.completions.create.call_args_list,
        default=str,
    )


def test_run_marks_repeated_identical_tool_call():
    """Chamada idêntica a uma anterior ganha runtime_note apontando o hop original."""
    driver, mock_client = _make_driver()
    responses = iter(
        [
            _make_streaming_response(
                content="",
                tool_calls=[_make_tool_call("call_1", "read_file", '{"path":"x.py"}')],
            ),
            _make_streaming_response(
                content="",
                tool_calls=[_make_tool_call("call_2", "read_file", '{"path":"x.py"}')],
            ),
            _make_streaming_response(content="Done.", tool_calls=None),
        ]
    )
    mock_client.chat.completions.create.side_effect = lambda *a, **k: next(responses)
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="read_file", content="conteúdo"
    )

    driver.run(_prompt("leia x.py duas vezes"), tool_executor=mock_executor)

    final_messages = mock_client.chat.completions.create.call_args[1]["messages"]
    tool_messages = [m for m in final_messages if m.get("role") == "tool"]
    first_payload = json.loads(tool_messages[0]["content"])
    second_payload = json.loads(tool_messages[1]["content"])
    assert "runtime_note" not in first_payload
    assert "hop 0" in second_payload["runtime_note"]


# ---------------------------------------------------------------------------
# Testes de OpenAICompatDriver.__init__
# ---------------------------------------------------------------------------


def test_driver_init_missing_openai_raises():
    """Verifica que Test driver init missing openai raises."""
    import quimera.runtime.drivers.openai_compat as mod

    with patch.object(mod, "OpenAI", None):
        with pytest.raises(ImportError, match="openai"):
            OpenAICompatDriver(model="m", base_url="http://localhost")


def test_driver_init_success():
    """Verifica que Test driver init success."""
    driver, _ = _make_driver()
    assert driver.model == "qwen3-coder:30b"


# ---------------------------------------------------------------------------
# Testes de _chat — resposta simples (sem tool calls)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Testes de _chat_streaming (sem ferramentas)
# ---------------------------------------------------------------------------


def test_chat_simple_response():
    """Verifica que Test chat simple response."""
    driver, mock_client = _make_driver()
    chunks = [
        _make_chunk(content="Olá "),
        _make_chunk(content="mundo!"),
        _make_chunk(content=None),
    ]
    _setup_stream(mock_client, chunks)

    text, tool_calls = driver._chat([{"role": "user", "content": "oi"}], tools=[])
    assert text == "Olá mundo!"
    assert tool_calls == []


def test_chat_empty_choices_ignored():
    """Verifica que Test chat empty choices ignored."""
    driver, mock_client = _make_driver()
    empty_chunk = SimpleNamespace(choices=[])
    _setup_stream(mock_client, [empty_chunk, _make_chunk(content="ok")])

    text, tool_calls = driver._chat([], tools=[])
    assert text == "ok"
    assert tool_calls == []


def test_chat_no_tools_uses_streaming():
    """Verifica que Test chat no tools uses streaming."""
    driver, mock_client = _make_driver()
    _setup_stream(mock_client, [_make_chunk(content="resposta")])

    driver._chat([{"role": "user", "content": "x"}], tools=[])

    call_kwargs = mock_client.chat.completions.create.call_args[1]
    assert call_kwargs["stream"] is True
    assert "tools" not in call_kwargs
    assert "tool_choice" not in call_kwargs


def test_chat_streaming_closes_stream_when_cancelled():
    """Cancelamento fecha a resposta HTTP para devolver a conexão ao pool."""
    driver, mock_client = _make_driver()

    class ClosableStream:
        def __init__(self):
            self.close = MagicMock()

        def __iter__(self):
            return iter([_make_chunk(content="não deve ser consumido")])

    stream = ClosableStream()
    mock_client.chat.completions.create.return_value = stream
    cancel_event = threading.Event()
    cancel_event.set()

    text, tool_calls = driver._chat_streaming([], cancel_event=cancel_event)

    assert text == ""
    assert tool_calls == []
    stream.close.assert_called_once_with()


def test_chat_streaming_supports_structured_diff_chunks():
    """Verifica que Test chat streaming supports structured diff chunks."""
    driver, mock_client = _make_driver()
    chunks = [
        _make_chunk(diff={"op": "replace", "text": "abc"}),
        _make_chunk(diff={"op": "add", "text": "def"}),
    ]
    _setup_stream(mock_client, chunks)
    received = []

    text, tool_calls = driver._chat(
        [{"role": "user", "content": "oi"}],
        tools=[],
        on_text_chunk=received.append,
    )

    assert text == "abcdef"
    assert tool_calls == []
    assert received == [
        {"text": "", "diff": [{"op": "replace", "text": "abc"}]},
        {"text": "", "diff": [{"op": "add", "text": "def"}]},
    ]


def test_chat_streaming_activity_ignores_keepalive_and_empty_chunks():
    """Keepalive/role-only não conta como atividade; conteúdo real conta."""
    driver, mock_client = _make_driver()
    empty_choices = SimpleNamespace(choices=[])
    role_only = SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(role="assistant"))]
    )
    _setup_stream(
        mock_client,
        [
            empty_choices,
            role_only,
            _make_chunk(content=None),
            _make_chunk(content="Olá"),
            _make_chunk(reasoning="pensando"),
            _make_chunk(
                tool_calls=[
                    _make_tool_call_delta(
                        0,
                        tc_id="call_1",
                        name="read_file",
                        arguments='{"path":"x.py"}',
                    )
                ]
            ),
        ],
    )
    activity = []
    received = []

    text, tool_calls = driver._openai_chat_streaming(
        [],
        on_text_chunk=received.append,
        on_activity=lambda: activity.append(1),
    )

    assert text == "Olá"
    assert tool_calls and tool_calls[0]["name"] == "read_file"
    # Apenas conteúdo, reasoning e delta de tool call contam — não os keepalives.
    assert len(activity) == 3


# ---------------------------------------------------------------------------
# Testes de streaming com ferramentas e reasoning
# ---------------------------------------------------------------------------


def test_chat_with_tools_uses_streaming():
    driver, mock_client = _make_driver()
    _setup_stream(mock_client, [_make_chunk(content="ok")])
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        workspace=SimpleNamespace(tasks_db="/tmp/tasks.db")
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]

    driver._chat(
        [{"role": "user", "content": "x"}], tools=resolve_tool_schemas(mock_executor)
    )

    call_kwargs = mock_client.chat.completions.create.call_args[1]
    assert call_kwargs["stream"] is True
    assert call_kwargs["tool_choice"] == "auto"
    assert call_kwargs["tools"] == TOOL_SCHEMAS
    assert "temperature" not in call_kwargs


def test_chat_with_tools_accumulates_fragmented_tool_calls():
    driver, mock_client = _make_driver()
    chunks = [
        _make_chunk(
            tool_calls=[_make_tool_call_delta(0, tc_id="call_abc", name="read_file")]
        ),
        _make_chunk(tool_calls=[_make_tool_call_delta(0, arguments='{"path":')]),
        _make_chunk(tool_calls=[_make_tool_call_delta(0, arguments='"app.py"}')]),
    ]
    _setup_stream(mock_client, chunks)

    text, tool_calls = driver._chat([], tools=TOOL_SCHEMAS)

    assert text == ""
    assert len(tool_calls) == 1
    assert tool_calls[0]["id"] == "call_abc"
    assert tool_calls[0]["name"] == "read_file"
    assert tool_calls[0]["arguments"] == {"path": "app.py"}
    assert tool_calls[0]["raw_arguments"] == '{"path":"app.py"}'
    assert tool_calls[0]["argument_error"] is None


def test_chat_with_tools_streams_reasoning_before_tool_call():
    driver, mock_client = _make_driver()
    chunks = [
        _make_chunk(reasoning_content="Vou inspecionar "),
        _make_chunk(reasoning_content="o arquivo."),
        _make_chunk(
            tool_calls=[
                _make_tool_call_delta(
                    0, tc_id="call_1", name="read_file", arguments='{"path":"app.py"}'
                )
            ]
        ),
    ]
    _setup_stream(mock_client, chunks)
    received = []

    text, tool_calls = driver._chat(
        [], tools=TOOL_SCHEMAS, on_text_chunk=received.append
    )

    assert text == ""
    assert [tc["name"] for tc in tool_calls] == ["read_file"]
    assert received == [
        "<think>Vou inspecionar ",
        "o arquivo.",
        "</think>",
    ]


def test_chat_with_tools_streams_reasoning_content_and_text_in_same_turn():
    driver, mock_client = _make_driver()
    chunks = [
        _make_chunk(reasoning="Penso primeiro."),
        _make_chunk(content="Resposta "),
        _make_chunk(content="final."),
    ]
    _setup_stream(mock_client, chunks)
    received = []

    text, tool_calls = driver._chat(
        [], tools=TOOL_SCHEMAS, on_text_chunk=received.append
    )

    assert text == "Resposta final."
    assert tool_calls == []
    assert received == ["<think>Penso primeiro.", "</think>", "Resposta ", "final."]


def test_chat_with_tools_invalid_json_records_validation_error():
    driver, mock_client = _make_driver()
    _setup_stream(
        mock_client,
        [
            _make_chunk(
                tool_calls=[
                    _make_tool_call_delta(
                        0, tc_id="x", name="run_shell", arguments="NOT_JSON"
                    )
                ]
            )
        ],
    )

    _, tool_calls = driver._chat([], tools=TOOL_SCHEMAS)

    assert tool_calls[0]["arguments"] == {}
    assert tool_calls[0]["raw_arguments"] == "NOT_JSON"
    assert isinstance(tool_calls[0]["argument_error"], ToolValidationError)


def test_chat_with_tools_no_tool_calls_in_response():
    driver, mock_client = _make_driver()
    _setup_stream(
        mock_client, [_make_chunk(content="</function>\nSó texto, sem ferramentas.")]
    )

    text, tool_calls = driver._chat([], tools=TOOL_SCHEMAS)

    assert text == "</function>\nSó texto, sem ferramentas."
    assert tool_calls == []


def test_chat_with_tools_ignores_textual_function_like_tool_call():
    driver, mock_client = _make_driver()
    textual = "<function=read_file><parameter=path>secret.txt</function>"
    _setup_stream(mock_client, [_make_chunk(content=textual)])

    text, tool_calls = driver._chat([], tools=TOOL_SCHEMAS)

    assert text == textual
    assert tool_calls == []


# ---------------------------------------------------------------------------
# Testes de _execute_tool
# ---------------------------------------------------------------------------


def test_execute_tool_success():
    """Verifica que Test execute tool success."""
    driver, _ = _make_driver()
    mock_executor = MagicMock()
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="read_file", content="conteúdo"
    )

    tc = {"id": "c1", "name": "read_file", "arguments": {"path": "app.py"}}
    result = driver._execute_tool(tc, mock_executor)

    assert result.ok is True
    assert result.content == "conteúdo"
    called_with: ToolCall = mock_executor.execute.call_args[0][0]
    assert called_with.name == "read_file"
    assert called_with.arguments == {"path": "app.py"}
    assert called_with.call_id == "c1"


def test_execute_tool_includes_gateway_run_id_in_trusted_context():
    """Tools nativas recebem a identidade estável da execução do agente."""
    driver, _ = _make_driver()
    mock_executor = MagicMock()
    mock_executor.execute.return_value = ToolResult(
        ok=True,
        tool_name="read_file",
        content="conteúdo",
    )

    tc = {"id": "c-run", "name": "read_file", "arguments": {"path": "app.py"}}
    driver._execute_tool(
        tc,
        mock_executor,
        agent_name="opencode",
        run_id="agentrun:stable",
    )

    called_with: ToolCall = mock_executor.execute.call_args.args[0]
    trusted_context = called_with.metadata["trusted_context"]
    assert trusted_context.agent_name == "opencode"
    assert trusted_context.run_id == "agentrun:stable"


def test_execute_tool_forwards_progress_callback():
    """Tool calls nativas devem propagar o callback de progresso para o executor."""
    driver, _ = _make_driver()
    mock_executor = MagicMock()
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="read_file", content="ok"
    )
    progress_callback = MagicMock()

    tc = {"id": "c-progress", "name": "read_file", "arguments": {"path": "x.py"}}
    result = driver._execute_tool(
        tc, mock_executor, progress_callback=progress_callback
    )

    assert result.ok is True
    mock_executor.execute.assert_called_once()
    assert (
        mock_executor.execute.call_args.kwargs["progress_callback"] is progress_callback
    )


def test_execute_tool_exception_returns_error_result():
    """Verifica que Test execute tool exception returns error result."""
    driver, _ = _make_driver()
    mock_executor = MagicMock()
    mock_executor.execute.side_effect = RuntimeError("boom")

    tc = {"id": "c2", "name": "run_shell", "arguments": {"command": "ls"}}
    result = driver._execute_tool(tc, mock_executor)

    assert result.ok is False
    assert "boom" in result.error


# ---------------------------------------------------------------------------
# Testes de run() — loop completo
# ---------------------------------------------------------------------------


def test_run_simple_response_no_tools():
    """Verifica que Test run simple response no tools."""
    driver, mock_client = _make_driver()
    _setup_stream(mock_client, [_make_chunk(content="Resposta simples")])

    result = driver.run(_prompt(), tool_executor=None)
    assert result == "Resposta simples"


def test_run_strips_thinking_block():
    """Verifica que Test run strips thinking block."""
    driver, mock_client = _make_driver()
    _setup_stream(mock_client, [_make_chunk(content="<think>thinking</think>Resposta")])

    result = driver.run(_prompt(), tool_executor=None)
    assert result == "Resposta"


def test_run_preserves_function_like_text_in_final_response():
    """Verifica que Test run preserves function like text in final response."""
    driver, mock_client = _make_driver()
    _setup_stream(
        mock_client, [_make_chunk(content="</function>Resposta final</tool_call>")]
    )

    result = driver.run(_prompt(), tool_executor=None)
    assert result == "</function>Resposta final</tool_call>"


def test_run_tools_system_prompt_keeps_user_role_for_real_request_only():
    """Guidance interno é system; user permanece reservado ao pedido real."""
    driver, mock_client = _make_driver()
    mock_client.chat.completions.create.return_value = _make_streaming_response(
        content="ok", tool_calls=None
    )
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        workspace_root="/tmp/workspace", db_path=None
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]

    driver.run(_prompt(), tool_executor=mock_executor)

    messages = mock_client.chat.completions.create.call_args[1]["messages"]
    budget_message = messages[0]
    system_message = messages[1]
    user_messages = [message for message in messages if message["role"] == "user"]
    assert budget_message["role"] == "system"
    assert "Orçamento de ferramentas:" in budget_message["content"]
    assert system_message["role"] == "system"
    assert "não repita o mesmo payload inválido" in system_message["content"]
    assert "Use as ferramentas disponíveis" in system_message["content"]
    assert "Workspace raiz: /tmp/workspace." not in system_message["content"]
    assert user_messages == [{"role": "user", "content": "prompt"}]
    assert messages[-1] == {"role": "user", "content": "prompt"}
    serialized = json.dumps(messages, ensure_ascii=False)
    assert "max_model_requests" not in serialized
    tool_names = {
        tool["function"]["name"]
        for tool in mock_client.chat.completions.create.call_args[1]["tools"]
    }
    assert tool_names == {
        "list_files",
        "read_file",
        "write_file",
        "replace_text",
        "apply_patch",
        "grep_search",
        "inspect_symbols",
        "search_tools",
        "run_shell",
        "exec_command",
        "write_stdin",
        "poll_command_session",
        "close_command_session",
        "save_memory",
        "retrieve_memory",
        "delete_memory",
        "list_memory_namespaces",
        "remove_file",
        "search_web",
        "fetch_webpage",
        "send_http_request",
        "delegate_task",
        "list_agents",
        "write_todos",
        "list_todos",
        "ask_user",
        "update_shared_state",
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
        "list_host_processes",
        "inspect_host_process",
        "sample_host_process",
        "get_host_memory",
        "capture_tui_screenshot",
        "get_git_status",
        "get_git_log",
        "get_git_diff",
        "list_git_branches",
        "fetch_git_remote",
        "stage_git_files",
        "create_git_commit",
        "checkout_git_branch",
        "push_git_commits",
    }


def test_run_returns_none_on_empty_response():
    """Verifica que Test run returns none on empty response."""
    driver, mock_client = _make_driver()
    _setup_stream(mock_client, [_make_chunk(content=None)])

    result = driver.run(_prompt(), tool_executor=None)
    assert result is None


def test_run_tool_loop_one_hop():
    """Modelo chama read_file via streaming, recebe resultado e responde no stream seguinte."""
    driver, mock_client = _make_driver()

    tc_id = "call_1"
    tc = _make_tool_call(tc_id, "read_file", '{"path":"x.py"}')
    # 1ª chamada: streaming com tool call
    resp_1 = _make_streaming_response(content="", tool_calls=[tc])
    # 2ª chamada: streaming sem tool calls (resposta final)
    resp_2 = _make_streaming_response(
        content="Arquivo lido com sucesso.", tool_calls=None
    )
    mock_client.chat.completions.create.side_effect = [resp_1, resp_2]

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="read_file", content="conteúdo do arquivo"
    )

    result = driver.run(_prompt("leia o arquivo x.py"), tool_executor=mock_executor)
    assert result == "Arquivo lido com sucesso."
    assert mock_executor.execute.call_count == 1
    executed_call: ToolCall = mock_executor.execute.call_args.args[0]
    assert executed_call.metadata["trusted_context"].run_id.startswith("native-openai:")
    assert mock_client.chat.completions.create.call_count == 2


def test_run_parallelizes_safe_tool_batch_and_preserves_protocol_order(tmp_path):
    """Reads run concurrently, inherit thread context and return in model order."""
    (tmp_path / "slow.py").write_text("slow", encoding="utf-8")
    (tmp_path / "fast.py").write_text("fast", encoding="utf-8")
    driver, _mock_client = _make_driver()
    calls = [
        {
            "id": "call_slow",
            "name": "read_file",
            "arguments": {"path": "slow.py"},
            "raw_arguments": '{"path":"slow.py"}',
            "argument_error": None,
        },
        {
            "id": "call_fast",
            "name": "read_file",
            "arguments": {"path": "fast.py"},
            "raw_arguments": '{"path":"fast.py"}',
            "argument_error": None,
        },
    ]
    requests = []
    responses = iter([("", calls), ("final", [])])

    def chat(messages, _tools, **_kwargs):
        requests.append([dict(message) for message in messages])
        return next(responses)

    config = ToolRuntimeConfig(
        workspace=Workspace(tmp_path),
        require_approval_for_mutations=False,
        max_parallel_tool_calls=2,
    )
    executor = ToolExecutor(config, ApprovalManager(config))
    active = 0
    max_active = 0
    state_lock = threading.Lock()
    seen_context = {}
    approval_cancel_event = threading.Event()
    parent_thread = threading.get_ident()
    starts = []
    completions = []

    def read_handler(call):
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        try:
            seen_context[call.call_id] = {
                "scope": executor.get_thread_approval_scope(),
                "approval_cancel": executor.get_thread_approval_cancel_event(),
                "tool_cancel": call.metadata.get("_mcp_cancel_event"),
                "run_id": call.metadata["trusted_context"].run_id,
                "agent_run_scope": current_agent_run_scope("codex"),
            }
            time.sleep(0.12 if call.call_id == "call_slow" else 0.02)
            return ToolResult(
                ok=True,
                tool_name=call.name,
                content=call.arguments["path"],
            )
        finally:
            with state_lock:
                active -= 1

    def on_tool_call(name, arguments, tool_call_id=None):
        starts.append((name, arguments["path"], tool_call_id, threading.get_ident()))

    executor.registry.register("read_file", read_handler)
    executor.bind_thread_approval_scope("run:parallel-test")
    previous_cancel = executor.bind_approval_cancel_event(approval_cancel_event)
    # A identidade visual da execução também precisa chegar às threads do pool.
    run_scope = AgentRunScope(
        agent="codex", run_id="agentrun:parallel-test", transport="chat"
    )
    try:
        with (
            patch.object(driver, "_chat", side_effect=chat),
            bind_agent_run_scope(run_scope),
        ):
            result = driver.run(
                _prompt("leia os dois arquivos"),
                tool_executor=executor,
                run_id="agentrun:parallel-test",
                cancel_event=approval_cancel_event,
                on_tool_call=on_tool_call,
                on_tool_result=lambda item: completions.append(
                    item.data["tool_call_id"]
                ),
            )
    finally:
        executor.bind_approval_cancel_event(previous_cancel)

    assert result == "final"
    assert max_active == 2
    assert [item[2] for item in starts] == ["call_slow", "call_fast"]
    assert {item[3] for item in starts} == {parent_thread}
    assert completions == ["call_fast", "call_slow"]
    assert seen_context == {
        "call_slow": {
            "scope": "run:parallel-test",
            "approval_cancel": approval_cancel_event,
            "tool_cancel": approval_cancel_event,
            "run_id": "agentrun:parallel-test",
            "agent_run_scope": run_scope,
        },
        "call_fast": {
            "scope": "run:parallel-test",
            "approval_cancel": approval_cancel_event,
            "tool_cancel": approval_cancel_event,
            "run_id": "agentrun:parallel-test",
            "agent_run_scope": run_scope,
        },
    }
    tool_messages = [
        message for message in requests[1] if message.get("role") == "tool"
    ]
    assert [message["tool_call_id"] for message in tool_messages] == [
        "call_slow",
        "call_fast",
    ]
    assert [json.loads(message["content"])["content"] for message in tool_messages] == [
        "slow.py",
        "fast.py",
    ]


def test_run_keeps_mutating_tool_batch_serial(tmp_path):
    driver, _mock_client = _make_driver()
    calls = [
        {
            "id": f"write_{index}",
            "name": "write_file",
            "arguments": {
                "path": f"file-{index}.txt",
                "content": str(index),
                "replace_existing": True,
            },
            "raw_arguments": json.dumps(
                {
                    "path": f"file-{index}.txt",
                    "content": str(index),
                    "replace_existing": True,
                }
            ),
            "argument_error": None,
        }
        for index in range(2)
    ]
    responses = iter([("", calls), ("final", [])])
    config = ToolRuntimeConfig(
        workspace=Workspace(tmp_path),
        require_approval_for_mutations=False,
        max_parallel_tool_calls=4,
    )
    executor = ToolExecutor(config, AutoApprovalHandler())
    active = 0
    max_active = 0
    lock = threading.Lock()

    def write_handler(call):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.04)
            return ToolResult(ok=True, tool_name=call.name, content=call.call_id)
        finally:
            with lock:
                active -= 1

    executor.registry.register("write_file", write_handler)
    with patch.object(driver, "_chat", side_effect=lambda *_a, **_k: next(responses)):
        result = driver.run(_prompt("grave dois arquivos"), tool_executor=executor)

    assert result == "final"
    assert max_active == 1


def test_run_sanitizes_intermediate_tool_text(tmp_path):
    driver, mock_client = _make_driver()
    mock_client.chat.completions.create.side_effect = [
        _make_streaming_response(
            content="<think>vou investigar</think>Consultando.",
            tool_calls=[_make_tool_call("call-1", "read_file", '{"path":"x.py"}')],
        ),
        _make_streaming_response(content="Concluído.", tool_calls=None),
    ]
    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(db_path=None, workspace_root=str(tmp_path))
    mock_executor.registry.names.return_value = ["read_file"]
    mock_executor.execute.return_value = ToolResult(
        ok=True,
        tool_name="read_file",
        content="conteúdo",
    )

    result = driver.run(
        _prompt(),
        tool_executor=mock_executor,
        agent_name="openai-agent",
    )

    assert result == "Concluído."
    second_messages = mock_client.chat.completions.create.call_args_list[1].kwargs[
        "messages"
    ]
    assistant = next(
        message for message in second_messages if message.get("role") == "assistant"
    )
    assert assistant["content"] == "Consultando."


def test_run_tool_loop_sends_tool_result_message():
    """Verifica que o resultado da tool é enviado como mensagem 'tool' na 2ª chamada."""
    driver, mock_client = _make_driver()

    tc_id = "call_xyz"
    tc = _make_tool_call(tc_id, "run_shell", '{"command":"ls"}')
    resp_1 = _make_streaming_response(content="", tool_calls=[tc])
    resp_2 = _make_streaming_response(content="Done.", tool_calls=None)
    mock_client.chat.completions.create.side_effect = [resp_1, resp_2]

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="run_shell", content="file.py"
    )

    driver.run(_prompt("liste arquivos"), tool_executor=mock_executor)

    second_call_messages = mock_client.chat.completions.create.call_args_list[1][1][
        "messages"
    ]
    tool_result_msg = next(m for m in second_call_messages if m.get("role") == "tool")
    assert tool_result_msg["tool_call_id"] == tc_id
    payload = json.loads(tool_result_msg["content"])
    assert payload["ok"] is True
    assert payload["content"] == "file.py"


def test_run_invalid_json_returns_tool_error_and_allows_model_correction():
    """Erro de JSON retorna ao modelo sem executar a tool e permite nova tentativa."""
    driver, mock_client = _make_driver()
    invalid_call = _make_tool_call("call_invalid", "read_file", '{"path":')
    corrected_call = _make_tool_call("call_corrected", "read_file", '{"path":"app.py"}')
    mock_client.chat.completions.create.side_effect = [
        _make_streaming_response(content="", tool_calls=[invalid_call]),
        _make_streaming_response(content="", tool_calls=[corrected_call]),
        _make_streaming_response(content="corrigido", tool_calls=None),
    ]

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db",
        workspace_root="/tmp/workspace",
    )
    mock_executor.registry.names.return_value = [
        schema["function"]["name"] for schema in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True,
        tool_name="read_file",
        content="conteudo",
    )
    observed_results = []

    result = driver.run(
        _prompt("leia app.py"),
        tool_executor=mock_executor,
        on_tool_result=observed_results.append,
    )

    assert result == "corrigido"
    mock_executor.execute.assert_called_once()
    executed_call = mock_executor.execute.call_args.args[0]
    assert executed_call.call_id == "call_corrected"
    assert executed_call.arguments == {"path": "app.py"}
    assert [item.error_type for item in observed_results] == ["validation", "none"]
    assert observed_results[0].data == {"tool_call_id": "call_invalid"}

    correction_messages = mock_client.chat.completions.create.call_args_list[1].kwargs[
        "messages"
    ]
    invalid_assistant = next(
        message
        for message in correction_messages
        if message.get("role") == "assistant" and message.get("tool_calls")
    )
    assert invalid_assistant["tool_calls"][0]["function"]["arguments"] == '{"path":'
    invalid_result = next(
        message
        for message in correction_messages
        if message.get("tool_call_id") == "call_invalid"
    )
    payload = json.loads(invalid_result["content"])
    assert payload["ok"] is False
    assert payload["error_type"] == "validation"
    assert "objeto JSON valido" in payload["hint"]


def test_run_invalid_json_preserves_valid_calls_from_same_turn():
    """Uma call malformada nao impede calls validas do mesmo turno."""
    driver, mock_client = _make_driver()
    invalid_call = _make_tool_call("call_bad", "read_file", "NOT_JSON")
    valid_call = _make_tool_call("call_good", "read_file", '{"path":"ok.py"}')
    mock_client.chat.completions.create.side_effect = [
        _make_streaming_response(
            content="",
            tool_calls=[invalid_call, valid_call],
        ),
        _make_streaming_response(content="final", tool_calls=None),
    ]

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db",
        workspace_root="/tmp/workspace",
    )
    mock_executor.registry.names.return_value = [
        schema["function"]["name"] for schema in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True,
        tool_name="read_file",
        content="ok",
    )

    assert driver.run(_prompt(), tool_executor=mock_executor) == "final"
    mock_executor.execute.assert_called_once()
    assert mock_executor.execute.call_args.args[0].call_id == "call_good"

    follow_up_messages = mock_client.chat.completions.create.call_args_list[1].kwargs[
        "messages"
    ]
    assistant = next(
        message
        for message in follow_up_messages
        if message.get("role") == "assistant" and message.get("tool_calls")
    )
    assert [call["id"] for call in assistant["tool_calls"]] == ["call_bad", "call_good"]
    tool_messages = [
        message for message in follow_up_messages if message.get("role") == "tool"
    ]
    assert [message["tool_call_id"] for message in tool_messages] == [
        "call_bad",
        "call_good",
    ]
    assert json.loads(tool_messages[0]["content"])["error_type"] == "validation"
    assert json.loads(tool_messages[1]["content"])["ok"] is True


def test_run_tool_loop_does_not_repeat_budget_between_regular_hops():
    driver, mock_client = _make_driver()

    tc = _make_tool_call("call_budget", "run_shell", '{"command":"ls"}')
    responses = iter(
        [
            _make_streaming_response(content="", tool_calls=[tc]),
            _make_streaming_response(content="Done.", tool_calls=None),
        ]
    )
    observed = []

    def side_effect(*args, **kwargs):
        observed.append(kwargs["messages"])
        return next(responses)

    mock_client.chat.completions.create.side_effect = side_effect

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="run_shell", content="file.py"
    )

    driver.run(_prompt("liste arquivos"), tool_executor=mock_executor)

    assert len(observed) == 2
    assert "Orçamento de ferramentas:" in observed[0][0]["content"]
    assert "Orçamento de ferramentas:" not in json.dumps(
        observed[1],
        ensure_ascii=False,
    )
    for messages in observed:
        assert [
            message["content"] for message in messages if message.get("role") == "user"
        ] == ["liste arquivos"]
        serialized = json.dumps(messages, ensure_ascii=False)
        assert "max_model_requests" not in serialized
        assert "remaining_model_requests" not in serialized


def test_run_tool_loop_uses_minimal_prompt_payload_and_valid_json():
    """Verifica que Test run tool loop uses minimal prompt payload and valid json."""
    driver, mock_client = _make_driver()
    oversized_len = _MAX_TOOL_RESULT_CHARS + 1000

    tc_id = "call_minimal"
    tc = _make_tool_call(tc_id, "run_shell", '{"command":"ls"}')
    resp_1 = _make_streaming_response(content="", tool_calls=[tc])
    resp_2 = _make_streaming_response(content="Done.", tool_calls=None)
    mock_client.chat.completions.create.side_effect = [resp_1, resp_2]

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=False,
        tool_name="run_shell",
        content="x" * oversized_len,
        error="y" * oversized_len,
        exit_code=9,
        duration_ms=12,
        data={"cwd": "/tmp/workspace"},
    )

    driver.run(_prompt("liste arquivos"), tool_executor=mock_executor)

    second_call_messages = mock_client.chat.completions.create.call_args_list[1][1][
        "messages"
    ]
    tool_result_msg = next(m for m in second_call_messages if m.get("role") == "tool")
    payload = json.loads(tool_result_msg["content"])

    assert set(payload) == {
        "ok",
        "content",
        "error",
        "error_type",
        "hint",
        "truncated",
        "exit_code",
    }
    assert payload["ok"] is False
    assert payload["error_type"] == "generic"
    assert payload["hint"] is None
    assert payload["exit_code"] == 9
    assert payload["truncated"] is True
    assert f"resultado com {oversized_len} caracteres" in payload["content"]
    assert f"resultado com {oversized_len} caracteres" in payload["error"]


def test_run_tool_loop_prunes_messages_between_hops():
    """Verifica que Test run tool loop prunes messages between hops."""
    driver, mock_client = _make_driver()

    def side_effect(*args, **kwargs):
        if len(mock_client.chat.completions.create.call_args_list) < 4:
            tc_id = f"call_{len(mock_client.chat.completions.create.call_args_list)}"
            return _make_streaming_response(
                content="",
                tool_calls=[_make_tool_call(tc_id, "run_shell", '{"command":"ls"}')],
            )
        return _make_streaming_response(content="Done.", tool_calls=None)

    mock_client.chat.completions.create.side_effect = side_effect

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="run_shell", content="file.py"
    )

    driver.run(_prompt("liste arquivos"), tool_executor=mock_executor)

    observed_lengths = [
        call.kwargs["messages"]
        for call in mock_client.chat.completions.create.call_args_list
    ]
    assert len(observed_lengths[-1]) <= _MAX_TOOL_LOOP_MESSAGES
    assert observed_lengths[-1][0]["role"] == "system"
    assert any(
        message.get("role") == "user" and message.get("content") == "liste arquivos"
        for message in observed_lengths[-1]
    )
    serialized = json.dumps(observed_lengths[-1], ensure_ascii=False)
    assert "Orçamento de ferramentas:" not in serialized


def test_run_api_error_returns_none():
    """Erro inesperado não é mascarado como resposta ausente."""
    driver, mock_client = _make_driver()
    mock_client.chat.completions.create.side_effect = RuntimeError("connection refused")

    with pytest.raises(APIExecutionError, match="connection refused"):
        driver.run(_prompt(), tool_executor=None)


def test_run_rate_limit_raises_transient_error():
    """RateLimitError do SDK é propagado como TransientAPIError com rate_limited e retry_after."""
    openai = pytest.importorskip("openai")
    import httpx
    from quimera.runtime.drivers.openai_compat import TransientAPIError

    driver, mock_client = _make_driver()
    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    response = httpx.Response(429, request=request, headers={"retry-after": "15"})
    mock_client.chat.completions.create.side_effect = openai.RateLimitError(
        "rate limit exceeded", response=response, body={"error": {"message": "rl"}}
    )

    with pytest.raises(TransientAPIError) as exc_info:
        driver.run(_prompt(), tool_executor=None)
    error = exc_info.value
    assert error.rate_limited is True
    assert error.retry_after == 15.0
    assert error.retryable is True


def test_api_retry_after_accepts_http_date():
    retry_at = datetime.now(timezone.utc) + timedelta(seconds=30)
    exc = SimpleNamespace(
        headers={"retry-after": format_datetime(retry_at, usegmt=True)}
    )

    delay = _api_retry_after(exc)

    assert delay is not None
    assert 0 <= delay <= 31


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("-2", 0.0), ("nan", None), ("invalid", None)],
)
def test_parse_retry_after_rejects_unsafe_values(raw, expected):
    assert _parse_retry_after(raw) == expected


@pytest.mark.parametrize("status", [408, 409])
def test_categorize_retryable_http_statuses(status):
    openai = pytest.importorskip("openai")
    import httpx

    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    response = httpx.Response(status, request=request)
    exc = openai.APIStatusError("retryable", response=response, body=None)

    assert _categorize_api_exception(exc) == ("transient", None)


def test_run_connection_error_raises_transient_error():
    """APIConnectionError é transitório e não marca rate_limited."""
    openai = pytest.importorskip("openai")
    import httpx
    from quimera.runtime.drivers.openai_compat import TransientAPIError

    driver, mock_client = _make_driver()
    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    mock_client.chat.completions.create.side_effect = openai.APIConnectionError(
        message="connection refused", request=request
    )

    with pytest.raises(TransientAPIError) as exc_info:
        driver.run(_prompt(), tool_executor=None)
    assert exc_info.value.rate_limited is False
    assert exc_info.value.retryable is True


def test_run_timeout_raises_transient_error():
    """APITimeoutError é transitório e seguro para retry."""
    openai = pytest.importorskip("openai")
    import httpx
    from quimera.runtime.drivers.openai_compat import TransientAPIError

    driver, mock_client = _make_driver()
    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    mock_client.chat.completions.create.side_effect = openai.APITimeoutError(
        request=request
    )

    with pytest.raises(TransientAPIError) as exc_info:
        driver.run(_prompt(), tool_executor=None)
    assert exc_info.value.rate_limited is False
    assert exc_info.value.retryable is True


def test_run_internal_server_error_raises_transient_error():
    """Erro 5xx do backend é transitório (pode se resolver)."""
    openai = pytest.importorskip("openai")
    import httpx
    from quimera.runtime.drivers.openai_compat import TransientAPIError

    driver, mock_client = _make_driver()
    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    mock_client.chat.completions.create.side_effect = openai.InternalServerError(
        "internal error", response=httpx.Response(500, request=request), body=None
    )

    with pytest.raises(TransientAPIError) as exc_info:
        driver.run(_prompt(), tool_executor=None)
    assert exc_info.value.rate_limited is False
    assert exc_info.value.retryable is True


def test_run_fatal_auth_raises_fatal_error():
    """AuthenticationError é fatal, sem retry, com mensagem amigável."""
    openai = pytest.importorskip("openai")
    import httpx
    from quimera.runtime.drivers.openai_compat import FatalAPIError

    driver, mock_client = _make_driver()
    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    mock_client.chat.completions.create.side_effect = openai.AuthenticationError(
        "invalid api key", response=httpx.Response(401, request=request), body=None
    )

    with pytest.raises(FatalAPIError) as exc_info:
        driver.run(_prompt(), tool_executor=None)
    error = exc_info.value
    assert error.retryable is False
    assert "autenticação" in str(error)


def test_run_fatal_not_found_raises_fatal_error():
    """NotFoundError (modelo inexistente) é fatal, sem retry."""
    openai = pytest.importorskip("openai")
    import httpx
    from quimera.runtime.drivers.openai_compat import FatalAPIError

    driver, mock_client = _make_driver()
    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    mock_client.chat.completions.create.side_effect = openai.NotFoundError(
        "model not found", response=httpx.Response(404, request=request), body=None
    )

    with pytest.raises(FatalAPIError) as exc_info:
        driver.run(_prompt(), tool_executor=None)
    assert exc_info.value.retryable is False
    assert "modelo não encontrado" in str(exc_info.value)


def test_run_fatal_bad_request_raises_fatal_error():
    """BadRequestError é fatal, sem retry."""
    openai = pytest.importorskip("openai")
    import httpx
    from quimera.runtime.drivers.openai_compat import FatalAPIError

    driver, mock_client = _make_driver()
    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    mock_client.chat.completions.create.side_effect = openai.BadRequestError(
        "invalid request", response=httpx.Response(400, request=request), body=None
    )

    with pytest.raises(FatalAPIError) as exc_info:
        driver.run(_prompt(), tool_executor=None)
    assert exc_info.value.retryable is False


def test_run_permission_denied_raises_fatal_error():
    """Erro 403 também é tratado como fatal (sem retry)."""
    openai = pytest.importorskip("openai")
    import httpx
    from quimera.runtime.drivers.openai_compat import FatalAPIError

    driver, mock_client = _make_driver()
    request = httpx.Request("POST", "http://localhost/v1/chat/completions")
    mock_client.chat.completions.create.side_effect = openai.PermissionDeniedError(
        "forbidden", response=httpx.Response(403, request=request), body=None
    )

    with pytest.raises(FatalAPIError) as exc_info:
        driver.run(_prompt(), tool_executor=None)
    assert exc_info.value.retryable is False


def test_run_unexpected_sdk_error_raises_structured_execution_error():
    driver, mock_client = _make_driver(model="model-x")
    original = RuntimeError("broken response decoder")
    mock_client.chat.completions.create.side_effect = original

    with pytest.raises(APIExecutionError) as exc_info:
        driver.run(_prompt(), tool_executor=None)

    error = exc_info.value
    assert error.model == "model-x"
    assert error.hop == 0
    assert error.operation == "chat_completion"
    assert error.cause is original
    assert error.retryable is False


def test_driver_close_closes_sdk_client_once():
    driver, mock_client = _make_driver()

    driver.close()
    driver.close()

    mock_client.close.assert_called_once_with()


def test_driver_repl_probe_backend_success():
    """Verifica que Test driver repl probe backend success."""
    fake_profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )
    fake_response = MagicMock()
    fake_response.__enter__.return_value.status = 200
    fake_response.__exit__.return_value = False

    with (
        patch(
            "quimera.runtime.drivers.repl.urllib_request.urlopen",
            return_value=fake_response,
        ),
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda name: fake_profile if name == "ollama-qwen" else None,
            all_profiles=lambda: [fake_profile],
        )
        repl.ensure_backend_available()


def test_driver_repl_probe_backend_unavailable_raises_clear_error():
    """Verifica que Test driver repl probe backend unavailable raises clear error."""
    fake_profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )

    with (
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
        patch(
            "quimera.runtime.drivers.repl.urllib_request.urlopen",
            side_effect=OSError("connection refused"),
        ),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda name: fake_profile if name == "ollama-qwen" else None,
            all_profiles=lambda: [fake_profile],
        )
        with pytest.raises(RuntimeError, match="indisponível"):
            repl.ensure_backend_available()


def test_driver_repl_format_user_prompt_formats_user_name():
    """Verifica que Test driver repl format user prompt formats user name."""
    assert DriverRepl._format_user_prompt("Alex", "execute") == "Alex: "
    assert DriverRepl._format_user_prompt("Alex>", "execute") == "Alex: "
    assert DriverRepl._format_user_prompt(">>>", "execute") == ">>> "
    assert DriverRepl._format_user_prompt("Alex", "review") == "Alex [review]: "


def test_driver_repl_run_uses_prompt_from_config_name():
    """Verifica que Test driver repl run uses prompt from config name."""
    fake_profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )
    with (
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
        patch.object(DriverRepl, "_load_user_name_from_config", return_value="Alex"),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda name: fake_profile if name == "ollama-qwen" else None,
            all_profiles=lambda: [fake_profile],
        )

    with (
        patch.object(repl, "ensure_backend_available"),
        patch("builtins.input", side_effect=EOFError) as mock_input,
        patch("builtins.print"),
    ):
        repl.run()

    mock_input.assert_called_once_with("Alex: ")


def test_driver_repl_with_input_gate_uses_gate_for_prompt_and_approval_handler():
    """Verifica que Test driver repl with input gate uses gate for prompt and approval handler."""
    fake_profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )
    gate = MagicMock(side_effect=EOFError)

    with (
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
        patch("quimera.runtime.drivers.repl.ApprovalManager") as mock_approval_handler,
        patch.object(DriverRepl, "_load_user_name_from_config", return_value="Alex"),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda name: fake_profile if name == "ollama-qwen" else None,
            all_profiles=lambda: [fake_profile],
            input_gate=gate,
        )

    first_call = mock_approval_handler.call_args_list[0]
    assert first_call[1].get("input_gate") is gate

    with (
        patch.object(repl, "ensure_backend_available"),
        patch(
            "builtins.input",
            side_effect=AssertionError("input() não deveria ser chamado"),
        ),
        patch("builtins.print"),
    ):
        repl.run()

    gate.assert_called_once_with("Alex: ")


def test_driver_repl_with_input_gate_executes_regular_message_flow():
    """Verifica que Test driver repl with input gate executes regular message flow."""
    fake_profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )
    gate = MagicMock(side_effect=["mensagem teste", "exit"])

    with (
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
        patch.object(DriverRepl, "_load_user_name_from_config", return_value="Alex"),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda name: fake_profile if name == "ollama-qwen" else None,
            all_profiles=lambda: [fake_profile],
            input_gate=gate,
        )

    with (
        patch.object(repl, "ensure_backend_available"),
        patch.object(repl, "_connection_has_changed", return_value=False),
        patch.object(repl.driver, "run", return_value="ok") as mock_run,
        patch("builtins.print"),
    ):
        repl.run()

    mock_run.assert_called_once_with(
        "mensagem teste",
        tool_executor=repl.tool_executor,
        on_tool_call=ANY,
        on_tool_result=ANY,
    )
    assert gate.call_count == 2


def test_repl_helpers_print_and_truncate_fields():
    """Verifica que Test repl helpers print and truncate fields."""
    with patch("builtins.print") as mock_print:
        _header("Sessao")
        _on_tool_call("run_shell", {"long": "x" * 305, "short": "ok"})
        _on_tool_result(
            ToolResult(
                ok=True,
                tool_name="read_file",
                content="\n".join([f"line-{i}" for i in range(12)]),
            )
        )
        _on_tool_result(
            ToolResult(
                ok=False,
                tool_name="run_shell",
                error="e" * 420,
            )
        )

    printed = "\n".join(str(args[0]) for args, _ in mock_print.call_args_list if args)
    assert "TOOL CALL: run_shell" in printed
    assert "TOOL RESULT: read_file [✓ OK]" in printed
    assert "TOOL RESULT: run_shell [✗ ERRO]" in printed
    assert " …" in printed


def test_resolve_profile_connection_and_driver_with_fallbacks():
    """Verifica que Test resolve profile connection and driver with fallbacks."""
    profile_with_resolver = SimpleNamespace(
        effective_connection=lambda: OpenAIConnection(
            model="qwen3",
            base_url="http://localhost:11434/v1",
            api_key_env="OPENAI_API_KEY",
            provider="openai_compat",
            supports_native_tools=True,
        )
    )
    assert isinstance(
        _resolve_profile_connection(profile_with_resolver), OpenAIConnection
    )

    profile_non_cli = SimpleNamespace(
        driver="openai_compat",
        model="qwen3",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
        supports_tools=False,
    )
    conn = _resolve_profile_connection(profile_non_cli)
    assert isinstance(conn, OpenAIConnection)
    assert conn.supports_native_tools is False

    profile_cli = SimpleNamespace(driver="cli")
    assert _resolve_profile_connection(profile_cli) is None

    profile_driver_resolver = SimpleNamespace(effective_driver=lambda: "openai_compat")
    assert _resolve_profile_driver(profile_driver_resolver) == "openai_compat"


def test_driver_repl_init_fails_when_profile_not_found_with_compat_list():
    """Verifica que Test driver repl init fails when profile not found with compat list."""
    compat_profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )
    with pytest.raises(
        ValueError, match="Profiles openai_compat disponíveis: ollama-qwen"
    ):
        DriverRepl(
            "missing",
            get_profile=lambda _: None,
            all_profiles=lambda: [compat_profile],
        )


def test_driver_repl_init_rejects_cli_profiles():
    """Verifica que Test driver repl init rejects cli profiles."""
    cli_profile = SimpleNamespace(
        name="claude", driver="cli", model=None, base_url=None, api_key_env=None
    )
    with pytest.raises(ValueError, match="driver='cli'"):
        DriverRepl(
            "claude",
            get_profile=lambda _: cli_profile,
            all_profiles=lambda: [cli_profile],
        )


def test_driver_repl_format_user_prompt_handles_empty_name_and_mode_with_chevrons():
    """Verifica que Test driver repl format user prompt handles empty name and mode with chevrons."""
    assert DriverRepl._format_user_prompt("", "execute") == ">>> "
    assert DriverRepl._format_user_prompt(">>>", "review") == ">>> [review]: "


def test_driver_repl_load_user_name_from_config_falls_back_to_default():
    """Verifica que Test driver repl load user name from config falls back to default."""
    from quimera.config import DEFAULT_USER_NAME

    with patch(
        "quimera.runtime.drivers.repl.find_base_writable",
        side_effect=RuntimeError("boom"),
    ):
        assert DriverRepl._load_user_name_from_config() == DEFAULT_USER_NAME


def test_driver_repl_connection_signature_tracks_full_connection_and_nested_body():
    """REPL detecta chave rotacionada e mutações internas de extra_body."""
    connection = OpenAIConnection(
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env="MY_TEST_API_KEY",
        extra_body={"reasoning": {"effort": "medium"}},
    )
    profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        tool_use_reliability="medium",
        effective_connection=lambda: connection,
    )
    with (
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
        patch.dict("os.environ", {"MY_TEST_API_KEY": "k1"}, clear=False),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda _: profile,
            all_profiles=lambda: [profile],
        )
        assert repl._connection_has_changed() is False
        connection.extra_body["reasoning"]["effort"] = "high"
        assert repl._connection_has_changed() is True
        repl._last_connection_signature = repl._connection_signature(connection)
        with patch.dict("os.environ", {"MY_TEST_API_KEY": "k2"}, clear=False):
            assert repl._connection_has_changed() is True


def test_driver_repl_reload_forwards_limits_and_closes_previous_driver():
    connection = OpenAIConnection(
        model="model-x",
        base_url="https://example.test/v1",
        api_key_env="TEST_KEY",
        extra_body={"reasoning": {"effort": "high"}},
        max_connections=2,
        max_model_requests=17,
        request_timeout=45.0,
        context_window=32_768,
        context_reserve_tokens=4_096,
    )
    profile = SimpleNamespace(
        name="openai-test",
        driver="openai_compat",
        tool_use_reliability="high",
        effective_connection=lambda: connection,
    )
    first = MagicMock()
    second = MagicMock()

    with (
        patch(
            "quimera.runtime.drivers.repl.OpenAICompatDriver",
            side_effect=[first, second],
        ) as driver_cls,
        patch.dict("os.environ", {"TEST_KEY": "secret"}, clear=False),
    ):
        repl = DriverRepl(
            "openai-test",
            get_profile=lambda _: profile,
            all_profiles=lambda: [profile],
        )
        repl._update_driver()

    first.close.assert_called_once_with()
    assert repl.driver is second
    assert driver_cls.call_args.kwargs == {
        "model": "model-x",
        "base_url": "https://example.test/v1",
        "api_key": "secret",
        "timeout": 45.0,
        "tool_use_reliability": "high",
        "extra_body": {"reasoning": {"effort": "high"}},
        "max_connections": 2,
        "max_model_requests": 17,
        "context_window": 32_768,
        "context_reserve_tokens": 4_096,
    }


def test_driver_repl_get_current_connection_rejects_when_profile_driver_changes():
    """Verifica que Test driver repl get current connection rejects when profile driver changes."""
    profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )
    with patch("quimera.runtime.drivers.repl.OpenAICompatDriver"):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda _: profile,
            all_profiles=lambda: [profile],
        )
    profile.driver = "cli"
    with pytest.raises(ValueError, match="driver='cli'"):
        repl._get_current_connection()


def test_driver_repl_backend_probe_handles_status_and_http_errors():
    """Verifica que Test driver repl backend probe handles status and http errors."""
    profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )

    bad_response = MagicMock()
    bad_response.__enter__.return_value.status = 503
    bad_response.__exit__.return_value = False

    with (
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
        patch(
            "quimera.runtime.drivers.repl.urllib_request.urlopen",
            return_value=bad_response,
        ),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda _: profile,
            all_profiles=lambda: [profile],
        )
        with pytest.raises(RuntimeError, match="status HTTP 503"):
            repl.ensure_backend_available()

    from urllib.error import HTTPError

    http_404 = HTTPError(
        url="http://localhost:11434/v1/models",
        code=404,
        msg="not found",
        hdrs=None,
        fp=None,
    )
    with (
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
        patch(
            "quimera.runtime.drivers.repl.urllib_request.urlopen", side_effect=http_404
        ),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda _: profile,
            all_profiles=lambda: [profile],
        )
        repl.ensure_backend_available()

    http_500 = HTTPError(
        url="http://localhost:11434/v1/models",
        code=500,
        msg="server error",
        hdrs=None,
        fp=None,
    )
    with (
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
        patch(
            "quimera.runtime.drivers.repl.urllib_request.urlopen", side_effect=http_500
        ),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda _: profile,
            all_profiles=lambda: [profile],
        )
        with pytest.raises(RuntimeError, match="status HTTP 500"):
            repl.ensure_backend_available()


def test_driver_repl_probe_uses_executor_toggle():
    """Verifica que Test driver repl probe uses executor toggle."""
    profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )
    with patch("quimera.runtime.drivers.repl.OpenAICompatDriver"):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda _: profile,
            all_profiles=lambda: [profile],
        )

    with (
        patch.object(repl, "ensure_backend_available"),
        patch.object(repl.driver, "run", return_value="ok") as mock_run,
    ):
        assert repl.probe("prompt", use_tools=False) == "ok"
    assert mock_run.call_args.kwargs["tool_executor"] is None

    with (
        patch.object(repl, "ensure_backend_available"),
        patch.object(repl.driver, "run", return_value="ok") as mock_run,
    ):
        assert repl.probe("prompt", use_tools=True) == "ok"
    assert mock_run.call_args.kwargs["tool_executor"] is repl.tool_executor


def test_driver_repl_run_one_shot_and_interactive_commands():
    """Verifica que Test driver repl run one shot and interactive commands."""
    profile = SimpleNamespace(
        name="ollama-qwen",
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
    )
    gate = MagicMock(
        side_effect=[
            "   ",
            "/sem-tools",
            "msg-sem",
            "/tools",
            "/info",
            "/reload",
            "msg-normal",
            "exit",
        ]
    )
    with (
        patch("quimera.runtime.drivers.repl.OpenAICompatDriver"),
        patch.object(DriverRepl, "_load_user_name_from_config", return_value="Alex"),
    ):
        repl = DriverRepl(
            "ollama-qwen",
            get_profile=lambda _: profile,
            all_profiles=lambda: [profile],
            input_gate=gate,
        )

    with (
        patch.object(repl, "ensure_backend_available"),
        patch.object(repl, "probe", return_value=None) as mock_probe,
        patch("builtins.print"),
    ):
        repl.run(one_shot_prompt="hello")
    mock_probe.assert_called_once_with("hello")

    with (
        patch.object(repl, "ensure_backend_available"),
        patch.object(repl, "_update_driver") as mock_update_driver,
        patch.object(repl, "_connection_has_changed", side_effect=[True, False]),
        patch.object(repl.driver, "run", side_effect=[None, "ok"]) as mock_run,
        patch("builtins.print") as mock_print,
    ):
        repl.run()

    assert mock_run.call_args_list[0].kwargs["tool_executor"] is None
    assert mock_run.call_args_list[1].kwargs["tool_executor"] is repl.tool_executor
    assert mock_update_driver.call_count == 2
    printed = "\n".join(str(args[0]) for args, _ in mock_print.call_args_list if args)
    assert "[sem resposta]" in printed


def test_run_max_hops_gets_final_toolless_response():
    """Ao esgotar tool hops, reserva um request final sem tools e com aviso factual."""
    driver, mock_client = _make_driver()
    tc = _make_tool_call("c", "run_shell", '{"command":"x"}')

    def response_for_request(*args, **kwargs):
        if "tools" not in kwargs:
            return _make_streaming_response(content="resposta final", tool_calls=None)
        return _make_streaming_response(content="parcial", tool_calls=[tc])

    mock_client.chat.completions.create.side_effect = response_for_request

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="run_shell", content="ok"
    )

    expected_hops = MAX_TOOL_HOPS_BY_RELIABILITY["medium"]
    driver.tool_use_reliability = "medium"
    abort_reasons = []
    result = driver.run(
        _prompt(),
        tool_executor=mock_executor,
        on_tool_abort=abort_reasons.append,
    )

    assert result == "resposta final"
    assert mock_client.chat.completions.create.call_count == expected_hops + 1
    assert mock_executor.execute.call_count == expected_hops
    final_request = mock_client.chat.completions.create.call_args_list[-1].kwargs
    assert "tools" not in final_request
    assert "tool_choice" not in final_request
    assert final_request["messages"][0] == {
        "role": "system",
        "content": openai_compat_module._TOOLS_UNAVAILABLE_NOTICE,
    }
    final_messages = json.dumps(final_request["messages"], ensure_ascii=False)
    assert "Use as ferramentas disponíveis" not in final_messages
    assert {"role": "user", "content": "prompt"} in final_request["messages"]
    assert abort_reasons == ["max_tool_hops"]


def test_run_low_reliability_uses_lower_max_hops():
    """Verifica que Test run low reliability uses lower max hops."""
    driver, mock_client = _make_driver()
    driver.tool_use_reliability = "low"
    tc = _make_tool_call("c", "run_shell", '{"command":"x"}')

    def always_tool_response(*args, **kwargs):
        return _make_streaming_response(content="parcial", tool_calls=[tc])

    mock_client.chat.completions.create.side_effect = always_tool_response

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="run_shell", content="ok"
    )

    result = driver.run(_prompt(), tool_executor=mock_executor)
    assert result is not None
    assert (
        mock_client.chat.completions.create.call_count
        == MAX_TOOL_HOPS_BY_RELIABILITY["low"] + 1
    )
    assert "tools" not in mock_client.chat.completions.create.call_args_list[-1].kwargs


def test_run_aborts_on_repeated_policy_error_for_all_reliabilities():
    """Verifica que Test run aborts on repeated policy error for all reliabilities."""
    from quimera.runtime.tool_hops import get_invalid_tool_loop_threshold

    tc = _make_tool_call("c", "bad_tool", '{"path":"x"}')
    for reliability in ("low", "medium", "high"):
        driver, mock_client = _make_driver()
        driver.tool_use_reliability = reliability
        threshold = get_invalid_tool_loop_threshold(reliability)
        mock_client.chat.completions.create.side_effect = [
            _make_streaming_response(content="", tool_calls=[tc])
            for _ in range(threshold)
        ]

        mock_executor = MagicMock()
        mock_executor.config = SimpleNamespace(
            db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
        )
        mock_executor.registry.names.return_value = [
            s["function"]["name"] for s in TOOL_SCHEMAS
        ]
        mock_executor.execute.side_effect = [
            ToolResult(
                ok=False,
                tool_name="bad_tool",
                error=ToolPolicyViolationError(
                    "Comando fora da allowlist: bash",
                    hint="Use apenas comandos permitidos.",
                ),
            )
            for _ in range(threshold)
        ]

        result = driver.run(_prompt(), tool_executor=mock_executor)
        assert result == "Falha: loop de ferramenta inválida detectado."
        assert mock_client.chat.completions.create.call_count == threshold


def test_run_aborts_repeated_invalid_json_without_executing_tools():
    """JSON malformado repetido consome o limite de loop invalido."""
    from quimera.runtime.tool_hops import get_invalid_tool_loop_threshold

    driver, mock_client = _make_driver()
    driver.tool_use_reliability = "medium"
    threshold = get_invalid_tool_loop_threshold("medium")
    mock_client.chat.completions.create.side_effect = [
        _make_streaming_response(
            content="",
            tool_calls=[_make_tool_call(f"bad_{index}", "read_file", '{"path":')],
        )
        for index in range(threshold)
    ]

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db",
        workspace_root="/tmp/workspace",
    )
    mock_executor.registry.names.return_value = [
        schema["function"]["name"] for schema in TOOL_SCHEMAS
    ]
    observed_results = []
    aborts = []

    result = driver.run(
        _prompt(),
        tool_executor=mock_executor,
        on_tool_result=observed_results.append,
        on_tool_abort=aborts.append,
    )

    assert result == "Falha: loop de ferramenta inválida detectado."
    mock_executor.execute.assert_not_called()
    assert len(observed_results) == threshold
    assert all(item.error_type == "validation" for item in observed_results)
    assert mock_client.chat.completions.create.call_count == threshold
    assert aborts == ["invalid_tool_loop"]


def test_run_does_not_abort_on_different_policy_error_signatures():
    """Verifica que Test run does not abort on different policy error signatures."""
    driver, mock_client = _make_driver()
    tc = _make_tool_call("c", "run_shell", '{"command":"x"}')
    mock_client.chat.completions.create.side_effect = [
        _make_streaming_response(content="", tool_calls=[tc]),
        _make_streaming_response(content="", tool_calls=[tc]),
        _make_streaming_response(content="resposta final", tool_calls=[]),
    ]

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.side_effect = [
        ToolResult(
            ok=False,
            tool_name="run_shell",
            error=ToolPolicyViolationError(
                "Comando bloqueado: operador de encadeamento proibido: '&&'"
            ),
        ),
        ToolResult(
            ok=False,
            tool_name="run_shell",
            error=ToolPolicyViolationError(
                "Comando bloqueado: operador de encadeamento proibido: ';'"
            ),
        ),
    ]

    result = driver.run(_prompt(), tool_executor=mock_executor)
    assert result == "resposta final"
    assert mock_client.chat.completions.create.call_count == 3


def test_run_allows_same_policy_signature_before_threshold():
    """Verifica que Test run allows same policy signature before threshold."""
    from quimera.runtime.tool_hops import get_invalid_tool_loop_threshold

    driver, mock_client = _make_driver()
    driver.tool_use_reliability = "medium"
    threshold = get_invalid_tool_loop_threshold("medium")
    tc = _make_tool_call("c", "run_shell", '{"command":"x"}')
    mock_client.chat.completions.create.side_effect = [
        *[
            _make_streaming_response(content="", tool_calls=[tc])
            for _ in range(threshold - 1)
        ],
        _make_streaming_response(content="resposta final", tool_calls=[]),
    ]

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.side_effect = [
        ToolResult(
            ok=False,
            tool_name="run_shell",
            error=ToolPolicyViolationError("Comando fora da allowlist: curl"),
        )
        for _ in range(threshold - 1)
    ]

    result = driver.run(_prompt(), tool_executor=mock_executor)
    assert result == "resposta final"
    assert mock_client.chat.completions.create.call_count == threshold


def test_run_reports_tool_abort_callback():
    """Verifica que Test run reports tool abort callback."""
    from quimera.runtime.tool_hops import get_invalid_tool_loop_threshold

    driver, mock_client = _make_driver()
    driver.tool_use_reliability = "high"
    threshold = get_invalid_tool_loop_threshold("high")
    tc = _make_tool_call("c", "bad_tool", '{"path":"x"}')
    mock_client.chat.completions.create.side_effect = [
        _make_streaming_response(content="", tool_calls=[tc]) for _ in range(threshold)
    ]

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.side_effect = [
        ToolResult(
            ok=False,
            tool_name="bad_tool",
            error=ToolPolicyViolationError(
                "Comando bloqueado: operador de encadeamento proibido: ';'"
            ),
        )
        for _ in range(threshold)
    ]
    aborts = []

    driver.run(_prompt(), tool_executor=mock_executor, on_tool_abort=aborts.append)
    assert aborts == ["invalid_tool_loop"]


# ---------------------------------------------------------------------------
# Testes de AgentClient dispatch
# ---------------------------------------------------------------------------


def test_agent_client_dispatches_api_driver():
    """AgentClient.call() deve chamar _call_api() para profiles com driver != 'cli'."""
    from quimera.agents import AgentClient

    renderer = MagicMock()
    client = AgentClient(renderer)

    mock_profile = MagicMock()
    mock_profile.driver = "openai_compat"
    mock_profile.model = "qwen3-coder:30b"
    mock_profile.base_url = "http://localhost:11434/v1"
    mock_profile.api_key_env = None

    with patch("quimera.profiles.get", return_value=mock_profile):
        with patch.object(client, "_call_api", return_value="api response") as mock_api:
            result = client.call("ollama-qwen", "prompt")
            mock_api.assert_called_once()
            assert result == "api response"


def test_agent_client_passes_tool_use_reliability_to_api_driver():
    """Verifica que Test agent client passes tool use reliability to api driver."""
    from quimera.agents import AgentClient

    renderer = MagicMock()
    client = AgentClient(renderer)
    profile = SimpleNamespace(
        driver="openai_compat",
        model="qwen3-coder:30b",
        base_url="http://localhost:11434/v1",
        api_key_env=None,
        tool_use_reliability="low",
        supports_tools=True,
    )

    with (
        patch("quimera.profiles.get", return_value=profile),
        patch("quimera.agents.client.OpenAICompatDriver") as mock_driver_cls,
    ):
        mock_driver = MagicMock()
        mock_driver.run.return_value = "ok"
        mock_driver_cls.return_value = mock_driver
        result = client.call("ollama-qwen", "prompt")

    assert result == "ok"
    assert mock_driver_cls.call_args.kwargs["tool_use_reliability"] == "low"


def test_agent_client_cli_profiles_use_subprocess():
    """Profiles com driver='cli' continuam usando subprocess."""
    from quimera.agents import AgentClient

    renderer = MagicMock()
    client = AgentClient(renderer)

    mock_profile = MagicMock()
    mock_profile.driver = "cli"
    mock_profile.cmd = ["mock-agent"]
    mock_profile.prompt_as_arg = False

    with patch("quimera.profiles.get", return_value=mock_profile):
        with patch.object(client, "run", return_value="cli output") as mock_run:
            result = client.call("mock", "prompt")
            mock_run.assert_called_once()
            assert result == "cli output"


def test_agent_client_mock_profile_driver_uses_cli():
    """MagicMock sem driver explícito ainda usa o caminho CLI (isinstance check)."""
    from quimera.agents import AgentClient

    renderer = MagicMock()
    client = AgentClient(renderer)

    # Profile sem atributo driver definido explicitamente (como os mocks dos testes legados)
    mock_profile = MagicMock(spec=["name", "cmd", "prompt_as_arg"])
    mock_profile.cmd = ["echo"]
    mock_profile.prompt_as_arg = False

    with patch("quimera.profiles.get", return_value=mock_profile):
        with patch.object(client, "run", return_value="ok") as mock_run:
            client.call("any", "prompt")
            mock_run.assert_called_once()


# ---------------------------------------------------------------------------
# Testes de cancelamento cooperativo no driver
# ---------------------------------------------------------------------------


def test_run_cancel_event_between_hops():
    """Driver retorna None quando cancel_event é acionado após o primeiro hop."""
    import threading

    driver, mock_client = _make_driver()
    tc = _make_tool_call("c", "run_shell", '{"command":"ls"}')
    cancel_event = threading.Event()
    call_count = 0

    def side_effect(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        cancel_event.set()  # sinaliza cancelamento após primeira resposta
        return _make_streaming_response(content="parcial", tool_calls=[tc])

    mock_client.chat.completions.create.side_effect = side_effect

    mock_executor = MagicMock()
    mock_executor.config = SimpleNamespace(db_path="/tmp/t.db", workspace_root="/tmp")
    mock_executor.registry.names.return_value = [
        s["function"]["name"] for s in TOOL_SCHEMAS
    ]
    mock_executor.execute.return_value = ToolResult(
        ok=True, tool_name="run_shell", content="ok"
    )

    result = driver.run(
        _prompt(), tool_executor=mock_executor, cancel_event=cancel_event
    )

    assert result is None
    # Apenas um hop: o cancelamento é checado no início do hop seguinte
    assert call_count == 1


def test_run_cancel_event_in_streaming():
    """Driver interrompe streaming e retorna texto parcial quando cancel_event é acionado."""
    import threading

    driver, mock_client = _make_driver()
    cancel_event = threading.Event()

    def make_chunks():
        yield _make_chunk(content="parte1 ")
        cancel_event.set()  # sinalizado antes do próximo chunk
        yield _make_chunk(content="parte2")

    _setup_stream(mock_client, make_chunks())

    result = driver.run(_prompt(), tool_executor=None, cancel_event=cancel_event)
    # "parte2" não deve ser incluído — cancelamento detectado no início da iteração seguinte
    assert result == "parte1"


def test_run_no_cancel_event_behaves_normally():
    """Sem cancel_event, o driver funciona igual ao comportamento anterior."""
    driver, mock_client = _make_driver()
    _setup_stream(mock_client, [_make_chunk(content="resposta completa")])

    result = driver.run(_prompt(), tool_executor=None, cancel_event=None)
    assert result == "resposta completa"


def test_run_cancel_event_not_set_completes_normally():
    """cancel_event fornecido mas não acionado não interfere na execução."""
    import threading

    driver, mock_client = _make_driver()
    cancel_event = threading.Event()  # nunca acionado
    _setup_stream(mock_client, [_make_chunk(content="ok")])

    result = driver.run(_prompt(), tool_executor=None, cancel_event=cancel_event)
    assert result == "ok"


# ---------------------------------------------------------------------------
# Testes de ExecutionProfile com driver de API
# ---------------------------------------------------------------------------


def test_agent_profile_api_defaults():
    """Verifica que Test agent profile api defaults."""
    from quimera.profiles.base import ExecutionProfile

    profile = ExecutionProfile(
        name="test",
        prefix="/test",
        style=("red", "Test"),
        driver="openai_compat",
        model="llama3",
        base_url="http://localhost:11434/v1",
    )
    assert profile.driver == "openai_compat"
    assert profile.model == "llama3"
    assert profile.cmd == []


def test_agent_profile_cli_defaults():
    """Verifica que Test agent profile cli defaults."""
    from quimera.profiles.base import ExecutionProfile

    profile = ExecutionProfile(
        name="test",
        prefix="/test",
        style=("red", "Test"),
        cmd=["my-cli"],
    )
    assert profile.driver == "cli"
    assert profile.model is None
    assert profile.base_url is None


# ---------------------------------------------------------------------------
# Testes de regressão: perfis existentes ainda funcionam
# ---------------------------------------------------------------------------


def test_existing_profiles_still_register():
    """Verifica que os perfis embutidos continuam registrados."""
    import quimera.profiles.claude  # noqa: F401
    import quimera.profiles as profiles

    claude = profiles.get("claude")
    assert claude is not None
    assert claude.driver == "cli"
    assert claude.cmd == [
        "claude",
        "--permission-mode=bypassPermissions",
        "--output-format=stream-json",
        "--verbose",
        "--print",
        "--input-format=stream-json",
    ]


# ---------------------------------------------------------------------------
# Testes de semáforo de rate-limit (fix #14)
# ---------------------------------------------------------------------------


def test_default_max_connections_is_positive():
    """DEFAULT_MAX_CONNECTIONS deve ser um inteiro positivo."""
    from quimera.runtime.drivers.openai_compat import DEFAULT_MAX_CONNECTIONS

    assert isinstance(DEFAULT_MAX_CONNECTIONS, int)
    assert DEFAULT_MAX_CONNECTIONS > 0


def test_driver_has_instance_semaphore():
    """OpenAICompatDriver expõe o semáforo usado para limitar o backend."""
    import threading

    driver, _ = _make_driver()
    assert hasattr(driver, "_semaphore")
    assert isinstance(driver._semaphore, threading.Semaphore)


def test_semaphore_initial_value_equals_max_connections():
    """Valor inicial do semáforo deve corresponder a max_connections passado."""
    from quimera.runtime.drivers.openai_compat import DEFAULT_MAX_CONNECTIONS

    driver, _ = _make_driver()
    assert driver._semaphore._value == DEFAULT_MAX_CONNECTIONS


def test_run_acquires_and_releases_semaphore():
    """run() deve adquirir e liberar o semáforo ao redor da chamada API."""
    driver, mock_client = _make_driver()

    # Reduz o semáforo para 1 para testar contenção
    driver._semaphore = threading.Semaphore(1)

    _setup_stream(mock_client, [_make_chunk(content="ok")])

    # Semáforo deve ser adquirido durante a execução e liberado após
    assert driver._semaphore._value == 1
    result = driver.run(_prompt(), tool_executor=None)
    assert result == "ok"
    # Após run(), o semáforo deve estar liberado de volta
    assert driver._semaphore._value == 1


def test_concurrent_runs_block_at_max_connections():
    """Chamadas concorrentes além de max_connections devem esperar."""
    import threading
    import time

    driver, mock_client = _make_driver(
        model="model-x", base_url="http://localhost:1/v1"
    )

    # Permite apenas 1 conexão simultânea
    driver._semaphore = threading.Semaphore(1)

    # Controla quando a primeira chamada pode terminar
    first_can_finish = threading.Event()

    def slow_create(*args, **kwargs):
        first_can_finish.wait(timeout=5)
        if kwargs.get("stream") is True:
            return iter([_make_chunk(content="ok")])
        return _make_streaming_response(content="ok", tool_calls=None)

    mock_client.chat.completions.create.side_effect = slow_create
    _setup_stream(mock_client, [_make_chunk(content="ok")])

    completed = {"count": 0}
    errors = {"list": []}

    def run_in_thread(name):
        try:
            driver.run(_prompt(f"prompt-{name}"), tool_executor=None)
            completed["count"] += 1
        except Exception as e:
            errors["list"].append(e)

    # Inicia a primeira chamada (vai bloquear em slow_create até first_can_finish)
    t1 = threading.Thread(target=lambda: run_in_thread("A"))
    t1.start()

    # Inicia a segunda thread imediatamente — vai bloquear no semáforo
    t2_start = time.monotonic()
    t2 = threading.Thread(target=lambda: run_in_thread("B"))
    t2.start()

    # Espera um curto período — t2 ainda deve estar bloqueada no semáforo
    time.sleep(0.2)

    # Ainda nenhuma completou (ambas bloqueadas)
    assert completed["count"] == 0, "Nenhuma chamada deveria ter completado ainda"

    # Libera a primeira chamada
    first_can_finish.set()

    # Espera ambas completarem
    t1.join(timeout=5)
    t2.join(timeout=5)

    # Verifica que ambas completaram sem erro
    assert errors["list"] == [], f"Erros: {errors['list']}"
    assert completed["count"] == 2

    # A segunda thread levou pelo menos 0.2s (esperou no semáforo)
    elapsed = time.monotonic() - t2_start
    assert elapsed >= 0.15, (
        f"Segunda thread não deveria ter sido bloqueada no semáforo ({elapsed:.2f}s)"
    )


def test_run_cancel_event_during_semaphore_wait_returns_none_without_leaking_permit():
    """cancel_event sinalizado enquanto run() espera o semáforo deve interromper a espera.

    Não deve haver chamada à API (a fila nunca chegou a ser adquirida) nem
    vazamento de permit: ao liberar o slot ocupado externamente, o valor do
    semáforo deve voltar ao original.
    """
    driver, mock_client = _make_driver()
    driver._semaphore = threading.Semaphore(1)

    # Ocupa o único slot, simulando outra execução em andamento.
    driver._semaphore.acquire()

    cancel_event = threading.Event()
    result_holder = {}

    def run_in_thread():
        result_holder["result"] = driver.run(
            _prompt(), tool_executor=None, cancel_event=cancel_event
        )

    thread = threading.Thread(target=run_in_thread)
    started_at = time.monotonic()
    thread.start()

    # Dá tempo do run() entrar no polling de espera do semáforo.
    time.sleep(0.2)
    cancel_event.set()
    thread.join(timeout=5)

    assert not thread.is_alive(), "run() não retornou após cancel_event ser sinalizado"
    assert result_holder["result"] is None
    assert time.monotonic() - started_at < 5
    mock_client.chat.completions.create.assert_not_called()

    # Libera o slot ocupado externamente; nenhum release extra deve ter ocorrido.
    driver._semaphore.release()
    assert driver._semaphore._value == 1


def test_chat_reports_activity_while_waiting_for_semaphore_slot():
    """Fila de concorrência não é stream parado: espera de slot conta atividade."""
    driver, mock_client = _make_driver()
    driver._semaphore = threading.Semaphore(1)
    driver._semaphore.acquire()
    _setup_stream(mock_client, [_make_chunk(content="ok")])

    activity: list[int] = []
    result_holder: dict[str, object] = {}

    def run_in_thread():
        result_holder["result"] = driver._chat(
            [], [], on_activity=lambda: activity.append(1)
        )

    thread = threading.Thread(target=run_in_thread)
    thread.start()
    time.sleep(0.25)
    assert activity, "espera pelo semáforo deve reportar atividade"
    driver._semaphore.release()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert result_holder["result"][0] == "ok"
    assert driver._semaphore._value == 1


def test_run_normal_execution_with_cancel_event_acquires_and_releases_semaphore():
    """Com cancel_event não sinalizado, run() adquire e libera o semáforo normalmente."""
    driver, mock_client = _make_driver()
    driver._semaphore = threading.Semaphore(1)
    _setup_stream(mock_client, [_make_chunk(content="ok")])

    cancel_event = threading.Event()
    result = driver.run(_prompt(), tool_executor=None, cancel_event=cancel_event)

    assert result == "ok"
    assert driver._semaphore._value == 1


def test_semaphore_is_shared_for_same_backend():
    """Drivers para o mesmo backend/API key compartilham limite de conexões."""
    driver1, _ = _make_driver(model="model-a", base_url="http://localhost:1/v1")
    driver2, _ = _make_driver(model="model-a", base_url="http://localhost:1/v1")

    assert driver1._semaphore is driver2._semaphore


def test_semaphore_is_shared_for_same_backend_even_with_different_models():
    """Modelo diferente no mesmo backend não pode multiplicar conexões."""
    driver1, _ = _make_driver(model="model-a", base_url="http://localhost:1/v1")
    driver2, _ = _make_driver(model="model-b", base_url="http://localhost:1/v1")

    assert driver1._semaphore is driver2._semaphore


def test_semaphore_is_shared_for_same_backend_even_with_different_limits():
    """max_connections diferente não pode multiplicar o limite do mesmo backend."""
    driver1, _ = _make_driver(
        model="model-a", base_url="http://localhost:1/v1", max_connections=1
    )
    driver2, _ = _make_driver(
        model="model-a", base_url="http://localhost:1/v1", max_connections=8
    )

    assert driver1._semaphore is driver2._semaphore
    assert driver1._semaphore._value == 1


def test_semaphore_uses_most_restrictive_limit_independent_of_creation_order():
    """Criar primeiro com limite alto e depois com baixo ainda deve apertar para o menor."""
    driver1, _ = _make_driver(
        model="model-a", base_url="http://localhost:1/v1", max_connections=8
    )
    driver2, _ = _make_driver(
        model="model-a", base_url="http://localhost:1/v1", max_connections=1
    )

    assert driver1._semaphore is driver2._semaphore
    assert driver1._semaphore._value == 1


def test_semaphore_registry_does_not_store_raw_api_key():
    """A chave do registro global não deve conter a API key em claro."""
    driver, _ = _make_driver(
        model="model-a",
        base_url="http://localhost:secret/v1",
        max_connections=2,
    )

    assert driver._semaphore._value == 2
    with openai_compat_module._BACKEND_SEMAPHORE_LOCK:
        [(base_url, key_fingerprint)] = openai_compat_module._BACKEND_SEMAPHORES.keys()
    assert base_url == "http://localhost:secret/v1"
    assert key_fingerprint != "ollama"
    assert len(key_fingerprint) == 64


def test_concurrent_registration_uses_most_restrictive_limit():
    """Registro concorrente do mesmo backend converge para o menor limite."""
    created = []
    errors = []
    lock = threading.Lock()
    barrier = threading.Barrier(3)

    def _create(limit):
        try:
            barrier.wait(timeout=2)
            driver, _ = _make_driver(
                model="model-a",
                base_url="http://localhost:concurrent/v1",
                max_connections=limit,
            )
            with lock:
                created.append(driver)
        except Exception as exc:  # pragma: no cover - caminho de falha do teste
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=_create, args=(8,)),
        threading.Thread(target=_create, args=(1,)),
    ]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=2)
    for thread in threads:
        thread.join(timeout=2)

    assert errors == []
    assert len(created) == 2
    assert created[0]._semaphore is created[1]._semaphore
    assert created[0]._semaphore._value == 1


def test_semaphore_is_independent_for_different_backend():
    """Backends diferentes mantêm limites independentes."""
    driver1, _ = _make_driver(model="model-a", base_url="http://localhost:1/v1")
    driver2, _ = _make_driver(model="model-a", base_url="http://localhost:2/v1")

    assert driver1._semaphore is not driver2._semaphore


# ---------------------------------------------------------------------------
# Orçamento de requests e concorrência entre requests/tool execution
# ---------------------------------------------------------------------------


def test_run_releases_backend_slot_while_tool_executes():
    """Tool local bloqueante não deve reter o slot HTTP do backend."""
    driver, mock_client = _make_driver(max_connections=1)
    driver._semaphore = threading.Semaphore(1)

    tool_started = threading.Event()
    release_tool = threading.Event()
    second_request_completed = threading.Event()
    request_calls = {"count": 0}
    lock = threading.Lock()

    tool_call = _make_tool_call("call_wait", "read_file", '{"path":"a.py"}')

    def create(*args, **kwargs):
        assert kwargs.get("stream") is True
        with lock:
            request_calls["count"] += 1
            call_number = request_calls["count"]
        if call_number == 1:
            return _make_streaming_response(content="", tool_calls=[tool_call])
        if call_number == 2:
            second_request_completed.set()
            return _make_streaming_response(content="segunda")
        return _make_streaming_response(content="primeira-final")

    mock_client.chat.completions.create.side_effect = create

    executor = MagicMock()
    executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    executor.registry.names.return_value = ["read_file"]

    def execute(*_args, **_kwargs):
        tool_started.set()
        assert release_tool.wait(timeout=3)
        return ToolResult(ok=True, tool_name="read_file", content="ok")

    executor.execute.side_effect = execute
    first_result = {}
    second_result = {}

    first = threading.Thread(
        target=lambda: first_result.setdefault(
            "value", driver.run(_prompt("primeira"), tool_executor=executor)
        )
    )
    first.start()
    assert tool_started.wait(timeout=2)

    second = threading.Thread(
        target=lambda: second_result.setdefault(
            "value", driver.run(_prompt("segunda"), tool_executor=None)
        )
    )
    second.start()

    assert second_request_completed.wait(timeout=1), (
        "segunda chamada HTTP ficou bloqueada enquanto a primeira executava tool local"
    )
    second.join(timeout=2)
    assert second_result["value"] == "segunda"

    release_tool.set()
    first.join(timeout=3)
    assert first_result["value"] == "primeira-final"
    assert driver._semaphore._value == 1


def test_run_reserves_final_response_when_model_request_budget_ends_tools():
    """O último model request é reservado para uma resposta sem ferramentas."""
    driver, mock_client = _make_driver(max_model_requests=1)
    mock_client.chat.completions.create.return_value = _make_streaming_response(
        content="resposta final", tool_calls=None
    )

    executor = MagicMock()
    executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    executor.registry.names.return_value = ["read_file"]
    executor.execute.return_value = ToolResult(
        ok=True, tool_name="read_file", content="ok"
    )
    abort_reasons = []

    result = driver.run(
        _prompt(),
        tool_executor=executor,
        on_tool_abort=abort_reasons.append,
    )

    assert result == "resposta final"
    assert mock_client.chat.completions.create.call_count == 1
    request = mock_client.chat.completions.create.call_args.kwargs
    assert "tools" not in request
    assert request["messages"][0] == {
        "role": "system",
        "content": openai_compat_module._TOOLS_UNAVAILABLE_NOTICE,
    }
    assert "Use as ferramentas disponíveis" not in json.dumps(
        request["messages"],
        ensure_ascii=False,
    )
    assert {"role": "user", "content": "prompt"} in request["messages"]
    assert abort_reasons == ["max_model_requests"]
    executor.execute.assert_not_called()


def test_run_exposes_effective_tool_budget_without_model_request_budget():
    driver, mock_client = _make_driver(max_model_requests=7)
    mock_client.chat.completions.create.return_value = _make_streaming_response(
        content="ok", tool_calls=None
    )
    executor = MagicMock()
    executor.config = SimpleNamespace(
        db_path="/tmp/tasks.db", workspace_root="/tmp/workspace"
    )
    executor.registry.names.return_value = ["read_file"]

    assert driver.run(_prompt(), tool_executor=executor) == "ok"

    serialized = json.dumps(
        mock_client.chat.completions.create.call_args.kwargs["messages"],
        ensure_ascii=False,
    )
    assert "até 6 rodadas" in serialized
    assert "max_model_requests" not in serialized
    assert "remaining_model_requests" not in serialized


def test_context_pruning_preserves_current_user_and_drops_old_conversation():
    messages = [
        {"role": "system", "content": "system rules"},
        {"role": "user", "content": "old-user-" + "x" * 5000},
        {"role": "assistant", "content": "old-assistant-" + "y" * 5000},
        {"role": "user", "content": "CURRENT REQUEST MUST STAY"},
    ]

    pruned, fits = _prune_request_messages(
        messages,
        [],
        context_window=2500,
        context_reserve_tokens=512,
        extra_tokens=100,
    )

    assert fits is True
    assert any(message.get("content") == "system rules" for message in pruned)
    assert any(
        message.get("content") == "CURRENT REQUEST MUST STAY" for message in pruned
    )
    assert not any(
        str(message.get("content", "")).startswith("old-user-") for message in pruned
    )


def test_context_pruning_counts_tool_schemas_in_request_budget():
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "CURRENT"},
    ]
    tools = [
        {"type": "function", "function": {"name": "large", "description": "z" * 9000}}
    ]

    _pruned, fits = _prune_request_messages(
        messages,
        tools,
        context_window=2500,
        context_reserve_tokens=512,
    )

    assert fits is False


def test_context_reserve_tokens_is_not_sent_as_generation_cap():
    driver, mock_client = _make_driver(context_reserve_tokens=4096)
    _setup_stream(mock_client, [_make_chunk(content="ok")])

    assert driver.run(_prompt("hello"), tool_executor=None) == "ok"

    assert "max_tokens" not in mock_client.chat.completions.create.call_args.kwargs


def test_context_pruning_is_disabled_without_context_window():
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "old-" + "x" * 20000},
        {"role": "assistant", "content": "old-answer-" + "y" * 20000},
        {"role": "user", "content": "CURRENT"},
    ]

    pruned, fits = _prune_request_messages(
        messages,
        [],
        context_window=None,
        context_reserve_tokens=None,
    )

    assert fits is True
    assert pruned == messages


def test_context_window_rolls_oldest_plain_history_first():
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "OLD USER " + "x" * 5000},
        {"role": "assistant", "content": "OLD ANSWER " + "y" * 5000},
        {"role": "user", "content": "NEWER USER " + "z" * 1000},
        {"role": "assistant", "content": "NEWER ANSWER " + "w" * 1000},
        {"role": "user", "content": "CURRENT REQUEST"},
    ]

    pruned, fits = _prune_request_messages(
        messages,
        [],
        context_window=2500,
        context_reserve_tokens=512,
    )

    assert fits is True
    contents = [str(message.get("content", "")) for message in pruned]
    assert "rules" in contents
    assert "CURRENT REQUEST" in contents
    assert not any(content.startswith("OLD USER") for content in contents)
    assert not any(content.startswith("OLD ANSWER") for content in contents)
    # A janela deve favorecer o presente: conteudo mais novo sobrevive se houver espaco.
    assert any(content.startswith("NEWER USER") for content in contents)
    assert any(content.startswith("NEWER ANSWER") for content in contents)


def test_driver_splits_recent_conversation_independently_of_context_pruning():
    prompt = _rendered(
        '<header title="Identity">Usuario humano: ALEX</header>\n'
        '<recent_conversation title="Recent">\n'
        "[ALEX]: old question\n"
        "[AGENT]: old answer\n"
        "[ALEX]: newer question\n"
        "</recent_conversation>\n"
        '<current_turn title="Current">do it now</current_turn>'
    )

    plain_driver, _ = _make_driver(context_window=None)
    rolling_driver, _ = _make_driver(context_window=32768)

    plain_messages = plain_driver._build_messages_from_prompt(prompt)
    rolling_messages = rolling_driver._build_messages_from_prompt(prompt)

    assert [m["role"] for m in plain_messages][-4:] == [
        "user",
        "assistant",
        "user",
        "user",
    ]
    assert [m["role"] for m in rolling_messages][-4:] == [
        "user",
        "assistant",
        "user",
        "user",
    ]
    assert rolling_messages[-1]["content"] == "do it now"


def test_on_tool_result_prints_tool_error_message(capsys):
    _on_tool_result(
        ToolResult(
            ok=False, tool_name="shell", error=ToolValidationError("comando vazio")
        )
    )
    out = capsys.readouterr().out
    assert "shell" in out
    assert "comando vazio" in out


def test_on_tool_result_keeps_printing_string_errors(capsys):
    _on_tool_result(ToolResult(ok=False, tool_name="shell", error="exit 1"))
    out = capsys.readouterr().out
    assert "shell" in out
    assert "exit 1" in out


def test_context_scaled_loop_budget_adapts_to_declared_window():
    small = openai_compat_module._context_scaled_loop_budget(8_192, 1_024)
    standard = openai_compat_module._context_scaled_loop_budget(128_000, 4_096)
    large = openai_compat_module._context_scaled_loop_budget(256_000, 4_096)

    assert small.max_tokens < standard.max_tokens
    assert small.max_tokens <= (8_192 - 1_024) * 3 // 4
    assert large.max_tokens > standard.max_tokens
    assert small.max_tool_result_tokens < standard.max_tool_result_tokens
    assert standard.max_chars == ToolLoopBudget().max_chars


def test_context_scaled_loop_budget_preserves_explicit_backend_budget():
    custom = ToolLoopBudget(max_messages=20, max_chars=10_000)
    assert (
        openai_compat_module._context_scaled_loop_budget(
            8_192,
            1_024,
            custom,
        )
        is custom
    )


def test_compaction_preserves_both_ends_of_tool_results():
    source = "BEGIN-" + ("middle-" * 300) + "-FINAL-DISCOVERY"
    assistant = {"role": "assistant", "content": "assistant"}
    tool_messages = [{"role": "tool", "tool_call_id": "call-1", "content": source}]

    _compact_assistant, compacted = openai_compat_module._compact_pair(
        assistant,
        tool_messages,
    )

    compacted_content = compacted[0]["content"]
    assert len(compacted_content) <= openai_compat_module._COMPACTED_TOOL_RESULT_CHARS
    assert compacted_content.startswith("BEGIN-")
    assert "-FINAL-DISCOVERY" in compacted_content
    assert compacted_content.endswith(openai_compat_module._COMPACTION_NOTE)
    assert (
        openai_compat_module._compact_pair(
            assistant,
            compacted,
        )[1]
        == compacted
    )


class _CharacterTokenCounter:
    def count_text(self, text):
        return len(text)

    def count_messages(self, messages):
        return sum(
            self.count_text(
                json.dumps(m, ensure_ascii=False, default=str, separators=(",", ":"))
            )
            + 4
            for m in messages
        )

    def count_tools(self, tools):
        return (
            self.count_text(
                json.dumps(
                    list(tools), ensure_ascii=False, default=str, separators=(",", ":")
                )
            )
            + 8
            if tools
            else 0
        )


def test_tool_loop_compaction_uses_injected_token_counter():
    counter = _CharacterTokenCounter()
    messages = [
        {"role": "system", "content": "rules"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": "BEGIN-" + "middle-" * 300 + "-FINAL",
        },
    ]
    budget = ToolLoopBudget(
        max_messages=20,
        max_tokens=600,
        recent_window_tokens=200,
        max_tool_result_tokens=180,
    )

    pruned = _prune_tool_loop_messages(messages, budget, token_counter=counter)

    tool_message = next(message for message in pruned if message.get("role") == "tool")
    assert counter.count_text(tool_message["content"]) <= 180
    assert "BEGIN-" in tool_message["content"]
    assert "-FINAL" in tool_message["content"]


def test_default_tiktoken_counter_estimates_messages_and_tool_schemas():
    counter = openai_compat_module.DEFAULT_TOKEN_COUNTER
    message = {"role": "user", "content": "Leia o arquivo e explique as alterações."}
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "description": "Lê um arquivo."},
        }
    ]

    assert counter.count_text(message["content"]) > 0
    assert counter.count_messages([message]) > counter.count_text(message["content"])
    assert counter.count_tools(tools) > 0
