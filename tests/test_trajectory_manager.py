from quimera.runtime.context.trajectory import ToolLoopBudget
from quimera.runtime.context.trajectory_manager import TrajectoryManager
from types import SimpleNamespace

from quimera.runtime.models import ToolCall, ToolResult, TrajectoryEvent
from quimera.runtime.tools.state import StateTools
from quimera.runtime.tools.delegate import DelegateTools


class _Counter:
    def count_text(self, text):
        return len(text)

    def count_messages(self, messages):
        return sum(len(str(message.get("content", ""))) for message in messages)

    def count_tools(self, tools):
        return 0


def _manager(*, context_window=4096, max_traces=32):
    return TrajectoryManager(
        context_window=context_window,
        context_reserve_tokens=256,
        budget=ToolLoopBudget(max_messages=30, max_chars=20_000),
        token_counter=_Counter(),
        max_traces=max_traces,
    )


def test_trajectory_records_factual_success_and_failure_without_tool_output():
    manager = _manager()
    manager.record_tool_result(
        ToolResult(
            ok=True,
            tool_name="read_file",
            content="private full file contents",
            duration_ms=12,
            truncated=True,
        ),
        hop=2,
    )
    manager.record_tool_result(
        ToolResult(
            ok=False,
            tool_name="run_shell",
            error="comando bloqueado",
            exit_code=2,
        ),
        hop=3,
    )

    assert [trace.category for trace in manager.traces] == ["action", "failure"]
    assert [trace.status for trace in manager.traces] == ["completed", "failed"]
    assert manager.context_message()["role"] == "user"
    rendered = manager.context_message()["content"]
    assert "read_file" in rendered
    assert "run_shell" in rendered
    assert "Respeite a política da ferramenta" in rendered
    assert "private full file contents" not in rendered


def test_trajectory_is_bounded_by_entry_count():
    manager = _manager(max_traces=2)
    for hop in range(5):
        manager.record_tool_result(
            ToolResult(ok=True, tool_name=f"tool_{hop}"), hop=hop
        )
    assert [trace.source for trace in manager.traces] == ["tool_3", "tool_4"]


def test_trajectory_does_not_change_requests_without_declared_context_window():
    manager = _manager(context_window=None)
    manager.record_tool_result(ToolResult(ok=True, tool_name="read_file"), hop=0)
    messages = [{"role": "user", "content": "current request"}]

    request, fits = manager.prepare_request(messages, [])

    assert fits is True
    assert request == messages
    assert manager.context_message() is None


def test_trajectory_context_is_accounted_for_before_request_preparation():
    manager = _manager()
    manager.record_tool_result(ToolResult(ok=True, tool_name="inspect"), hop=0)
    messages = [{"role": "user", "content": "continue"}]

    request, fits = manager.prepare_request(
        messages,
        [],
        extra_messages=({"role": "system", "content": "temporary guidance"},),
    )

    assert fits is True
    assert request[0]["content"] == "temporary guidance"
    assert "Histórico factual de execução" in request[1]["content"]
    assert request[-1] == messages[0]


def test_trajectory_degrades_actions_before_preserving_failure_details():
    manager = _manager()
    manager.max_trace_chars = 256
    for hop in range(6):
        manager.record_tool_result(
            ToolResult(
                ok=True,
                tool_name=f"inspect_{hop}",
                duration_ms=12345,
                truncated=True,
            ),
            hop=hop,
        )
    manager.record_tool_result(
        ToolResult(
            ok=False,
            tool_name="run_shell",
            error="important failure cause " * 8,
        ),
        hop=7,
    )

    assert any(trace.category == "failure" for trace in manager.traces)
    assert len(manager._render_traces()) <= manager.max_trace_chars


def test_trajectory_remains_bounded_over_hundreds_of_hops():
    manager = _manager(max_traces=24)
    for hop in range(500):
        ok = hop % 11 != 0
        manager.record_tool_result(
            ToolResult(
                ok=ok,
                tool_name=f"tool_{hop % 7}",
                content="large result " * 200,
                error=None if ok else "temporary failure",
                duration_ms=hop,
            ),
            hop=hop,
        )

    assert len(manager.traces) <= 24
    assert len(manager.context_message()["content"]) <= manager.max_trace_chars
    # Sob pressão, ações operacionais cedem espaço antes das falhas relevantes.
    assert manager.traces[-1].category == "failure"
    assert manager.traces[-1].hop >= 480


