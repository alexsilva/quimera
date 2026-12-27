"""
Driver para endpoints compatíveis com a API OpenAI: Ollama, OpenRouter, LM Studio, etc.

Suporta tool calling nativo e streaming interno (coleta tokens sem bloquear no timeout).
A exibição da resposta final segue o pipeline normal do app (show_message).
"""

from __future__ import annotations

import concurrent.futures
import json
import hashlib
import logging
import math
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Optional

from ...domain.agent_run_scope import run_in_current_context
from ..approval_broker import TrustedToolExecutionContext
from ...prompt_templates import PromptText
from ..streaming import apply_stream_diff, normalize_stream_diff
from ..tool_hops import (
    DEFAULT_MAX_TOOL_HOPS,
    MAX_MODEL_REQUESTS_BY_RELIABILITY,  # noqa: F401
    MAX_TOOL_HOPS_BY_RELIABILITY,  # noqa: F401
    get_invalid_tool_loop_threshold,
    get_max_model_requests,
    get_max_tool_hops,
)
from .tool_schemas import resolve_tool_schemas
from ..tool_deferral import (
    TOOL_SEARCH_TOOL_NAME,
    build_exposed_schemas,
    is_api_tool_deferral_enabled,
)
from .prompt_adapter import (
    _build_openai_messages_from_prompt,
    _build_tool_system_prompt,
)
from ..errors import ToolValidationError
from ..models import ToolCall, ToolResult
from ..context.token_counter import DEFAULT_TOKEN_COUNTER, TokenCounter

MAX_TOOL_HOPS = DEFAULT_MAX_TOOL_HOPS

try:
    from openai import OpenAI
    from openai import (
        AuthenticationError as _OAIAuthError,
        NotFoundError as _OAINotFoundError,
        BadRequestError as _OAIBadRequestError,
        RateLimitError as _OAIRateLimitError,
    )
    from openai import (
        APIConnectionError as _OAIConnectionError,
        APITimeoutError as _OAITimeoutError,
        APIStatusError as _OAIStatusError,
    )
except ImportError:
    OpenAI = None  # type: ignore[assignment,misc]
    _OAIAuthError = Exception  # type: ignore[assignment,misc]
    _OAINotFoundError = Exception  # type: ignore[assignment,misc]
    _OAIBadRequestError = Exception  # type: ignore[assignment,misc]
    _OAIRateLimitError = Exception  # type: ignore[assignment,misc]
    _OAIConnectionError = Exception  # type: ignore[assignment,misc]
    _OAITimeoutError = Exception  # type: ignore[assignment,misc]
    _OAIStatusError = Exception  # type: ignore[assignment,misc]


class TransientAPIError(Exception):
    """Erro transitório da API OpenAI-compatible; seguro para retry com backoff.

    ``rate_limited=True`` indica rate limit explícito (HTTP 429) e ativa
    ``rate_limit_detected`` no AgentClient, usando backoff dedicado.
    ``retry_after`` opcional vem do header ``retry-after`` do backend.
    """

    def __init__(
        self,
        message: str,
        *,
        rate_limited: bool = False,
        retry_after: float | None = None,
        user_message: str | None = None,
    ):
        super().__init__(message)
        self.rate_limited = bool(rate_limited)
        self.retry_after = retry_after
        self.retryable = True
        self.user_message = user_message or (
            "O provedor limitou temporariamente as requisições. Tente novamente em instantes."
            if self.rate_limited
            else "Falha temporária ao comunicar com o provedor. Tente novamente."
        )


class FatalAPIError(Exception):
    """Erro fatal da API OpenAI-compatible.

    Não deve ser retryado nem tratado como resposta válida — o modelo,
    a chave ou a requisição são inválidos e o retry não mudaria o resultado.
    """

    def __init__(
        self,
        message: str,
        *,
        cause: Exception | None = None,
        user_message: str | None = None,
    ):
        super().__init__(message)
        self.cause = cause
        self.retryable = False
        self.user_message = user_message or (
            "O provedor rejeitou esta execução. Verifique autenticação, modelo e configuração."
        )


class APIExecutionError(Exception):
    """Falha inesperada durante uma operação do driver OpenAI-compatible."""

    def __init__(
        self,
        *,
        model: str,
        hop: int,
        operation: str,
        cause: Exception,
    ) -> None:
        super().__init__(
            f"Erro inesperado no driver OpenAI-compatible "
            f"(model={model}, hop={hop}, operation={operation}): {cause}"
        )
        self.model = model
        self.hop = hop
        self.operation = operation
        self.cause = cause
        self.retryable = False
        self.user_message = (
            "O driver OpenAI encontrou uma falha interna e encerrou a execução."
        )


def _parse_retry_after(raw) -> float | None:
    """Converte Retry-After (segundos ou HTTP-date) em atraso não negativo."""
    if raw is None:
        return None
    try:
        delay = float(raw)
    except (TypeError, ValueError):
        pass
    else:
        return max(delay, 0.0) if math.isfinite(delay) else None
    try:
        retry_at = parsedate_to_datetime(str(raw))
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max((retry_at - datetime.now(timezone.utc)).total_seconds(), 0.0)


def _api_retry_after(exc: Exception) -> float | None:
    """Lê ``retry-after`` da resposta HTTP quando disponível."""
    headers = getattr(exc, "headers", None)
    if headers is None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
    if headers is None:
        return None
    get = getattr(headers, "get", None)
    if not callable(get):
        return None
    return _parse_retry_after(get("retry-after") or get("Retry-After"))


def _categorize_api_exception(exc: Exception) -> tuple[str, float | None] | None:
    """Classifica uma exceção do SDK em rate_limit/transient/fatal.

    Retorna ``("rate_limit", retry_after)``, ``("transient", None)``,
    ``("fatal", None)`` ou ``None`` para erros não reconhecidos.
    """
    # Erros já categorizados por drivers derivados (ex: codexcloud) passam direto.
    if isinstance(exc, TransientAPIError):
        return ("rate_limit" if exc.rate_limited else "transient"), exc.retry_after
    if isinstance(exc, FatalAPIError):
        return "fatal", None
    if _OAIRateLimitError is not Exception and isinstance(exc, _OAIRateLimitError):
        return "rate_limit", _api_retry_after(exc)
    if _OAIAuthError is not Exception and isinstance(exc, _OAIAuthError):
        return "fatal", None
    if _OAINotFoundError is not Exception and isinstance(exc, _OAINotFoundError):
        return "fatal", None
    if _OAIBadRequestError is not Exception and isinstance(exc, _OAIBadRequestError):
        return "fatal", None
    if _OAIConnectionError is not Exception and isinstance(exc, _OAIConnectionError):
        return "transient", None
    if _OAITimeoutError is not Exception and isinstance(exc, _OAITimeoutError):
        return "transient", None
    if _OAIStatusError is not Exception and isinstance(exc, _OAIStatusError):
        status = getattr(exc, "status_code", None)
        if isinstance(status, int) and (status in {408, 409} or 500 <= status < 600):
            return "transient", None
        return "fatal", None
    return None


def _fatal_api_error_message(exc: Exception) -> str | None:
    """
    Retorna mensagem amigável para erros fatais da API OpenAI-compatible.
    Erros fatais não devem ser retryados — o modelo/chave/request é inválido.
    Retorna None se o erro não for considerado fatal (pode ser transitório).
    """
    if _OAINotFoundError is not Exception and isinstance(exc, _OAINotFoundError):
        body = getattr(exc, "body", None) or {}
        provider = ""
        if isinstance(body, dict):
            meta = (
                body.get("error", {}).get("metadata", {})
                if isinstance(body.get("error"), dict)
                else {}
            )
            provider_name = (
                meta.get("provider_name", "") if isinstance(meta, dict) else ""
            )
            if provider_name:
                provider = f" (provider: {provider_name})"
        return f"Erro fatal: modelo não encontrado{provider}. Verifique o nome do modelo configurado."
    if _OAIAuthError is not Exception and isinstance(exc, _OAIAuthError):
        return "Erro fatal: falha de autenticação na API. Verifique a chave de API configurada."
    if _OAIBadRequestError is not Exception and isinstance(exc, _OAIBadRequestError):
        return "Erro fatal: o provedor rejeitou a requisição como inválida."
    return None


_logger = logging.getLogger(__name__)

# Remove blocos <think>...</think> ou <thinking>...</thinking> que modelos
# OpenAI-compatible emitem. O fechamento é opcional para impedir vazamento de
# reasoning quando o stream termina ou é cancelado no meio do bloco.
_THINK_RE = re.compile(
    r"<think(?:ing)?>.*?(?:</think(?:ing)?>|$)",
    re.DOTALL | re.IGNORECASE,
)

