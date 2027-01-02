from __future__ import annotations

import json

import pytest

from quimera.domain.task_states import TaskStatus, TaskType
from quimera.runtime.approval_broker import TrustedToolExecutionContext
from quimera.runtime.config import ToolRuntimeConfig
from quimera.runtime.models import ToolCall
from quimera.runtime.tools.delegate import DelegateTools
from quimera.tasks.repository import TaskRepository
from quimera.workspace import Workspace


def _completed_delegation(db_path: str, evaluator: str = "orchestrator") -> int:
    repo = TaskRepository(db_path)
    job_id = repo.add_job("delegation", created_by=evaluator)
    task_id = repo.create_task(job_id, "implemente uma correção", task_type=TaskType.CODE_EDIT,
                               assigned_to="executor-a", origin="delegate",
                               status=TaskStatus.IN_PROGRESS, requested_by=evaluator,
                               created_by=evaluator)
    repo.complete_task(task_id, result="ok")
    repo.record_delegation_steps(task_id, [
        {"step_index": 0, "requested_agent": "executor-a", "executed_by": "executor-b",
         "task_type": TaskType.CODE_EDIT, "result": "fallback result"},
        {"step_index": 1, "requested_agent": "executor-c", "executed_by": "executor-c",
         "task_type": TaskType.TEST_EXECUTION, "result": "tests passed"},
    ])
    return task_id


def test_rating_is_owned_by_delegator_and_update_does_not_increment_count(tmp_path):
    db_path = str(Workspace(tmp_path).tasks_db)
    task_id = _completed_delegation(db_path)
    repo = TaskRepository(db_path)
    first = repo.rate_delegation_step(task_id, 0, "orchestrator", 4)
    second = repo.rate_delegation_step(task_id, 0, "orchestrator", 5)
    assert first["executor"] == "executor-b"
    assert second["rating"] == 5
    assert repo.get_agent_ratings("executor-b") == {
        "overall": {"average": 5.0, "count": 1},
        "code_edit": {"average": 5.0, "count": 1},
    }
    with pytest.raises(PermissionError):
        repo.rate_delegation_step(task_id, 1, "another-agent", 3)


@pytest.mark.parametrize("rating", [0, 6, True, 3.5, "5"])
def test_rating_rejects_values_outside_integer_one_to_five(tmp_path, rating):
    db_path = str(Workspace(tmp_path).tasks_db)
    task_id = _completed_delegation(db_path)
    with pytest.raises(ValueError):
        TaskRepository(db_path).rate_delegation_step(task_id, 0, "orchestrator", rating)


def test_rating_tool_uses_trusted_identity_and_list_agents_exposes_aggregate(tmp_path):
    workspace = Workspace(tmp_path)
    db_path = str(workspace.tasks_db)
    task_id = _completed_delegation(db_path)
    tools = DelegateTools(ToolRuntimeConfig(workspace=workspace))
    call = ToolCall(name="rate_delegation", arguments={"task_id": task_id, "rating": 4},
                    metadata={"trusted_context": TrustedToolExecutionContext(agent_name="orchestrator")})
    result = tools.rate_delegation(call)
    assert result.ok
    assert json.loads(result.content)["executor"] == "executor-b"
    assert TaskRepository(db_path).get_agent_ratings("executor-b")["overall"]["count"] == 1


def test_rating_tool_rejects_missing_trusted_identity(tmp_path):
    workspace = Workspace(tmp_path)
    tools = DelegateTools(ToolRuntimeConfig(workspace=workspace))
    result = tools.rate_delegation(ToolCall(name="rate_delegation", arguments={"task_id": 1, "rating": 5}))
    assert result.ok is False
    assert "contexto confiável" in (result.error or "")


def test_delegate_task_persists_each_step_and_rating_is_visible_in_list_agents(tmp_path):
    workspace = Workspace(tmp_path)
    tools = DelegateTools(ToolRuntimeConfig(workspace=workspace))
    tools.set_delegate_fn(lambda agent, **kwargs: f"resultado de {agent}")
    tools.set_active_agents_provider(lambda: ["agent-a", "agent-b"])
    trusted = {"trusted_context": TrustedToolExecutionContext(agent_name="orchestrator")}
    delegated = tools.delegate_task(ToolCall(
        name="delegate_task",
        arguments={"target_agent": "agent-a", "request": "implemente a correção",
                   "steps": [{"target_agent": "agent-b", "request": "execute os testes"}]},
        metadata=trusted,
    ))
    assert delegated.ok
    task_id = delegated.data["task_id"]
    with TaskRepository(str(workspace.tasks_db))._conn() as conn:
        rows = conn.execute(
            "SELECT step_index, executed_by, task_type FROM delegation_steps WHERE task_id=? ORDER BY step_index",
            (task_id,),
        ).fetchall()
    assert rows == [(0, "agent-a", "code_edit"), (1, "agent-b", "test_execution")]
    rated = tools.rate_delegation(ToolCall(
        name="rate_delegation", arguments={"task_id": task_id, "step_index": 1, "rating": 5},
        metadata=trusted,
    ))
    assert rated.ok
    agents = json.loads(tools.list_agents(ToolCall(name="list_agents", arguments={})).content)
    agent_b = next(item for item in agents if item["name"] == "agent-b")
    assert agent_b["best_for"] == {
        "overall": {"average": 5.0, "count": 1},
        "test_execution": {"average": 5.0, "count": 1},
    }


def test_aggregate_is_global_across_evaluators_and_uses_individual_ratings(tmp_path):
    db_path = str(Workspace(tmp_path).tasks_db)
    first_task = _completed_delegation(db_path, evaluator="orchestrator")
    second_task = _completed_delegation(db_path, evaluator="agent-parent")
    repo = TaskRepository(db_path)
    repo.rate_delegation_step(first_task, 0, "orchestrator", 5)
    repo.rate_delegation_step(second_task, 0, "agent-parent", 3)
    assert repo.get_agent_ratings("executor-b") == {
        "overall": {"average": 4.0, "count": 2},
        "code_edit": {"average": 4.0, "count": 2},
    }

def test_overall_average_combines_all_task_types_for_same_executor(tmp_path):
    db_path = str(Workspace(tmp_path).tasks_db)
    task_id = _completed_delegation(db_path)
    repo = TaskRepository(db_path)
    repo.rate_delegation_step(task_id, 0, "orchestrator", 5)
    with repo.transaction() as conn:
        conn.execute(
            "UPDATE delegation_steps SET executed_by='executor-b' WHERE task_id=? AND step_index=1",
            (task_id,),
        )
    repo.rate_delegation_step(task_id, 1, "orchestrator", 3)

    assert repo.get_agent_ratings("executor-b") == {
        "overall": {"average": 4.0, "count": 2},
        "code_edit": {"average": 5.0, "count": 1},
        "test_execution": {"average": 3.0, "count": 1},
    }
