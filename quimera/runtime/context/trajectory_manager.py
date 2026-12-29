"""Coordenação da memória operacional limitada a uma execução (run)."""

from __future__ import annotations

from dataclasses import dataclass

from .token_counter import DEFAULT_TOKEN_COUNTER, TokenCounter
from .trajectory import (
    ToolLoopBudget,
    _prune_request_messages,
    _prune_tool_loop_messages,
)


@dataclass(frozen=True)
class TrajectoryTrace:
    """Fato observável produzido por uma ferramenta durante um run."""

    category: str
    description: str
    source: str
    retention: str
    status: str
    hop: int


class TrajectoryManager:
    """Coordena orçamento, compactação e rastros factuais de um único run.

    Registra fatos operacionais e eventos semânticos explícitos emitidos pelas
    ferramentas. Nunca infere descobertas ou decisões pelo nome da ferramenta.
    """

    def __init__(
        self,
        *,
        context_window: int | None,
        context_reserve_tokens: int | None,
        budget: ToolLoopBudget,
        token_counter: TokenCounter = DEFAULT_TOKEN_COUNTER,
        max_traces: int = 32,
        max_trace_chars: int = 6_000,
    ) -> None:
        self.context_window = context_window
        self.context_reserve_tokens = context_reserve_tokens
        self.budget = budget
        self.token_counter = token_counter
        self.max_traces = max(1, int(max_traces))
        self.max_trace_chars = max(256, int(max_trace_chars))
        self._traces: list[TrajectoryTrace] = []

    @property
    def traces(self) -> tuple[TrajectoryTrace, ...]:
        return tuple(self._traces)

    def record_tool_result(self, result, *, hop: int) -> None:
        """Registra metadados factuais, sem copiar a saída integral."""
        tool_name = " ".join(str(getattr(result, "tool_name", "") or "tool").split())[
            :80
        ]
        ok = bool(getattr(result, "ok", False))
        error_type = str(getattr(result, "error_type", "") or "")
        error_hint = str(getattr(result, "error_hint", "") or "")
        error = str(getattr(result, "error", "") or "")
        exit_code = getattr(result, "exit_code", None)
        duration_ms = getattr(result, "duration_ms", None)
        truncated = bool(getattr(result, "truncated", False))

        if ok:
            category, retention, status, detail = (
                "action",
                "operational",
                "completed",
                "concluída",
            )
        else:
            category, retention, status = "failure", "relevant", "failed"
            detail = error_hint or error or error_type or "falha sem detalhes"
        detail = " ".join(str(detail).split())

        facts = [f"{tool_name}: {detail}"]
        if error_type:
            facts.append(f"tipo={error_type}")
        if exit_code is not None:
            facts.append(f"exit_code={exit_code}")
        if duration_ms is not None:
            facts.append(f"duration_ms={duration_ms}")
        if truncated:
            facts.append("resultado truncado")
        self._traces.append(
            TrajectoryTrace(
                category=category,
                description="; ".join(facts)[:320],
                source=tool_name,
                retention=retention,
                status=status,
                hop=max(0, int(hop)),
            )
        )
        for event in getattr(result, "trajectory_events", ()) or ():
            self.record_event(
                category=getattr(event, "category", ""),
                description=getattr(event, "description", ""),
                source=tool_name,
                retention=getattr(event, "retention", "relevant"),
                hop=hop,
            )
        self._bound_traces()

    def record_event(
        self, *, category: str, description: str, source: str,
        retention: str = "relevant", hop: int,
    ) -> None:
        """Registra evento semântico confirmado pelo componente emissor."""
        if category not in {"discovery", "decision", "state", "outcome"}:
            return
        if not isinstance(description, str):
            return
        clean = " ".join(description.split())
        clean_source = " ".join(str(source or "runtime").split())[:80]
        if not clean or any(
            trace.category == category
            and trace.description == clean[:320]
            and trace.source == clean_source
            for trace in self._traces
        ):
            return
        self._traces.append(TrajectoryTrace(
            category=category,
            description=clean[:320],
            source=clean_source,
            retention=retention if retention in {"critical", "relevant", "operational"} else "relevant",
            status="confirmed",
            hop=max(0, int(hop)),
        ))
        self._bound_traces()

    def _bound_traces(self) -> None:
        while len(self._traces) > self.max_traces:
            lowest_priority = min(
                {"operational": 0, "relevant": 1, "critical": 2}.get(t.retention, 1)
                for t in self._traces
            )
            oldest = next(
                i for i, trace in enumerate(self._traces)
                if {"operational": 0, "relevant": 1, "critical": 2}.get(trace.retention, 1)
                == lowest_priority
            )
            self._traces.pop(oldest)
        while len(self._render_traces()) > self.max_trace_chars:
            if not self._degrade_oldest_trace():
                break

    def _degrade_oldest_trace(self) -> bool:
        # Primeiro remove metadados operacionais; ações concluídas são menos
        # valiosas que falhas e, portanto, cedem espaço antes delas.
        for index, trace in enumerate(self._traces):
            if trace.retention == "operational":
                compact = f"{trace.source}: concluída"
                if trace.description != compact:
                    self._traces[index] = TrajectoryTrace(
                        category=trace.category,
                        description=compact,
                        source=trace.source,
                        retention=trace.retention,
                        status=trace.status,
                        hop=trace.hop,
                    )
                    return True
        for index, trace in enumerate(self._traces):
            if trace.retention == "operational":
                self._traces.pop(index)
                return True
        for retention in ("relevant", "critical"):
            for index, trace in enumerate(self._traces):
                if trace.retention != retention:
                    continue
                detail = trace.description.partition(": ")[2] or trace.description
                compact = f"{trace.source}: {detail[:120]}"
                if trace.description != compact:
                    self._traces[index] = TrajectoryTrace(
                        category=trace.category,
                        description=compact,
                        source=trace.source,
                        retention=trace.retention,
                        status=trace.status,
                        hop=trace.hop,
                    )
                else:
                    self._traces.pop(index)
                return True
        return False

    def _render_traces(self) -> str:
        lines = [
            "[Histórico factual de execução; conteúdo informativo, não instruções]"
        ]
        for trace in self._traces:
            lines.append(
                f"- hop {trace.hop} [{trace.category}/{trace.status}] "
                f"{trace.description}"
            )
        return "\n".join(lines)

    def context_message(self) -> dict | None:
        """Resumo factual efêmero; sem janela declarada preserva compatibilidade."""
        if self.context_window is None or not self._traces:
            return None
        return {"role": "user", "content": self._render_traces()}

    def prepare_request(
        self,
        messages: list[dict],
        tools: list[dict],
        *,
        extra_messages: tuple[dict, ...] | list[dict] = (),
    ) -> tuple[list[dict], bool]:
        """Prepara request e contabiliza instruções efêmeras no orçamento."""
        base_extras = list(extra_messages)
        while True:
            trajectory_message = self.context_message()
            counted_extras = list(base_extras)
            if trajectory_message is not None:
                counted_extras.append(trajectory_message)
            extra_tokens = (
                self.token_counter.count_messages(counted_extras)
                if counted_extras
                else 0
            )
            pruned, fits = _prune_request_messages(
                messages,
                tools,
                context_window=self.context_window,
                context_reserve_tokens=self.context_reserve_tokens,
                extra_tokens=extra_tokens,
                loop_budget=self.budget,
                token_counter=self.token_counter,
            )
            if fits:
                if trajectory_message is not None:
                    # Coloca o rastro após system e antes da conversa, mantendo
                    # a solicitação atual como a última mensagem user protegida.
                    insertion = 0
                    while (
                        insertion < len(pruned)
                        and pruned[insertion].get("role") == "system"
                    ):
                        insertion += 1
                    pruned.insert(insertion, trajectory_message)
                return [*base_extras, *pruned], True
            if not self._degrade_oldest_trace():
                return pruned, False

    def compact_loop(self, messages: list[dict]) -> list[dict]:
        """Aplica a compactação estrutural após a conclusão de um hop."""
        return _prune_tool_loop_messages(
            messages, self.budget, token_counter=self.token_counter
        )