# Trunca tool results para evitar explosão de memória no array messages.
_MAX_TOOL_RESULT_CHARS = 32_000
_MAX_TOOL_LOOP_MESSAGES = 240
_MAX_TOOL_LOOP_CHARS = 240_000

_DEFAULT_OUTPUT_RESERVE_TOKENS = 4_096

# Janela recente do loop de tools mantida com conteúdo integral (em chars).
# Pares mais antigos são compactados antes de qualquer remoção, preservando a
# memória do que já foi feito sem o custo do conteúdo completo.
_RECENT_TOOL_WINDOW_CHARS = 120_000
_MIN_RECENT_PAIRS_FULL = 2
_COMPACTED_ASSISTANT_CHARS = 1_500
_COMPACTED_TOOL_RESULT_CHARS = 700
_COMPACTION_NOTE = (
    "\n…[saída antiga compactada pelo runtime; o conteúdo integral já foi "
    "processado em um hop anterior]"
)


@dataclass(frozen=True)
class ToolLoopBudget:
    """Orçamentos do harness de contexto do loop de tools.

    Os campos *_chars preservam compatibilidade legada. Quando max_tokens é
    informado, o loop usa exclusivamente os campos *_tokens e o contador.
    """

    max_messages: int = _MAX_TOOL_LOOP_MESSAGES
    max_chars: int = _MAX_TOOL_LOOP_CHARS
    recent_window_chars: int = _RECENT_TOOL_WINDOW_CHARS
    max_tool_result_chars: int = _MAX_TOOL_RESULT_CHARS
    max_tokens: int | None = None
    recent_window_tokens: int | None = None
    max_tool_result_tokens: int | None = None


# Ledger de chamadas removidas do contexto: evita que o modelo re-explore
# ações cujos pares foram descartados por limite de espaço.
_LEDGER_HEADER = (
    "[Memória do runtime] Chamadas antigas removidas do contexto por limite de "
    "espaço; não repita estas ações sem um motivo novo:"
)
_MAX_LEDGER_ENTRIES = 300
_MAX_LEDGER_CHARS = 20_000

# O orçamento de tools é apresentado de forma esparsa. Repetir contadores a cada
# request polui o contexto e pode induzir modelos menores a reagirem ao harness
# em vez de continuar o trabalho normalmente.
_FINAL_STRETCH_FRACTION = 10
_MIN_FINAL_STRETCH_HOPS = 4
_TOOLS_UNAVAILABLE_NOTICE = (
    "O runtime encerrou a disponibilidade de ferramentas para esta execução. "
    "Novas chamadas de ferramentas não serão executadas."
)

# Limite padrão de conexões concorrentes ao backend OpenAI-compatible.
# Evita estouro de rate-limit quando múltiplos agentes chamam a API em paralelo.
DEFAULT_MAX_CONNECTIONS = 4
_BACKEND_SEMAPHORE_LOCK = threading.Lock()
_BACKEND_SEMAPHORES: dict[tuple[str, str], "_BackendSemaphore"] = {}


class _BackendSemaphore(threading.Semaphore):
    """Semáforo compartilhado por backend que só aceita limites mais restritivos."""

    # Condição interna do ``threading.Semaphore`` do CPython, que o typeshed
    # não declara; ``tighten_limit``/``release`` sincronizam por ela.
    _cond: threading.Condition

    def __init__(self, max_connections: int) -> None:
        normalized = _normalize_max_connections(max_connections)
        super().__init__(normalized)
        self._limit = normalized
        self._release_debt = 0

    def tighten_limit(self, max_connections: int) -> None:
        """Aplica o menor limite visto sem liberar capacidade extra."""
        normalized = _normalize_max_connections(max_connections)
        with self._cond:
            if normalized >= self._limit:
                return
            active_holders = self._limit - self._value + self._release_debt
            self._limit = normalized
            self._release_debt = max(active_holders - normalized, 0)
            self._value = max(normalized - active_holders, 0)
            if self._value > 0:
                self._cond.notify(self._value)

    def release(self, n: int = 1) -> None:
        if n < 1:
            raise ValueError("n must be one or more")
        with self._cond:
            for _ in range(n):
                if self._release_debt > 0:
                    self._release_debt -= 1
                    continue
                self._value += 1
                self._cond.notify()


# Intervalo de polling ao aguardar slot no semáforo global, permitindo
# checar cancel_event periodicamente em vez de bloquear indefinidamente.
_SEMAPHORE_POLL_INTERVAL = 0.1


def _acquire_semaphore_cancelable(semaphore: threading.Semaphore, cancel_event) -> bool:
    """Adquire `semaphore` com espera cancelável via polling.

    Usa `acquire(timeout=...)` em vez de bloquear indefinidamente, permitindo
    checar `cancel_event` periodicamente sem busy-wait. Retorna True se o
    semáforo foi adquirido (chamador deve liberar exatamente uma vez) ou
    False se `cancel_event` foi sinalizado antes de um slot ficar disponível
    (nenhuma aquisição pendente nesse caso).
    """
    while True:
        if semaphore.acquire(timeout=_SEMAPHORE_POLL_INTERVAL):
            return True
        if cancel_event is not None and cancel_event.is_set():
            return False


def _normalize_max_connections(max_connections: int) -> int:
    try:
        value = int(max_connections)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONNECTIONS
    return value if value > 0 else DEFAULT_MAX_CONNECTIONS


def _backend_semaphore_key(base_url: str, api_key: str) -> tuple[str, str]:
    api_key_fingerprint = hashlib.sha256(str(api_key or "").encode("utf-8")).hexdigest()
    return (
        str(base_url or ""),
        api_key_fingerprint,
    )


def _backend_semaphore(
    base_url: str,
    api_key: str,
    max_connections: int,
) -> _BackendSemaphore:
    max_connections = _normalize_max_connections(max_connections)
    key = _backend_semaphore_key(base_url, api_key)
    with _BACKEND_SEMAPHORE_LOCK:
        semaphore = _BACKEND_SEMAPHORES.get(key)
        if semaphore is None:
            semaphore = _BackendSemaphore(max_connections)
            _BACKEND_SEMAPHORES[key] = semaphore
        else:
            semaphore.tighten_limit(max_connections)
        return semaphore


def _strip_thinking(text: str) -> str:
    """Remove blocos de raciocínio que não devem aparecer na resposta."""
    return _THINK_RE.sub("", text).strip()


def _sanitize_assistant_text(text: str) -> str:
    """Remove apenas blocos de thinking; demais texto do assistente é preservado."""
    return _strip_thinking(text).strip()


def _invalid_tool_signature(result: ToolResult) -> tuple[str, str, str]:
    """Gera assinatura estavel para detectar repeticao do mesmo erro invalido."""
    error_text = re.sub(r"\s+", " ", str(result.error or "").strip().lower())
    if len(error_text) > 256:
        error_text = error_text[:256]
    return result.error_type, result.tool_name, error_text


def _parse_tool_arguments(
    tool_name: str,
    raw_arguments,
) -> tuple[dict, ToolValidationError | None]:
    """Converte argumentos OpenAI sem mascarar JSON invalido como objeto vazio."""
    if raw_arguments in (None, ""):
        return {}, None
    if isinstance(raw_arguments, dict):
        return raw_arguments, None
    try:
        arguments = json.loads(raw_arguments)
    except (json.JSONDecodeError, TypeError):
        _logger.warning(
            "OpenAICompatDriver: falha ao parsear argumentos da tool '%s': %r",
            tool_name,
            raw_arguments,
        )
        return {}, ToolValidationError(
            f"Argumentos JSON invalidos para a ferramenta '{tool_name}'.",
            field="arguments",
            hint="Envie os argumentos como um objeto JSON valido e tente novamente.",
        )
    if not isinstance(arguments, dict):
        return {}, ToolValidationError(
            f"Argumentos da ferramenta '{tool_name}' devem ser um objeto JSON.",
            field="arguments",
            hint="Envie os argumentos como um objeto JSON valido e tente novamente.",
        )
    return arguments, None


def _tool_arguments_message(tc: dict) -> str:
    """Preserva os argumentos emitidos pelo modelo no turno assistant."""
    if tc.get("argument_error") is not None:
        return str(tc.get("raw_arguments") or "")
    return json.dumps(tc["arguments"], ensure_ascii=False)


