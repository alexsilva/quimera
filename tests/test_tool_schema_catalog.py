"""Contratos do catálogo declarativo de ferramentas."""
from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

from quimera.runtime.config import ToolRuntimeConfig
from quimera.workspace import Workspace
from quimera.runtime.drivers.tool_catalog import TOOL_SPECS, materialize_tool_schemas
from quimera.runtime.drivers.tool_schemas import TOOL_SCHEMAS
from quimera.runtime.executor import ToolExecutor
from quimera.runtime.models import ToolCall
from quimera.runtime.tool_metadata import TOOL_METADATA
from quimera.runtime.tools import delegate as delegate_tools
from quimera.runtime.tools import memory as memory_tools
from quimera.runtime.tools import tasks as tasks_tools
from quimera.runtime.tools import todo as todo_tools
from quimera.runtime.tools import tui as tui_tools

# Atualizado após f2de946 (rate_delegation e descrições de delegate_task/list_agents).
_EXPECTED_SCHEMA_FINGERPRINT = (
    "f6a69884e68a97fc2f43bcf538795161cd9584f2b06449315599466fc48d0195"
)
# Contrato anterior às tools de workflow: as 61 tools existentes não mudaram
# de estrutura; delegate_task/list_agents tiveram apenas as descrições revisadas.
_PRE_WORKFLOWS_SCHEMA_FINGERPRINT = (
    "1bdd6ae266da7ea72e47e39772cb350acbf25e2f8b738a8412bac7d83c315ff6"
)