def test_trajectory_sheds_its_own_trace_before_failing_protected_context():
    manager = TrajectoryManager(
        context_window=90,
        context_reserve_tokens=10,
        budget=ToolLoopBudget(max_messages=30, max_chars=20_000),
        token_counter=_Counter(),
    )
    manager.record_tool_result(
        ToolResult(
            ok=False,
            tool_name="run_shell",
            error="a detailed failure that can be recovered from the recent tool pair",
        ),
        hop=0,
    )
    messages = [{"role": "user", "content": "continue this task"}]
    guidance = {"role": "system", "content": "brief guidance"}

    request, fits = manager.prepare_request(messages, [], extra_messages=(guidance,))

    assert fits is True
    assert request == [guidance, *messages]
    assert manager.traces == ()


def test_trajectory_records_explicit_semantic_events():
    manager = _manager()
    manager.record_tool_result(
        ToolResult(
            ok=True,
            tool_name="search_tools",
            trajectory_events=[
                TrajectoryEvent("discovery", "Habilitadas: grep_search, read_file"),
                TrajectoryEvent("decision", "Escolhido inspecionar o módulo antes de editar", "critical"),
                TrajectoryEvent("invalid", "não deve entrar"),
            ],
        ),
        hop=4,
    )

    traces = manager.traces
    assert any(t.category == "discovery" and "grep_search" in t.description for t in traces)
    assert any(t.category == "decision" and t.retention == "critical" for t in traces)
    assert all(t.category != "invalid" for t in traces)


def test_trajectory_preserves_critical_events_under_entry_pressure():
    manager = _manager(max_traces=2)
    manager.record_event(
        category="decision", description="Decisão arquitetural confirmada",
        source="orchestrator", retention="critical", hop=0,
    )
    manager.record_event(
        category="discovery", description="Descoberta antiga",
        source="search", retention="relevant", hop=1,
    )
    manager.record_tool_result(ToolResult(ok=True, tool_name="read_file"), hop=2)

    assert len(manager.traces) == 2
    assert any(t.category == "decision" for t in manager.traces)


def test_shared_state_emits_explicit_decision_events():
    tools = StateTools(SimpleNamespace(workspace=None))
    tools.set_update_state_fn(lambda _updates: True)
    result = tools.update_shared_state(ToolCall(
        "update_shared_state",
        {"updates": {
            "decisions": ["Manter o driver independente do provider"],
            "evidence": ["O harness compartilhado atende OpenAICompatDriver e CloudDriver"],
        }},
    ))

    manager = _manager()
    manager.record_tool_result(result, hop=9)

    decision = next(trace for trace in manager.traces if trace.category == "decision")
    assert decision.description == "Manter o driver independente do provider"
    assert decision.retention == "critical"
    assert any(
        trace.category == "discovery"
        and "harness compartilhado" in trace.description
        for trace in manager.traces
    )


def test_duplicate_semantic_events_are_not_repeated():
    manager = _manager()
    for hop in range(3):
        manager.record_event(
            category="decision",
            description="Manter o mesmo orçamento",
            source="orchestrator",
            retention="critical",
            hop=hop,
        )
    assert len([t for t in manager.traces if t.category == "decision"]) == 1


def test_delegation_emits_confirmed_outcome_without_copying_task_request():
    result = ToolResult(
        ok=True,
        tool_name="delegate_task",
        data={"task_id": 42, "status": "in_progress"},
    )
    DelegateTools._attach_trajectory_event(
        result,
        [{"target_agent": "reviewer", "request": "large private task body"}],
    )
    manager = _manager()
    manager.record_tool_result(result, hop=12)

    outcome = next(trace for trace in manager.traces if trace.category == "outcome")
    assert "reviewer" in outcome.description
    assert "task_id=42" in outcome.description
    assert "large private task body" not in outcome.description
