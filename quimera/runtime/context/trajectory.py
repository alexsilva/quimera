"""Política de orçamento e compactação da trajetória."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

from .token_counter import DEFAULT_TOKEN_COUNTER, TokenCounter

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