def _canonical_call_arguments(tc: dict) -> str:
    """Assinatura canônica dos argumentos para detectar chamadas repetidas."""
    if tc.get("argument_error") is not None:
        return str(tc.get("raw_arguments") or "")
    try:
        return json.dumps(tc["arguments"], ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(tc.get("raw_arguments") or "")


def _message_size(message: dict) -> int:
    """Estima tamanho serializado de uma mensagem sem depender de tokenizer."""
    return len(json.dumps(message, ensure_ascii=False, default=str))


def _messages_size(messages: list[dict]) -> int:
    return sum(_message_size(message) for message in messages)


def _context_token_budget(
    context_window: int | None, context_reserve_tokens: int | None
) -> int | None:
    """Retorna o orçamento de entrada em tokens após reservar a saída."""
    if context_window is None:
        return None
    try:
        window = int(context_window)
    except (TypeError, ValueError):
        return None
    if window <= 0:
        return None

    try:
        reserve = (
            int(context_reserve_tokens)
            if context_reserve_tokens is not None
            else _DEFAULT_OUTPUT_RESERVE_TOKENS
        )
    except (TypeError, ValueError):
        reserve = _DEFAULT_OUTPUT_RESERVE_TOKENS
    reserve = max(1, reserve)
    if reserve >= window:
        return 0
    return window - reserve


def _context_scaled_loop_budget(
    context_window: int | None,
    context_reserve_tokens: int | None,
    budget: ToolLoopBudget | None = None,
) -> ToolLoopBudget:
    """Scale tool-history limits to the declared context window."""
    if budget is not None:
        return budget
    base = ToolLoopBudget()
    if context_window is None:
        return base
    try:
        window = int(context_window)
    except (TypeError, ValueError):
        return base
    if window <= 0:
        return base

    try:
        reserve = (
            int(context_reserve_tokens)
            if context_reserve_tokens is not None
            else _DEFAULT_OUTPUT_RESERVE_TOKENS
        )
    except (TypeError, ValueError):
        reserve = _DEFAULT_OUTPUT_RESERVE_TOKENS
    input_tokens = max(1, window - max(1, reserve))
    max_tokens = min(input_tokens * 3 // 4, 128_000)
    return ToolLoopBudget(
        max_messages=max(
            12, min(1_000, int(math.ceil(base.max_messages * window / 128_000)))
        ),
        max_chars=base.max_chars,
        recent_window_chars=base.recent_window_chars,
        max_tool_result_chars=base.max_tool_result_chars,
        max_tokens=max_tokens,
        recent_window_tokens=max(1, max_tokens // 2),
        max_tool_result_tokens=max(1, min(8_000, max_tokens // 8)),
    )


def _truncate_middle(text: str, limit: int) -> str:
    """Keep both the beginning and end of a compacted result."""
    if len(text) <= limit or _COMPACTION_NOTE in text:
        return text
    gap_marker = "…[trecho intermediário omitido]…"
    available = max(0, limit - len(_COMPACTION_NOTE) - len(gap_marker))
    head_size = (available + 1) // 2
    tail_size = available - head_size
    compacted = text[:head_size] + gap_marker
    if tail_size:
        compacted += text[-tail_size:]
    return compacted + _COMPACTION_NOTE


def _truncate_middle_tokens(text: str, limit: int, token_counter: TokenCounter) -> str:
    if token_counter.count_text(text) <= limit:
        return text
    note_present = text.endswith(_COMPACTION_NOTE)
    source = text[: -len(_COMPACTION_NOTE)] if note_present else text
    marker = "…[trecho intermediário omitido]…"
    note = _COMPACTION_NOTE
    if token_counter.count_text(marker + note) > limit:
        note = "\n[compactado]"
    if token_counter.count_text(marker + note) > limit:
        marker, note = "…", ""
    if token_counter.count_text(marker + note) > limit:
        return ""
    low, high = 0, len(source)
    best = marker + note
    while low <= high:
        kept = (low + high) // 2
        head = (kept + 1) // 2
        tail = kept - head
        candidate = source[:head] + marker + (source[-tail:] if tail else "") + note
        if token_counter.count_text(candidate) <= limit:
            best, low = candidate, kept + 1
        else:
            high = kept - 1
    return best


def _compact_pair(
    assistant: dict,
    tools: list[dict],
    *,
    token_counter: TokenCounter | None = None,
    assistant_limit_tokens: int = 1_500,
    tool_limit_tokens: int = 700,
) -> tuple[dict, list[dict]]:
    """Reduz um par antigo do loop a um resumo curto, preservando a estrutura.

    O assistant mantém tool_calls integrais (nome + argumentos são a memória do
    que foi feito); apenas os conteúdos longos são truncados com marcador.
    A operação é idempotente: recompactar produz o mesmo resultado.
    """
    compact_assistant = assistant
    content = assistant.get("content")
    if isinstance(content, str) and (
        token_counter.count_text(content) > assistant_limit_tokens
        if token_counter is not None
        else len(content) > _COMPACTED_ASSISTANT_CHARS
    ):
        compact_assistant = dict(assistant)
        compact_assistant["content"] = (
            _truncate_middle_tokens(content, assistant_limit_tokens, token_counter)
            if token_counter is not None
            else _truncate_middle(content, _COMPACTED_ASSISTANT_CHARS)
        )
    compact_tools: list[dict] = []
    for tool in tools:
        tool_content = tool.get("content")
        if isinstance(tool_content, str) and (
            token_counter.count_text(tool_content) > tool_limit_tokens
            if token_counter is not None
            else len(tool_content) > _COMPACTED_TOOL_RESULT_CHARS
        ):
            compact_tool = dict(tool)
            compact_tool["content"] = (
                _truncate_middle_tokens(tool_content, tool_limit_tokens, token_counter)
                if token_counter is not None
                else _truncate_middle(tool_content, _COMPACTED_TOOL_RESULT_CHARS)
            )
            compact_tools.append(compact_tool)
        else:
            compact_tools.append(tool)
    return compact_assistant, compact_tools


def _ledger_entries_from_message(message: dict) -> list[str]:
    """Extrai as entradas de um ledger previamente injetado no histórico."""
    if message.get("role") != "user":
        return []
    content = message.get("content")
    if not isinstance(content, str) or not content.startswith(_LEDGER_HEADER):
        return []
    return [line[2:] for line in content.splitlines()[1:] if line.startswith("- ")]


def _describe_dropped_calls(assistant: dict) -> list[str]:
    """Resume as chamadas de um par removido para registro no ledger."""
    entries: list[str] = []
    for call in assistant.get("tool_calls") or []:
        function = call.get("function") or {}
        name = function.get("name") or "?"
        arguments = re.sub(r"\s+", " ", str(function.get("arguments") or "")).strip()
        if len(arguments) > 160:
            arguments = arguments[:160] + "…"
        entries.append(f"{name}({arguments})")
    return entries


def _build_ledger_message(entries: list[str]) -> dict:
    kept = entries[-_MAX_LEDGER_ENTRIES:]
    while len(kept) > 1 and sum(len(entry) + 3 for entry in kept) > _MAX_LEDGER_CHARS:
        kept = kept[1:]
    body = "\n".join([_LEDGER_HEADER, *(f"- {entry}" for entry in kept)])
    return {"role": "user", "content": body}


def _prune_tool_loop_messages(
    messages: list[dict],
    budget: ToolLoopBudget | None = None,
    *,
    max_chars: int | None = None,
    token_counter: TokenCounter | None = None,
) -> list[dict]:
    """Compacta e limita o histórico do loop de tools sem apagar a memória.

    Política em camadas, aplicada apenas quando o histórico excede os limites:
    1. Pares (assistant + resultados) fora da janela recente são compactados —
       o modelo mantém o registro do que já fez sem o custo do conteúdo integral.
    2. Se ainda exceder, os pares mais antigos são removidos e as chamadas
       removidas ficam registradas em uma mensagem-ledger, evitando re-exploração.
    3. Um único par excedente tem os resultados mais antigos descartados,
       mantendo ao menos o mais recente.
    O prefixo (prompt, conversa e ledger anterior) nunca é removido, e os
    invariantes assistant/tool_call_id são preservados em todas as fases.
    """
    if budget is None:
        budget = ToolLoopBudget()
    messages = _clean_message_sequence(messages)
    effective_max_chars = budget.max_chars
    if max_chars is not None:
        effective_max_chars = max(0, min(effective_max_chars, int(max_chars)))
    token_mode = token_counter is not None and budget.max_tokens is not None

    def size(items):
        return (
            token_counter.count_messages(items) if token_mode else _messages_size(items)
        )

    limit = budget.max_tokens if token_mode else effective_max_chars
    recent_limit = (
        (budget.recent_window_tokens or max(1, (budget.max_tokens or 0) // 2))
        if token_mode
        else budget.recent_window_chars
    )
    result_limit = (
        (budget.max_tool_result_tokens or 700)
        if token_mode
        else _COMPACTED_TOOL_RESULT_CHARS
    )

    def compact(pair):
        return (
            _compact_pair(
                *pair, token_counter=token_counter, tool_limit_tokens=result_limit
            )
            if token_mode
            else _compact_pair(*pair)
        )

    if len(messages) <= budget.max_messages and size(messages) <= limit:
        return messages

    # O loop de tools sempre anexa pares ao final; tudo antes do primeiro par
    # da cauda é prefixo imutável (prompt, conversa e ledger anterior).
    boundary = len(messages)
    while boundary > 0:
        candidate = messages[boundary - 1]
        role = candidate.get("role")
        if role == "tool" or (role == "assistant" and candidate.get("tool_calls")):
            boundary -= 1
            continue
        break
    prefix = list(messages[:boundary])
    tail = messages[boundary:]

    ledger_entries: list[str] = []
    if prefix:
        ledger_entries = _ledger_entries_from_message(prefix[-1])
        if ledger_entries:
            prefix.pop()

    # Após a limpeza a cauda é bem formada: cada assistant seguido dos seus results.
    pairs: list[tuple[dict, list[dict]]] = []
    for msg in tail:
        if msg.get("role") == "assistant":
            pairs.append((msg, []))
        elif pairs:
            pairs[-1][1].append(msg)

    def _rebuild() -> list[dict]:
        rebuilt = list(prefix)
        if ledger_entries:
            rebuilt.append(_build_ledger_message(ledger_entries))
        for assistant, tools in pairs:
            rebuilt.append(assistant)
            rebuilt.extend(tools)
        return rebuilt

    def _over_budget(candidate_messages: list[dict]) -> bool:
        return (
            len(candidate_messages) > budget.max_messages
            or size(candidate_messages) > limit
        )

    # Fase 1: compacta pares fora da janela recente (na unidade do orçamento),
    # garantindo os _MIN_RECENT_PAIRS_FULL pares mais novos sempre integrais.
    keep_full_from = 0
    cumulative = 0
    for index in range(len(pairs) - 1, -1, -1):
        assistant, tools = pairs[index]
        pair_size = size([assistant, *tools])
        if (
            cumulative + pair_size > recent_limit
            and index < len(pairs) - _MIN_RECENT_PAIRS_FULL
        ):
            keep_full_from = index + 1
            break
        cumulative += pair_size
    for index in range(keep_full_from):
        pairs[index] = compact(pairs[index])

    # Fase 2: remove pares mais antigos (registrando no ledger) até caber.
    # Um par ainda integral é compactado antes de ser candidato à remoção.
    result = _rebuild()
    while _over_budget(result) and len(pairs) > 1:
        if keep_full_from == 0:
            pairs[0] = compact(pairs[0])
            keep_full_from = 1
        else:
            dropped_assistant, _dropped_tools = pairs.pop(0)
            ledger_entries.extend(_describe_dropped_calls(dropped_assistant))
            keep_full_from -= 1
        result = _rebuild()

    # Fase 3: um único par excedente perde os resultados mais antigos, mas
    # mantém ao menos o mais recente mesmo que o orçamento continue estourado.
    if _over_budget(result) and pairs:
        assistant, tools = compact(pairs[0])
        kept_tools: list[dict] = []
        for tool in reversed(tools):
            candidate_tools = [tool, *kept_tools]
            kept_ids = {t.get("tool_call_id") for t in candidate_tools}
            clean_assistant = dict(assistant)
            clean_assistant["tool_calls"] = [
                call
                for call in assistant.get("tool_calls", [])
                if call.get("id") in kept_ids
            ]
            candidate_messages = list(prefix)
            if ledger_entries:
                candidate_messages.append(_build_ledger_message(ledger_entries))
            candidate_messages.extend([clean_assistant, *candidate_tools])
            if kept_tools and _over_budget(candidate_messages):
                break
            kept_tools = candidate_tools
        kept_ids = {t.get("tool_call_id") for t in kept_tools}
        clean_assistant = dict(assistant)
        clean_assistant["tool_calls"] = [
            call
            for call in assistant.get("tool_calls", [])
            if call.get("id") in kept_ids
        ]
        pairs[0] = (clean_assistant, kept_tools)
        result = _rebuild()

    return result


def _prune_request_messages(
    messages: list[dict],
    tools: list[dict],
    *,
    context_window: int | None,
    context_reserve_tokens: int | None,
    extra_tokens: int = 0,
    loop_budget: ToolLoopBudget | None = None,
    token_counter: TokenCounter = DEFAULT_TOKEN_COUNTER,
) -> tuple[list[dict], bool]:
    """Roll old context only when the connection declares a context window.

    Connections without ``context_window`` are left untouched. With a window,
    old plain conversation is discarded first, then old tool-call pairs are
    compacted/removed while preserving system messages, the current user turn
    and assistant/tool structural invariants.
    """
    token_budget = _context_token_budget(context_window, context_reserve_tokens)
    if token_budget is None:
        return list(messages), True

    message_budget = max(
        0, token_budget - token_counter.count_tools(tools) - max(0, int(extra_tokens))
    )
    pruned = _clean_message_sequence(messages)
    if token_counter.count_messages(pruned) <= message_budget:
        return pruned, True

    current_user = next(
        (message for message in reversed(pruned) if message.get("role") == "user"),
        None,
    )
    protected_user_id = id(current_user) if current_user is not None else None

    def _drop_oldest_plain_message() -> bool:
        for index, message in enumerate(pruned):
            if id(message) == protected_user_id:
                continue
            if message.get("role") not in {"user", "assistant"}:
                continue
            if message.get("tool_calls"):
                continue
            pruned.pop(index)
            return True
        return False

    # Prefer forgetting old conversation over recent discoveries from tools.
    while (
        token_counter.count_messages(pruned) > message_budget
        and _drop_oldest_plain_message()
    ):
        pass
    if token_counter.count_messages(pruned) <= message_budget:
        return pruned, True

    # Once plain history has rolled out, compact/drop the oldest complete tool
    # pairs. This helper preserves assistant/tool_call_id invariants.
    pruned = _prune_tool_loop_messages(
        pruned,
        loop_budget,
        max_chars=loop_budget.max_chars
        if loop_budget is not None
        else _MAX_TOOL_LOOP_CHARS,
        token_counter=token_counter,
    )
    if token_counter.count_messages(pruned) <= message_budget:
        return pruned, True

    # Tool compaction may create a bounded ledger. If even that does not fit,
    # the ledger is older context and may roll out too; the current user turn
    # remains protected by identity.
    while token_counter.count_messages(pruned) > message_budget:
        removable_index = next(
            (
                index
                for index, message in enumerate(pruned)
                if id(message) != protected_user_id
                and message.get("role") in {"user", "assistant"}
                and not message.get("tool_calls")
            ),
            None,
        )
        if removable_index is None:
            break
        pruned.pop(removable_index)

    return pruned, token_counter.count_messages(pruned) <= message_budget


def _clean_message_sequence(messages: list[dict]) -> list[dict]:
    """Remove mensagens órfãs do loop de tools preservando o restante em ordem.

    - tool sem assistant anterior com tool_call_id correspondente é descartada;
    - assistant com tool_calls sem nenhum resultado vira mensagem de texto
      simples (se tiver conteúdo) ou é descartada;
    - tool_calls sem resultado correspondente são filtrados do assistant;
    - todas as demais mensagens (system/user/assistant de conversa) são
      preservadas na posição original — essencial para históricos com papéis
      reais (ex.: codexcloud), que intercalam conversa e pares de tools.
    """
    cleaned: list[dict] = []
    index = 0
    while index < len(messages):
        msg = messages[index]
        role = msg.get("role")
        if role == "tool":
            # Órfã: um assistant válido teria consumido esta mensagem abaixo.
            index += 1
            continue
        if role == "assistant" and msg.get("tool_calls"):
            tool_calls = msg.get("tool_calls", [])
            call_ids = {call.get("id") for call in tool_calls if call.get("id")}
            index += 1
            tool_results: list[dict] = []
            while index < len(messages) and messages[index].get("role") == "tool":
                tool_msg = messages[index]
                if tool_msg.get("tool_call_id") in call_ids:
                    tool_results.append(tool_msg)
                index += 1
            result_ids = {result.get("tool_call_id") for result in tool_results}
            matched_calls = [
                call for call in tool_calls if call.get("id") in result_ids
            ]
            if matched_calls:
                clean_assistant = dict(msg)
                clean_assistant["tool_calls"] = matched_calls
                cleaned.append(clean_assistant)
                cleaned.extend(tool_results)
            elif str(msg.get("content") or "").strip():
                clean_assistant = dict(msg)
                clean_assistant.pop("tool_calls", None)
                cleaned.append(clean_assistant)
            continue
        cleaned.append(msg)
        index += 1
    return cleaned


class _SecretStr:
    """Máscara string sensível em repr/logs."""

    def __init__(self, value: str) -> None:
        self._value = value

    def __repr__(self) -> str:
        return "'******'"

    def __str__(self) -> str:
        return self._value

    def get_secret_value(self) -> str:
        return self._value


class ToolCallingDriver:
    """Harness neutro de tool calling compartilhado pelos drivers de API.

    Esta classe concentra histórico, pruning, limites de hops, cancelamento e
    execução de tools. O transporte é fornecido por ``_chat_streaming``;
    ``OpenAICompatDriver`` implementa o transporte Chat Completions e o driver
    cloud fornece o seu próprio transporte HTTP/SSE.

    Uso com Ollama local:
        driver = OpenAICompatDriver(
            model="qwen3-coder:30b",
            base_url="http://localhost:11434/v1",
        )

    Uso com OpenAI:
        driver = OpenAICompatDriver(
            model="gpt-4o",
            base_url="https://api.openai.com/v1",
            api_key="sk-...",
        )

    Um semáforo global por backend/API key limita o número de chamadas
    concorrentes ao mesmo backend para evitar estouro de rate-limit quando
    múltiplos agentes compartilham provider.
    """

    # Transporte implementado pela subclasse concreta (OpenAICompatDriver,
    # CloudDriver); a classe base só o declara.
    _chat_streaming: Callable[..., tuple[str, list[dict]]]

    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str = "ollama",
        timeout: Optional[float] = None,
        tool_use_reliability: str = "medium",
        extra_body: Optional[dict] = None,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        max_model_requests: int | None = None,
        loop_budget: ToolLoopBudget | None = None,
        context_window: int | None = None,
        context_reserve_tokens: int | None = None,
        token_counter: TokenCounter | None = None,
    ) -> None:
        """Inicializa o harness sem criar cliente de um provedor específico.
        extra_body: dicionário opcional mesclado no corpo da requisição (ex: {"thinking": {"type": "enabled"}}).
        max_connections: limite de chamadas concorrentes ao backend (padrão: 4).
        max_model_requests: orçamento de requests por execução; None preserva
            o limite histórico associado a tool_use_reliability.
        loop_budget: orçamentos explícitos do loop de tools. Quando omitidos,
            são escalados conforme context_window; sem janela declarada,
            preservam os defaults de ToolLoopBudget."""
        self._semaphore = _backend_semaphore(base_url, api_key, max_connections)
        self.model = model
        self._api_key = _SecretStr(api_key)
        self._transport_name = "openai_compat"
        self._server_origin = "openai_compat_driver"
        self._close_lock = threading.Lock()
        self._closed = False
        self.tool_use_reliability = str(tool_use_reliability or "medium").lower()
        default_request_budget = get_max_model_requests(self.tool_use_reliability)
        if max_model_requests is None:
            normalized_request_budget = default_request_budget
        else:
            try:
                normalized_request_budget = int(max_model_requests)
            except (TypeError, ValueError):
                normalized_request_budget = default_request_budget
        self.max_model_requests = (
            normalized_request_budget
            if normalized_request_budget > 0
            else default_request_budget
        )
        self.extra_body = dict(extra_body) if extra_body else None
        try:
            normalized_context_window = (
                int(context_window) if context_window is not None else None
            )
        except (TypeError, ValueError):
            normalized_context_window = None
        self.context_window = (
            normalized_context_window
            if normalized_context_window and normalized_context_window > 0
            else None
        )
        try:
            normalized_output_tokens = (
                int(context_reserve_tokens)
                if context_reserve_tokens is not None
                else None
            )
        except (TypeError, ValueError):
            normalized_output_tokens = None
        self.context_reserve_tokens = (
            normalized_output_tokens
            if normalized_output_tokens and normalized_output_tokens > 0
            else None
        )
        self._token_counter = token_counter or DEFAULT_TOKEN_COUNTER
        self._loop_budget = _context_scaled_loop_budget(
            self.context_window,
            self.context_reserve_tokens,
            loop_budget,
        )

    def _build_messages_from_prompt(self, prompt: PromptText) -> list[dict]:
        """Converte o prompt preservando os papéis reais da conversa recente."""
        return _build_openai_messages_from_prompt(
            prompt,
            split_recent_conversation=True,
        )

    def _build_turn_guidance(self, hop: int, tool_request_limit: int) -> str:
        """Expõe o orçamento efetivo de tools apenas em marcos úteis do turno.

        A mensagem é efêmera e enviada como ``system`` somente no request
        corrente. O modelo é avisado no início, no meio e ao entrar na reta
        final, sem receber contadores mutáveis em todo hop.
        """
        if tool_request_limit <= 0 or hop < 0 or hop >= tool_request_limit:
            return ""

        remaining = tool_request_limit - hop
        if hop == 0:
            return (
                "Orçamento de ferramentas: esta execução permite até "
                f"{tool_request_limit} rodadas com ferramentas. Quando esse limite "
                "for atingido, o runtime encerrará novas ferramentas e preservará "
                "uma resposta final sem ferramentas."
            )

        midpoint_hop = tool_request_limit // 2
        final_stretch = max(
            tool_request_limit // _FINAL_STRETCH_FRACTION,
            _MIN_FINAL_STRETCH_HOPS,
        )
        # Para budgets pequenos, mantém o aviso final depois do midpoint sempre
        # que houver espaço para ambos os marcos.
        final_stretch_hop = min(
            max(tool_request_limit - final_stretch, midpoint_hop + 1),
            tool_request_limit - 1,
        )

        if hop == midpoint_hop:
            return (
                "Checkpoint do orçamento de ferramentas: "
                f"{hop} de {tool_request_limit} rodadas foram usadas; "
                f"restam {remaining}."
            )
        if hop == final_stretch_hop:
            return (
                "Orçamento de ferramentas próximo do fim: restam "
                f"{remaining} de {tool_request_limit} rodadas. Ao atingir o limite, "
                "o runtime desabilitará novas ferramentas."
            )
        return ""

    @staticmethod
    def _tool_call_is_parallel_safe(tool_executor, tc: dict) -> bool:
        """Consulta a classificação fail-closed publicada pelo executor."""
        if tc.get("argument_error") is not None:
            # A call inválida só produz um ToolResult local e não toca estado.
            return True
        checker = getattr(tool_executor, "is_parallel_safe", None)
        if not callable(checker):
            return False
        try:
            call = ToolCall(
                name=tc["name"],
                arguments=tc["arguments"],
                call_id=tc.get("id"),
            )
            decision = checker(call)
        except Exception as exc:
            _logger.debug(
                "_tool_call_is_parallel_safe: checker falhou para %s: %s",
                tc.get("name"),
                exc,
            )
            return False
        # Contrato booleano e fail-closed: só ``True`` habilita concorrência.
        if decision is not True:
            return False

        # Prompts humanos têm ordem observável. Mesmo uma leitura marcada como
        # segura vira barreira quando path/policy exigiria autorização.
        approval_checker = getattr(tool_executor, "would_require_approval", None)
        if callable(approval_checker):
            try:
                if approval_checker(call) is True:
                    return False
            except Exception as exc:
                _logger.debug(
                    "would_require_approval falhou para %s: %s", call.name, exc
                )
                return False
        return True

    def _execute_one_tool_call(
        self,
        tc: dict,
        tool_executor,
        *,
        agent_name: str | None,
        parent_agent: str | None,
        run_id: str | None,
        progress_callback,
        cancel_event,
        begin_tool_execution,
        end_tool_execution,
        on_tool_call,
        notify_call: bool,
        bind_worker_context: bool,
        approval_scope: str | None,
        approval_cancel_event,
    ) -> ToolResult | None:
        """Executa uma call e devolve ``None`` quando perde a fronteira de cancelamento."""
        if cancel_event is not None and cancel_event.is_set():
            return None

        argument_error = tc.get("argument_error")
        if argument_error is not None:
            return ToolResult(
                ok=False,
                tool_name=tc["name"],
                error=argument_error,
                data={"tool_call_id": tc["id"]},
            )

        if notify_call and on_tool_call is not None:
            on_tool_call(tc["name"], tc["arguments"], tool_call_id=tc["id"])
        if cancel_event is not None and cancel_event.is_set():
            return None

        tool_boundary_entered = True
        if begin_tool_execution is not None:
            tool_boundary_entered = bool(begin_tool_execution())
        if not tool_boundary_entered:
            return None

        scope_binder = getattr(tool_executor, "bind_thread_approval_scope", None)
        cancel_binder = getattr(tool_executor, "bind_approval_cancel_event", None)
        previous_scope = None
        previous_cancel_event = None
        # Binder já chamado, a restaurar no finally; None quando não houve bind.
        bound_scope_binder: Callable[[str | None], object] | None = None
        bound_cancel_binder: Callable[[object], object] | None = None
        try:
            if bind_worker_context and callable(scope_binder):
                previous_scope = scope_binder(approval_scope)
                bound_scope_binder = scope_binder
            if bind_worker_context and callable(cancel_binder):
                previous_cancel_event = cancel_binder(approval_cancel_event)
                bound_cancel_binder = cancel_binder
            return self._execute_tool(
                tc,
                tool_executor,
                agent_name=agent_name,
                parent_agent=parent_agent,
                run_id=run_id,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
            )
        finally:
            if bound_cancel_binder is not None:
                bound_cancel_binder(previous_cancel_event)
            if bound_scope_binder is not None:
                bound_scope_binder(previous_scope)
            if end_tool_execution is not None:
                end_tool_execution()

    def _execute_tool_calls(
        self,
        tool_calls: list[dict],
        tool_executor,
        *,
        hop: int,
        agent_name: str | None,
        parent_agent: str | None,
        run_id: str | None,
        progress_callback,
        cancel_event,
        begin_tool_execution,
        end_tool_execution,
        on_tool_call,
        on_tool_result,
    ) -> list[ToolResult] | None:
        """Executa runs adjacentes de calls read-only em paralelo.

        Calls mutantes, interativas e desconhecidas são barreiras seriais. Os
        resultados retornam na ordem emitida pelo modelo, enquanto callbacks de
        conclusão refletem a ordem real em que cada call termina.
        """
        results: list[ToolResult | None] = [None] * len(tool_calls)

        approval_scope = None
        scope_getter = getattr(tool_executor, "get_thread_approval_scope", None)
        if callable(scope_getter):
            approval_scope = scope_getter()
        approval_cancel_event = cancel_event
        cancel_getter = getattr(
            tool_executor,
            "get_thread_approval_cancel_event",
            None,
        )
        if callable(cancel_getter):
            bound_cancel_event = cancel_getter()
            if bound_cancel_event is not None:
                approval_cancel_event = bound_cancel_event

        def publish(index: int, result: ToolResult) -> None:
            results[index] = result
            _logger.info(
                "OpenAICompatDriver: tool=%s ok=%s hop=%d",
                tool_calls[index]["name"],
                result.ok,
                hop,
            )
            if on_tool_result is not None:
                on_tool_result(result)

        index = 0
        while index < len(tool_calls):
            if cancel_event is not None and cancel_event.is_set():
                return None

            if not self._tool_call_is_parallel_safe(tool_executor, tool_calls[index]):
                result = self._execute_one_tool_call(
                    tool_calls[index],
                    tool_executor,
                    agent_name=agent_name,
                    parent_agent=parent_agent,
                    run_id=run_id,
                    progress_callback=progress_callback,
                    cancel_event=cancel_event,
                    begin_tool_execution=begin_tool_execution,
                    end_tool_execution=end_tool_execution,
                    on_tool_call=on_tool_call,
                    notify_call=True,
                    bind_worker_context=False,
                    approval_scope=approval_scope,
                    approval_cancel_event=approval_cancel_event,
                )
                if result is None or (
                    cancel_event is not None and cancel_event.is_set()
                ):
                    return None
                publish(index, result)
                index += 1
                continue

            group_end = index + 1
            while group_end < len(tool_calls) and self._tool_call_is_parallel_safe(
                tool_executor,
                tool_calls[group_end],
            ):
                group_end += 1
            group_indexes = list(range(index, group_end))
            executable_count = sum(
                tool_calls[item].get("argument_error") is None for item in group_indexes
            )
            # Só um lote com duas ou mais calls executáveis consulta o limite;
            # calls inválidas são seguras por construção e não tocam o executor.
            max_workers = (
                tool_executor.config.max_parallel_tool_calls
                if executable_count > 1
                else 1
            )

            if max_workers <= 1:
                for item in group_indexes:
                    result = self._execute_one_tool_call(
                        tool_calls[item],
                        tool_executor,
                        agent_name=agent_name,
                        parent_agent=parent_agent,
                        run_id=run_id,
                        progress_callback=progress_callback,
                        cancel_event=cancel_event,
                        begin_tool_execution=begin_tool_execution,
                        end_tool_execution=end_tool_execution,
                        on_tool_call=on_tool_call,
                        notify_call=True,
                        bind_worker_context=False,
                        approval_scope=approval_scope,
                        approval_cancel_event=approval_cancel_event,
                    )
                    if result is None or (
                        cancel_event is not None and cancel_event.is_set()
                    ):
                        return None
                    publish(item, result)
                index = group_end
                continue

            if on_tool_call is not None:
                for item in group_indexes:
                    tc = tool_calls[item]
                    if tc.get("argument_error") is None:
                        on_tool_call(
                            tc["name"],
                            tc["arguments"],
                            tool_call_id=tc["id"],
                        )

            workers = min(max_workers, executable_count)
            _logger.debug(
                "OpenAICompatDriver: parallel tool batch size=%d workers=%d hop=%d",
                len(group_indexes),
                workers,
                hop,
            )
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=workers,
                thread_name_prefix="model-tool",
            ) as pool:
                future_indexes = {
                    pool.submit(
                        run_in_current_context(self._execute_one_tool_call),
                        tool_calls[item],
                        tool_executor,
                        agent_name=agent_name,
                        parent_agent=parent_agent,
                        run_id=run_id,
                        progress_callback=progress_callback,
                        cancel_event=cancel_event,
                        begin_tool_execution=begin_tool_execution,
                        end_tool_execution=end_tool_execution,
                        on_tool_call=on_tool_call,
                        notify_call=False,
                        bind_worker_context=True,
                        approval_scope=approval_scope,
                        approval_cancel_event=approval_cancel_event,
                    ): item
                    for item in group_indexes
                }
                aborted = False
                for future in concurrent.futures.as_completed(future_indexes):
                    item = future_indexes[future]
                    try:
                        result = future.result()
                    except Exception as exc:  # noqa: BLE001
                        result = ToolResult(
                            ok=False,
                            tool_name=tool_calls[item]["name"],
                            error=f"Falha inesperada: {exc}",
                            data={"tool_call_id": tool_calls[item]["id"]},
                        )
                    if result is None:
                        aborted = True
                        continue
                    if cancel_event is None or not cancel_event.is_set():
                        publish(item, result)

            if aborted or (cancel_event is not None and cancel_event.is_set()):
                return None
            index = group_end

        if any(result is None for result in results):
            return None
        return [result for result in results if result is not None]

    def run(
        self,
        prompt: PromptText,
        tool_executor=None,
        agent_name: str | None = None,
        parent_agent: str | None = None,
        run_id: str | None = None,
        on_tool_call=None,
        on_tool_result=None,
        on_tool_abort=None,
        on_text_chunk=None,
        progress_callback=None,
        quiet=False,
        cancel_event=None,
        begin_tool_execution=None,
        end_tool_execution=None,
    ) -> Optional[str]:
        """
        Executa o agente com o prompt dado tratando o loop de tool calling internamente.

        Args:
            prompt: Prompt completo construído pelo PromptBuilder.
            tool_executor: Instância de ToolExecutor para executar tool calls.
                           Se None, o agente responde sem ferramentas.
            on_tool_call: Callback opcional chamado antes de cada tool call.
                          Assinatura: on_tool_call(name: str, args: dict) -> None
            on_tool_result: Callback opcional chamado após cada tool result.
                            Assinatura: on_tool_result(result: ToolResult) -> None

        Returns:
            Texto final da resposta do modelo, ou None em caso de falha.
        """
        tools = resolve_tool_schemas(tool_executor) if tool_executor is not None else []
        # AgentGateway fornece o ID observado pela sessão. Entradas diretas
        # (como o REPL do driver) ainda recebem um escopo novo por invocation,
        # evitando que uma leitura de turno anterior autorize a próxima.
        run_id = run_id or f"native-openai:{uuid.uuid4()}"
        # Deferral de schemas: expõe só o conjunto essencial + search_tools; as
        # habilitadas via search_tools entram no array do hop seguinte. O set é
        # local ao run — sem estado global, cada execução tem o próprio escopo.
        deferral_enabled = bool(tools) and is_api_tool_deferral_enabled(
            getattr(tool_executor, "config", None)
        )
        enabled_deferred_tools: set[str] = set()
        # Tratamento rápido de cancelamento cooperativo antes de iniciar
        if cancel_event is not None and cancel_event.is_set():
            return None

        # O semáforo é adquirido por _chat apenas durante cada request HTTP.
        # Tools locais e aprovações não consomem slots do backend.
        try:
            if cancel_event is not None and cancel_event.is_set():
                return None

            messages: list[dict] = []
            max_tool_hops = get_max_tool_hops(self.tool_use_reliability)
            # Reserva um request final sem tools para que o modelo possa responder
            # quando o runtime encerrar a disponibilidade de ferramentas.
            tool_request_limit = (
                min(max_tool_hops, max(self.max_model_requests - 1, 0)) if tools else 0
            )
            tool_system_message = None
            if tools:
                initial_tools_view = (
                    build_exposed_schemas(tools, enabled_deferred_tools)
                    if deferral_enabled
                    else tools
                )
                tool_names = [t["function"]["name"] for t in initial_tools_view]
                config = getattr(tool_executor, "config", None)
                workspace = getattr(config, "workspace", None)
                workspace_root = workspace.cwd if workspace is not None else None
                shell_allowlist = getattr(
                    getattr(tool_executor, "config", None), "shell_allowlist", None
                )
                tool_system_message = {
                    "role": "system",
                    "content": _build_tool_system_prompt(
                        tool_names, workspace_root, shell_allowlist
                    ),
                }
                messages.append(tool_system_message)
            messages.extend(self._build_messages_from_prompt(prompt))
            # Assinaturas de chamadas já executadas -> hop em que ocorreram.
            # Usado para avisar o modelo quando ele repete uma ação idêntica.
            executed_call_hops: dict[tuple[str, str], int] = {}

            last_invalid_signature: tuple[str, str, str] | None = None
            consecutive_invalid_signature_count = 0
            max_consecutive_invalid_signatures = get_invalid_tool_loop_threshold(
                self.tool_use_reliability
            )

            try:
                for hop in range(tool_request_limit + 1):
                    if cancel_event is not None and cancel_event.is_set():
                        return None

                    final_without_tools = bool(tools) and hop == tool_request_limit
                    if final_without_tools:
                        request_tools = []
                    elif deferral_enabled:
                        request_tools = build_exposed_schemas(
                            tools, enabled_deferred_tools
                        )
                    else:
                        request_tools = tools

                    guidance_text = ""
                    if final_without_tools:
                        tool_end_reason = (
                            "max_tool_hops"
                            if tool_request_limit == max_tool_hops
                            else "max_model_requests"
                        )
                        _logger.warning(
                            "OpenAICompatDriver: tool execution ended reason=%s",
                            tool_end_reason,
                        )
                        if on_tool_abort is not None:
                            on_tool_abort(tool_end_reason)
                        guidance_text = _TOOLS_UNAVAILABLE_NOTICE
                    elif tools:
                        guidance_text = self._build_turn_guidance(
                            hop,
                            tool_request_limit,
                        )

                    guidance_message = (
                        {"role": "system", "content": guidance_text}
                        if guidance_text
                        else None
                    )
                    request_source_messages = messages
                    if final_without_tools and tool_system_message is not None:
                        request_source_messages = [
                            message
                            for message in messages
                            if message is not tool_system_message
                        ]

                    request_messages, fits_context = _prune_request_messages(
                        request_source_messages,
                        request_tools,
                        context_window=self.context_window,
                        context_reserve_tokens=self.context_reserve_tokens,
                        extra_tokens=(
                            self._token_counter.count_messages([guidance_message])
                            if guidance_message
                            else 0
                        ),
                        loop_budget=self._loop_budget,
                        token_counter=self._token_counter,
                    )
                    if fits_context and guidance_message is not None:
                        request_messages = [guidance_message, *request_messages]
                    if not fits_context:
                        _logger.warning(
                            "OpenAICompatDriver: request protected content exceeds configured context window model=%s context_window=%s",
                            self.model,
                            self.context_window,
                        )
                        if on_tool_abort is not None:
                            on_tool_abort("context_window")
                        return "Falha: o contexto essencial da requisição excede a janela configurada do modelo."
                    try:
                        response_text, tool_calls = self._chat(
                            request_messages,
                            request_tools,
                            cancel_event=cancel_event,
                            on_text_chunk=on_text_chunk,
                        )
                    except Exception as exc:
                        _logger.error(
                            "OpenAICompatDriver: API error on hop %d: %s", hop, exc
                        )
                        if isinstance(exc, (FatalAPIError, TransientAPIError)):
                            raise
                        categorization = _categorize_api_exception(exc)
                        if categorization is None:
                            raise APIExecutionError(
                                model=self.model,
                                hop=hop,
                                operation="chat_completion",
                                cause=exc,
                            ) from exc
                        category, retry_after = categorization
                        if category == "fatal":
                            safe_message = _fatal_api_error_message(exc) or (
                                "Erro fatal: o provedor rejeitou a execução."
                            )
                            raise FatalAPIError(
                                safe_message,
                                cause=exc,
                                user_message=safe_message,
                            ) from exc
                        if category in ("rate_limit", "transient"):
                            raise TransientAPIError(
                                f"Erro transitório da API ({self.model}): {exc}",
                                rate_limited=(category == "rate_limit"),
                                retry_after=retry_after,
                            ) from exc
                        return None

                    # Não envia blocos de raciocínio ao usuário nem os reinsere
                    # no histórico intermediário do loop de tools.
                    response_text = _sanitize_assistant_text(response_text)

                    if cancel_event is not None and cancel_event.is_set():
                        # Streaming pode terminar por cancelamento depois de
                        # já produzir texto válido. Preserve somente essa saída
                        # textual parcial; nunca continue uma sequência parcial
                        # de chamadas de ferramenta.
                        if response_text and not tool_calls:
                            return response_text
                        return None

                    if not tool_calls:
                        return response_text or None

                    if final_without_tools:
                        _logger.warning(
                            "OpenAICompatDriver: backend returned tool calls after tools were disabled"
                        )
                        return (
                            response_text
                            or "A execução de ferramentas foi encerrada pelo runtime."
                        )

                    # Adiciona turno do assistente com os tool calls
                    assistant_msg: dict = {
                        "role": "assistant",
                        "content": response_text or "",
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": _tool_arguments_message(tc),
                                },
                            }
                            for tc in tool_calls
                        ],
                    }
                    messages.append(assistant_msg)

                    # Executa runs adjacentes de tools explicitamente seguras
                    # em paralelo; mutações/interações permanecem como barreiras.
                    abort_invalid_loop = False
                    saw_invalid_result = False
                    tool_results = self._execute_tool_calls(
                        tool_calls,
                        tool_executor,
                        hop=hop,
                        agent_name=agent_name,
                        parent_agent=parent_agent,
                        run_id=run_id,
                        progress_callback=progress_callback,
                        cancel_event=cancel_event,
                        begin_tool_execution=begin_tool_execution,
                        end_tool_execution=end_tool_execution,
                        on_tool_call=on_tool_call,
                        on_tool_result=on_tool_result,
                    )
                    if tool_results is None:
                        return None

                    # O histórico segue a ordem original das tool calls, como
                    # exigem Chat Completions, Responses e Messages APIs.
                    for tc, result in zip(tool_calls, tool_results):
                        if (
                            deferral_enabled
                            and tc["name"] == TOOL_SEARCH_TOOL_NAME
                            and result.ok
                            and isinstance(result.data, dict)
                        ):
                            newly_enabled = result.data.get("enabled_tools") or ()
                            enabled_deferred_tools.update(
                                str(name) for name in newly_enabled
                            )
                        payload = result.to_prompt_payload(
                            self._loop_budget.max_tool_result_chars,
                            max_tokens=self._loop_budget.max_tool_result_tokens,
                            token_counter=self._token_counter,
                        )
                        signature = (tc["name"], _canonical_call_arguments(tc))
                        previous_hop = executed_call_hops.get(signature)
                        if previous_hop is not None:
                            payload["runtime_note"] = (
                                f"Chamada idêntica já executada no hop {previous_hop} "
                                "desta mesma execução. Evite repetir ações sem um motivo "
                                "novo; aproveite o que já observou."
                            )
                        executed_call_hops[signature] = hop
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "content": json.dumps(payload, ensure_ascii=False),
                            }
                        )
                        if self._is_invalid_tool_result(result):
                            saw_invalid_result = True
                            invalid_signature = _invalid_tool_signature(result)
                            if last_invalid_signature == invalid_signature:
                                consecutive_invalid_signature_count += 1
                            else:
                                last_invalid_signature = invalid_signature
                                consecutive_invalid_signature_count = 1
                            if (
                                consecutive_invalid_signature_count
                                >= max_consecutive_invalid_signatures
                            ):
                                _logger.warning(
                                    "OpenAICompatDriver: repeated invalid tool error_type=%s tool=%s hop=%d count=%d/%d",
                                    result.error_type,
                                    tc["name"],
                                    hop,
                                    consecutive_invalid_signature_count,
                                    max_consecutive_invalid_signatures,
                                )
                                abort_invalid_loop = True
                    if not saw_invalid_result:
                        last_invalid_signature = None
                        consecutive_invalid_signature_count = 0
                    if abort_invalid_loop:
                        if on_tool_abort is not None:
                            on_tool_abort("invalid_tool_loop")
                        return "Falha: loop de ferramenta inválida detectado."
                    messages = _prune_tool_loop_messages(
                        messages, self._loop_budget, token_counter=self._token_counter
                    )

                return None
            finally:
                # Reseta approve-all (não-permanente) ao fim do ciclo de tool hops.
                if tool_executor is not None:
                    tool_executor.reset_approval_cycle()
        finally:
            _logger.debug("OpenAICompatDriver: run finished model=%s", self.model)

    def close(self) -> None:
        """Fecha o transporte, quando a implementação possui cliente próprio."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        close = getattr(getattr(self, "_client", None), "close", None)
        if callable(close):
            close()

    def _is_invalid_tool_result(self, result: ToolResult) -> bool:
        """Indica se o resultado representa uso de ferramenta fora do contrato conhecido."""
        return (not result.ok) and result.error_type in {"policy", "validation"}

    def _chat(
        self,
        messages: list[dict],
        tools: list[dict],
        cancel_event=None,
        on_text_chunk=None,
    ) -> tuple[str, list[dict]]:
        """Executa um request ao backend respeitando limite e cancelamento."""
        if not _acquire_semaphore_cancelable(self._semaphore, cancel_event):
            return "", []
        try:
            if cancel_event is not None and cancel_event.is_set():
                return "", []
            return self._chat_streaming(
                messages,
                tools=tools,
                cancel_event=cancel_event,
                on_text_chunk=on_text_chunk,
            )
        finally:
            self._semaphore.release()

    def _execute_tool(
        self,
        tc: dict,
        tool_executor,
        agent_name: str | None = None,
        parent_agent: str | None = None,
        run_id: str | None = None,
        progress_callback=None,
        cancel_event=None,
    ) -> ToolResult:
        """Executa um tool call via ToolExecutor."""
        metadata: dict = {}
        if agent_name:
            metadata["calling_agent"] = agent_name
        trusted_context = TrustedToolExecutionContext(
            agent_name=agent_name,
            parent_agent=parent_agent,
            run_id=run_id,
            transport=self._transport_name,
            server_origin=self._server_origin,
        )
        metadata["trusted_context"] = trusted_context
        if cancel_event is not None:
            metadata["_mcp_cancel_event"] = cancel_event
        tool_call = ToolCall(
            name=tc["name"],
            arguments=tc["arguments"],
            call_id=tc["id"],
            metadata=metadata,
        )
        try:
            result = tool_executor.execute(
                tool_call,
                progress_callback=progress_callback,
            )
            if isinstance(result, ToolResult):
                result.data.setdefault("tool_call_id", tc["id"])
            return result
        except Exception as exc:
            _logger.error(
                "OpenAICompatDriver: tool execution failed for '%s': %s",
                tc["name"],
                exc,
            )
            return ToolResult(
                ok=False,
                tool_name=tc["name"],
                error=str(exc),
                data={"tool_call_id": tc["id"]},
            )


class OpenAICompatDriver(ToolCallingDriver):
    """Transporte OpenAI Chat Completions sobre o harness comum de tools."""

    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str = "ollama",
        timeout: Optional[float] = None,
        tool_use_reliability: str = "medium",
        extra_body: Optional[dict] = None,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        max_model_requests: int | None = None,
        loop_budget: ToolLoopBudget | None = None,
        context_window: int | None = None,
        context_reserve_tokens: int | None = None,
    ) -> None:
        super().__init__(
            model=model,
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            tool_use_reliability=tool_use_reliability,
            extra_body=extra_body,
            max_connections=max_connections,
            max_model_requests=max_model_requests,
            loop_budget=loop_budget,
            context_window=context_window,
            context_reserve_tokens=context_reserve_tokens,
        )
        if OpenAI is None:
            raise ImportError(
                "O pacote 'openai' é dependência obrigatória da instalação. "
                "Reinstale o projeto com: pip install -e ."
            )
        self._client = OpenAI(
            base_url=base_url,
            api_key=self._api_key.get_secret_value(),
            timeout=float(timeout) if timeout else 300.0,
        )

    def _chat_streaming(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        cancel_event=None,
        on_text_chunk=None,
    ) -> tuple[str, list[dict]]:
        return self._openai_chat_streaming(
            messages,
            tools=tools,
            cancel_event=cancel_event,
            on_text_chunk=on_text_chunk,
        )

    def _openai_chat_streaming(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        cancel_event=None,
        on_text_chunk=None,
    ) -> tuple[str, list[dict]]:
        """
        Executa chat completions em streaming, com ou sem ferramentas.

        Reasoning, texto e delta.tool_calls sao processados no mesmo fluxo.
        Tool calls podem chegar fragmentados em varios chunks; id, nome e
        argumentos sao acumulados por index e validados ao final do stream.
        """
        request_kwargs: dict = {
            "model": self.model,
            "messages": messages,
            "stream": True,
        }
        if tools:
            request_kwargs.update(
                {
                    "tools": tools,
                    "tool_choice": "auto",
                }
            )
        if self.extra_body:
            request_kwargs["extra_body"] = self.extra_body

        stream = self._client.chat.completions.create(**request_kwargs)
        text = ""
        reasoning_open = False
        tool_calls_acc: dict[int, dict[str, str]] = {}

        try:
            for chunk in stream:
                if cancel_event is not None and cancel_event.is_set():
                    break
                if not chunk.choices:
                    continue

                delta = chunk.choices[0].delta
                content = getattr(delta, "content", None)
                reasoning = getattr(delta, "reasoning", None) or getattr(
                    delta, "reasoning_content", None
                )
                diff = normalize_stream_diff(getattr(delta, "diff", None))
                tool_call_deltas = getattr(delta, "tool_calls", None) or []

                if reasoning:
                    if on_text_chunk is not None:
                        piece = (
                            f"<think>{reasoning}" if not reasoning_open else reasoning
                        )
                        on_text_chunk(piece)
                    reasoning_open = True

                if reasoning_open and (content or diff or tool_call_deltas):
                    reasoning_open = False
                    if on_text_chunk is not None:
                        on_text_chunk("</think>")

                if diff:
                    text = apply_stream_diff(text, diff)
                    if on_text_chunk is not None:
                        on_text_chunk({"text": content or "", "diff": diff})
                elif content:
                    text += content
                    if on_text_chunk is not None:
                        on_text_chunk(content)

                for tc_delta in tool_call_deltas:
                    index = getattr(tc_delta, "index", None)
                    if index is None:
                        index = 0
                    acc = tool_calls_acc.setdefault(
                        int(index),
                        {"id": "", "name": "", "arguments": ""},
                    )

                    tc_id = getattr(tc_delta, "id", None)
                    if tc_id:
                        acc["id"] = tc_id

                    function = getattr(tc_delta, "function", None)
                    if function is not None:
                        name = getattr(function, "name", None)
                        if name:
                            if not acc["name"]:
                                acc["name"] = name
                            elif name != acc["name"] and not acc["name"].endswith(name):
                                acc["name"] += name
                        arguments = getattr(function, "arguments", None)
                        if arguments:
                            acc["arguments"] += arguments
        finally:
            if reasoning_open and on_text_chunk is not None:
                on_text_chunk("</think>")
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    _logger.exception("OpenAICompatDriver: falha ao fechar stream")

        tool_calls: list[dict] = []
        for index in sorted(tool_calls_acc):
            raw = tool_calls_acc[index]
            raw_arguments = raw["arguments"]
            arguments, argument_error = _parse_tool_arguments(
                raw["name"],
                raw_arguments,
            )
            tool_calls.append(
                {
                    "id": raw["id"] or f"call_{index}",
                    "name": raw["name"],
                    "arguments": arguments,
                    "raw_arguments": raw_arguments,
                    "argument_error": argument_error,
                }
            )

        return text.strip(), tool_calls
