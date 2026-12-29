"""Componentes de `quimera.runtime.models`."""

from __future__ import annotations

from quimera.runtime.errors import (
    ToolError,
    ToolValidationError,
    ToolEnvironmentError,
    ToolLogicError,
    ToolPolicyViolationError,
    ToolRateLimitError,
)
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class JobRecord:
    """Registro imutável de um job."""

    id: int
    description: str
    status: str
    created_by: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None


@dataclass(frozen=True)
class TaskRecord:
    """Registro imutável de uma task."""

    id: int
    job_id: int
    description: str
    status: str
    task_type: str = "general"
    origin: str = "legacy"
    body: str | None = None
    assigned_to: str | None = None
    result: str | None = None
    notes: str | None = None
    priority: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    created_by: str | None = None
    requested_by: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    reviewed_by: str | None = None
    attempt_count: int = 0
    rework_count: int = 0


@dataclass(slots=True)
class ToolCall:
    """Representa uma chamada de ferramenta emitida pelo modelo."""

    name: str
    arguments: dict[str, Any]
    call_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ToolValidationError(
                "ToolCall.name deve ser uma string não vazia", field="name"
            )
        if not isinstance(self.arguments, dict):
            raise ToolValidationError(
                "ToolCall.arguments deve ser um dict", field="arguments"
            )


@dataclass(slots=True)
class ToolResult:
    """Resultado padronizado de execução de ferramenta."""

    ok: bool
    tool_name: str
    content: str = ""
    error: str | ToolError | None = None
    exit_code: int | None = None
    duration_ms: int | None = None
    truncated: bool = False
    data: dict[str, Any] = field(default_factory=dict)
    content_blocks: list[dict[str, Any]] = field(default_factory=list)
    trajectory_events: list["TrajectoryEvent"] = field(default_factory=list)

    @staticmethod
    def _truncate_text(value: str, max_chars: int) -> tuple[str, bool]:
        """Trunca texto longo preservando início e fim."""
        if len(value) <= max_chars:
            return value, False
        head = value[: max_chars // 2]
        tail = value[-(max_chars // 4) :]
        truncated = (
            f"{head}\n...[truncado, resultado com {len(value)} caracteres]...\n{tail}"
        )
        return truncated, True

    @property
    def error_type(self) -> str:
        """Classificação do tipo de erro (validation, environment, logic, policy, rate_limit, generic)."""
        if self.error is None:
            return "none"
        if isinstance(self.error, ToolError):
            if isinstance(self.error, ToolValidationError):
                return "validation"
            if isinstance(self.error, ToolEnvironmentError):
                return "environment"
            if isinstance(self.error, ToolLogicError):
                return "logic"
            if isinstance(self.error, ToolPolicyViolationError):
                return "policy"
            if isinstance(self.error, ToolRateLimitError):
                return "rate_limit"
        lowered_error = str(self.error).lower()
        if any(
            marker in lowered_error
            for marker in (
                "sem política para a ferramenta",
                "bloqueada pelo modo de execução",
                "comando bloqueado",
                "comando inválido",
                "comando fora da allowlist",
                "path fora da workspace",
            )
        ):
            return "policy"
        return "generic"

    @property
    def error_hint(self) -> str | None:
        """Retorna hint de correção quando disponível."""
        if isinstance(self.error, ToolError):
            hint = self.error.metadata.get("hint")
            if isinstance(hint, str) and hint.strip():
                return hint.strip()
        if self.error_type == "policy":
            return "Respeite a política da ferramenta: ajuste comando/argumentos e tente novamente sem repetir o mesmo bloqueio."
        return None

    @staticmethod
    def _truncate_text_tokens(
        value: str, max_tokens: int, token_counter
    ) -> tuple[str, bool]:
        if token_counter.count_text(value) <= max_tokens:
            return value, False
        marker = "\n…\n"
        if token_counter.count_text(marker) > max_tokens:
            low, high = 0, len(marker)
            best = ""
            while low <= high:
                size = (low + high) // 2
                candidate = marker[:size]
                if token_counter.count_text(candidate) <= max_tokens:
                    best, low = candidate, size + 1
                else:
                    high = size - 1
            return best, True
        low, high = 0, len(value)
        best = marker
        while low <= high:
            kept = (low + high) // 2
            head = (kept + 1) // 2
            tail = kept - head
            candidate = value[:head] + marker + (value[-tail:] if tail else "")
            if token_counter.count_text(candidate) <= max_tokens:
                best, low = candidate, kept + 1
            else:
                high = kept - 1
        return best, True

    def to_prompt_payload(
        self,
        max_chars: int,
        *,
        max_tokens: int | None = None,
        token_counter=None,
    ) -> dict[str, Any]:
        """Retorna payload seguro e truncado para envio ao modelo de linguagem."""
        error_value = (
            str(self.error) if isinstance(self.error, ToolError) else self.error
        )
        error_text = error_value or ""
        hint_value = self.error_hint or ""
        if max_tokens is not None and token_counter is not None:
            content, content_truncated = self._truncate_text_tokens(
                self.content, max(1, max_tokens * 2 // 3), token_counter
            )
            error, error_truncated = self._truncate_text_tokens(
                error_text, max(1, max_tokens // 10), token_counter
            )
            hint, hint_truncated = self._truncate_text_tokens(
                hint_value, max(1, max_tokens // 10), token_counter
            )
        else:
            content, content_truncated = self._truncate_text(self.content, max_chars)
            error, error_truncated = self._truncate_text(error_text, max_chars)
            hint, hint_truncated = self._truncate_text(hint_value, max_chars)

        return {
            "ok": self.ok,
            "content": content,
            "error": error or None,
            "error_type": self.error_type,
            "hint": hint or None,
            "truncated": self.truncated
            or content_truncated
            or error_truncated
            or hint_truncated,
            "exit_code": self.exit_code,
        }

@dataclass(frozen=True, slots=True)
class TrajectoryEvent:
    """Evento semântico explícito destinado à memória de trajetória do run."""

    category: str
    description: str
    retention: str = "relevant"
