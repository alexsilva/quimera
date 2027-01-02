"""Invariantes dos metadados canônicos de tools."""
from __future__ import annotations

from pathlib import Path

from quimera.modes import MODES
from quimera.runtime.config import ToolRuntimeConfig
from quimera.workspace import Workspace
from quimera.runtime.drivers.tool_catalog import TOOL_SPECS
from quimera.runtime.models import ToolCall
from quimera.runtime.policy import ToolPolicy
from quimera.runtime.tool_metadata import (
    TOOL_METADATA,
    ORCHESTRATOR_READ_ONLY_TOOLS,
    ApprovalMode,
    ToolRisk,
    tools_for_http_profile,
)


def test_metadata_covers_every_native_tool_exactly_once():
    """Tool nativa nova deve declarar metadata antes de entrar no catálogo."""
    catalog_names = {spec.name for spec in TOOL_SPECS}

    assert set(TOOL_METADATA) == catalog_names


def test_mutation_approval_tools_are_marked_as_mutating():
    """Approval de mutação não pode divergir do efeito semântico da tool."""
    for name, metadata in TOOL_METADATA.items():
        if metadata.approval in {
            ApprovalMode.MUTATION,
            ApprovalMode.TASK_CREATION,
            ApprovalMode.HTTP_METHOD,
        }:
            assert metadata.mutates is True, name


def test_parallel_safe_tools_are_explicit_and_read_only():
    parallel_safe = {
        name for name, metadata in TOOL_METADATA.items() if metadata.parallel_safe
    }

    assert {
        "read_file",
        "grep_search",
        "search_web",
        "list_tasks",
        "get_git_status",
        "sample_host_process",
    } <= parallel_safe
    assert parallel_safe.isdisjoint({
        "write_file",
        "run_shell",
        "delegate_task",
        "ask_user",
        "navigate_browser",
        "retrieve_memory",
    })
    assert all(not TOOL_METADATA[name].mutates for name in parallel_safe)


def test_destructive_and_shell_tools_have_explicit_risk():
    assert TOOL_METADATA["remove_file"].risk == ToolRisk.DESTRUCTIVE
    assert TOOL_METADATA["delete_memory"].risk == ToolRisk.DESTRUCTIVE
    assert TOOL_METADATA["run_shell"].risk == ToolRisk.SHELL
    assert TOOL_METADATA["exec_command"].risk == ToolRisk.SHELL


def test_http_profiles_are_derived_from_metadata():
    from quimera.runtime.mcp.http_server import (
        HTTP_AGENT_TOOLS,
        HTTP_READ_LOCAL_TOOLS,
        HTTP_READ_TOOLS,
    )

    assert HTTP_READ_LOCAL_TOOLS == tools_for_http_profile("read-local")
    assert HTTP_READ_TOOLS == tools_for_http_profile("read")
    assert HTTP_AGENT_TOOLS == tools_for_http_profile("agent")
    assert "fetch_git_remote" not in HTTP_READ_TOOLS
    assert "fetch_git_remote" in HTTP_AGENT_TOOLS
    assert {"list_host_processes", "inspect_host_process", "get_host_memory"} <= HTTP_READ_LOCAL_TOOLS


def test_unknown_tool_requires_approval_fail_closed(tmp_path: Path):
    policy = ToolPolicy(
        ToolRuntimeConfig(
            workspace=Workspace(tmp_path),
            require_approval_for_mutations=True,
        )
    )

    assert policy.requires_approval(
        ToolCall(name="future_native_tool", arguments={})
    ) is True


def test_capability_metadata_preserves_multi_requirement_for_tasks():
    assert TOOL_METADATA["create_task"].capabilities == ("task_db", "tasks")
    assert TOOL_METADATA["list_tasks"].capabilities == ("task_db",)
    assert TOOL_METADATA["delegate_task"].capabilities == ("delegate",)
    assert TOOL_METADATA["cancel_task"].capabilities == ("task_db", "delegate")


def test_capture_tui_screenshot_is_read_only_diagnostic_gated_by_capability():
    """Só existe com --debug e TUI ativa; grava nos logs da sessão, não no workspace."""
    metadata = TOOL_METADATA["capture_tui_screenshot"]

    assert metadata.capabilities == ("capture_tui_screenshot",)
    assert metadata.risk == ToolRisk.READ
    assert metadata.mutates is False
    assert metadata.approval == ApprovalMode.NONE
    assert metadata.parallel_safe is True
    assert "capture_tui_screenshot" in tools_for_http_profile("read-local")


def test_read_only_modes_fail_closed_for_mutating_tools():
    mutation_names = {
        name for name, metadata in TOOL_METADATA.items() if metadata.mutates
    }
    interactive_shell = {
        "run_shell",
        "exec_command",
        "write_stdin",
        "poll_command_session",
        "close_command_session",
    }

    for mode_name in ("/planning", "/analysis"):
        blocked = set(MODES[mode_name].blocked_tools)
        assert mutation_names - interactive_shell <= blocked
        assert blocked.isdisjoint(interactive_shell)

    for mode_name in ("/design", "/review"):
        assert mutation_names <= set(MODES[mode_name].blocked_tools)


def test_orchestrator_read_only_profile_allows_delegation_but_not_mutations():
    assert {"delegate_task", "list_agents", "rate_delegation"} <= ORCHESTRATOR_READ_ONLY_TOOLS
    assert "read_file" in ORCHESTRATOR_READ_ONLY_TOOLS
    assert "write_file" not in ORCHESTRATOR_READ_ONLY_TOOLS
    assert "apply_patch" not in ORCHESTRATOR_READ_ONLY_TOOLS
    assert "run_shell" not in ORCHESTRATOR_READ_ONLY_TOOLS
    assert "retrieve_memory" not in ORCHESTRATOR_READ_ONLY_TOOLS