def _fingerprint(schemas: list[dict]) -> str:
    payload = json.dumps(
        schemas,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def test_catalog_materializes_the_public_schema_without_contract_changes():
    """A representação tipada não pode alterar o contrato publicado."""
    assert materialize_tool_schemas() == TOOL_SCHEMAS
    assert len(TOOL_SPECS) == len(TOOL_SCHEMAS) == 68
    assert _fingerprint(TOOL_SCHEMAS) == _EXPECTED_SCHEMA_FINGERPRINT


_WORKFLOW_TOOL_NAMES = {
    "create_workflow",
    "start_workflow",
    "get_workflow_status",
    "control_workflow",
    "replan_workflow",
    "cancel_workflow",
    "finish_workflow",
}


def test_workflow_tools_are_purely_additive_to_the_public_schema():
    """Adicionar as tools de workflow não pode alterar nenhum schema já publicado."""
    legacy = [
        schema for schema in TOOL_SCHEMAS
        if schema["function"]["name"] not in _WORKFLOW_TOOL_NAMES
    ]
    assert len(legacy) == 61
    assert _fingerprint(legacy) == _PRE_WORKFLOWS_SCHEMA_FINGERPRINT


def test_materialization_does_not_share_nested_mutable_structures():
    """Um consumidor não deve corromper o catálogo nem outra materialização."""
    first = materialize_tool_schemas()
    second = materialize_tool_schemas()

    list_files_schema = next(
        schema for schema in first if schema["function"]["name"] == "list_files"
    )
    list_files_schema["function"]["parameters"]["properties"]["path"]["description"] = "changed"

    assert first != second
    assert second == TOOL_SCHEMAS


def test_shell_tool_descriptions_distinguish_sync_and_persistent_execution():
    """Descrições públicas devem orientar pelo contrato temporal, sem casos específicos."""
    descriptions = {
        schema["function"]["name"]: schema["function"]["description"]
        for schema in TOOL_SCHEMAS
    }

    assert "curta duração" in descriptions["run_shell"]
    assert "limite síncrono" in descriptions["run_shell"]
    assert "prefira exec_command" in descriptions["run_shell"]
    assert "sessão persistente" in descriptions["exec_command"]
    assert "duração for incerta" in descriptions["exec_command"]
    assert "acompanhamento por polling" in descriptions["exec_command"]


def test_mutating_tool_descriptions_explain_read_before_edit():
    descriptions = {
        schema["function"]["name"]: schema["function"]["description"]
        for schema in TOOL_SCHEMAS
    }

    for name in ("write_file", "replace_text", "apply_patch", "remove_file"):
        assert "read_file" in descriptions[name]


def test_grep_search_schema_consistently_documents_regex_support():
    """O schema público documenta corretamente o suporte a Regex do grep_search."""
    public = next(
        schema["function"]
        for schema in TOOL_SCHEMAS
        if schema["function"]["name"] == "grep_search"
    )
    public_properties = public["parameters"]["properties"]
    assert "expressão regular Python" in public["description"]
    assert {"regex", "ignore_case", "context_lines"} <= public_properties.keys()
    assert "regex=true" in public_properties["pattern"]["description"]


def test_schema_and_registry_are_one_to_one():
    """Cada schema publicado deve ter handler no registry e vice-versa."""
    root = Path(tempfile.mkdtemp())
    executor = ToolExecutor(ToolRuntimeConfig(workspace=Workspace(root)), approval_handler=None)
    registry_names = set(executor.registry.names())
    schema_names = {item["function"]["name"] for item in TOOL_SCHEMAS}

    assert registry_names == schema_names
    assert len(registry_names) == 68


_LEGACY_TOOL_NAMES = frozenset({
    "host_processes", "host_process_inspect", "host_process_sample", "host_memory",
    "tui_screenshot",
    "tasks_create", "tasks_delegate", "tasks_list", "tasks_cancel",
    "workflows_create", "workflows_start", "workflows_status", "workflows_control",
    "workflows_replan", "workflows_cancel", "workflows_finish",
    "jobs_list", "jobs_get",
    "web_search", "web_fetch", "http_request",
    "todo_write", "todo_list",
    "memory_save", "memory_retrieve", "memory_delete", "memory_list_namespaces",
    "git_status", "git_log", "git_diff", "git_branch", "git_fetch", "git_add",
    "git_commit", "git_checkout", "git_push",
    "browser_start", "browser_status", "browser_close", "browser_navigate",
    "browser_snapshot", "browser_click", "browser_type", "browser_press",
    "browser_mouse", "browser_wait", "browser_evaluate", "browser_screenshot",
    "browser_console", "browser_network",
    "tool_search",
})


def test_legacy_tool_names_are_gone_without_compatibility_layer():
    """O rename não deixou shim: os nomes antigos não existem em nenhuma superfície."""
    root = Path(tempfile.mkdtemp())
    executor = ToolExecutor(ToolRuntimeConfig(workspace=Workspace(root)), approval_handler=None)
    registered = set(executor.registry.names())
    schema_names = {item["function"]["name"] for item in TOOL_SCHEMAS}

    assert len(_LEGACY_TOOL_NAMES) == 51
    assert _LEGACY_TOOL_NAMES.isdisjoint(registered)
    assert _LEGACY_TOOL_NAMES.isdisjoint(schema_names)
    assert _LEGACY_TOOL_NAMES.isdisjoint(TOOL_METADATA)


def test_explicit_tool_name_lists_match_registered_handlers():
    """Listas explícitas dos módulos não podem divergir do que o register expõe."""
    root = Path(tempfile.mkdtemp())
    executor = ToolExecutor(ToolRuntimeConfig(workspace=Workspace(root)), approval_handler=None)
    registered = set(executor.registry.names())

    for names in (
        memory_tools._MEMORY_TOOL_NAMES,
        todo_tools._TODO_TOOL_NAMES,
        tasks_tools._TASK_TOOL_NAMES,
        tasks_tools._JOB_TOOL_NAMES,
        delegate_tools._DELEGATE_TOOL_NAMES,
        tui_tools._TUI_TOOL_NAMES,
        ["update_shared_state"],
    ):
        for name in names:
            assert name in registered, name


def test_memory_todo_state_contracts_are_available_on_registry(tmp_path: Path):
    """Contratos mínimos de memory/todo/state devem existir e responder."""
    config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
    executor = ToolExecutor(config, approval_handler=None)

    for name in ("save_memory", "retrieve_memory", "write_todos", "list_todos", "update_shared_state"):
        assert executor.registry.get(name) is not None

    save = executor.registry.get("save_memory")(
        ToolCall(
            "save_memory",
            {"namespace": "session", "key": "k1", "value": "v1"},
        )
    )
    assert save.ok is True

    retrieve = executor.registry.get("retrieve_memory")(
        ToolCall("retrieve_memory", {"namespace": "session", "key": "k1"})
    )
    assert retrieve.ok is True

    written = executor.registry.get("write_todos")(
        ToolCall(
            "write_todos",
            {
                "todos": [
                    {"id": "1", "content": "item", "status": "pending"},
                ]
            },
        )
    )
    # Fora de job ativo a tool falha de forma controlada, mas o handler existe.
    assert written.ok is False
    assert "QUIMERA_CURRENT_JOB_ID" in (written.error or "")


def test_save_memory_tags_roundtrip_via_registry(tmp_path: Path):
    """save_memory com tags explícitas persiste, devolve no payload e filtra no retrieve."""
    config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
    executor = ToolExecutor(config, approval_handler=None)

    save = executor.registry.get("save_memory")(
        ToolCall(
            "save_memory",
            {"namespace": "rules", "key": "k1", "value": {"rule": "x"}, "tags": ["git", "pdb"]},
        )
    )
    assert save.ok is True
    assert save.data["tags"] == ["git", "pdb"]

    filtered = executor.registry.get("retrieve_memory")(
        ToolCall("retrieve_memory", {"tags": ["git"]})
    )
    assert filtered.ok is True
    assert [entry["key"] for entry in filtered.data["entries"]] == ["k1"]

    legacy_save = executor.registry.get("save_memory")(
        ToolCall(
            "save_memory",
            {"namespace": "rules", "key": "k2", "value": {"rule": "y"}},
        )
    )
    assert legacy_save.ok is True
    assert legacy_save.data["tags"] == []

    listed = executor.registry.get("list_todos")(ToolCall("list_todos", {}))
    assert listed.ok is False

    state = executor.registry.get("update_shared_state")(
        ToolCall("update_shared_state", {"updates": {"phase": "x"}})
    )
    assert state.ok is False
    assert "não está disponível" in (state.error or "")
