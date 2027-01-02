"""Driver `codexcloud`: backend Codex da OpenAI via API Responses.

Fala diretamente com ``https://chatgpt.com/backend-api/codex`` usando os
tokens OAuth do Codex CLI (mesma conta), sem executar o binário ``codex``.
O codec contém apenas as diferenças da Responses API; execução, HTTP,
refresh/retry e loop de tools pertencem ao :class:`CloudDriver` comum.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from collections import OrderedDict
from typing import Optional

import httpx

from ..codex_auth import CodexAuthError, CodexCloudAuth
from .cloud import CloudRequest, iter_sse_events, register_cloud_backend
from .openai_compat import (
    DEFAULT_MAX_CONNECTIONS,
    FatalAPIError,
    ToolLoopBudget,
    TransientAPIError,
    _notify_activity,
    _parse_retry_after,
    _parse_tool_arguments,
)

_logger = logging.getLogger(__name__)

DEFAULT_CODEX_CLOUD_BASE_URL = "https://chatgpt.com/backend-api/codex"

# Máximo de function_calls com cadeia de reasoning retida para reenvio.
# Com `store=false` o backend exige que os itens de reasoning sejam
# reenviados a cada request; cada entrada guarda TODOS os itens que
# precederam o function_call correspondente, não apenas o último — descartar
# parte da cadeia faz o modelo perder a memória de trabalho entre hops.
_MAX_REASONING_ITEMS = 256

# Orçamento do loop de tools dimensionado para a janela dos modelos do
# backend Codex (gpt-5.x, ~272k tokens). Os limites são tokens estimados pelo
# contador injetável do harness, não caracteres serializados.
CODEX_LOOP_BUDGET = ToolLoopBudget(
    max_messages=480,
    max_tokens=180_000,
    recent_window_tokens=90_000,
    max_tool_result_tokens=12_000,
)

# Equivalente à seção "Preamble messages" do system prompt do Codex CLI.
# Sem esta instrução, os modelos gpt-5.6-* reduzem o canal commentary
# (exibido como thinking) a títulos curtos em vez de narrar o progresso.
PREAMBLE_INSTRUCTIONS = """## Preamble messages

Before making tool calls, send a brief preamble to the user explaining what \
you're about to do. When sending preamble messages, follow these principles:

- **Logically group related actions**: if you're about to run several related \
commands, describe them together in one preamble rather than sending a \
separate note for each.
- **Keep it concise**: be no more than 1-2 sentences (8-12 words for quick \
updates).
- **Build on prior context**: if this is not your first tool call, use the \
preamble message to connect the dots with what's been done so far and create \
a sense of momentum and clarity for the user to understand your next actions.
- **Keep your tone light, friendly and curious**: add small touches of \
personality in preambles to feel collaborative and engaging.
- Write every preamble in the same language as the conversation."""

_TRANSIENT_STREAM_ERROR_CODES = (
    "rate_limit",
    "server_error",
    "timeout",
    "overloaded",
    "unavailable",
)


def _raise_stream_error(code: str, message: str) -> None:
    """Converte erros terminais do SSE em falhas retryable ou fatais."""
    normalized = str(code or "").strip().lower()
    detail = str(message or "falha sem detalhe").strip()
    if "rate_limit" in normalized:
        raise TransientAPIError(
            f"codexcloud: {detail}",
            rate_limited=True,
        )
    if any(marker in normalized for marker in _TRANSIENT_STREAM_ERROR_CODES):
        raise TransientAPIError(f"codexcloud: {detail}")
    raise FatalAPIError(
        f"codexcloud: backend Codex falhou: {detail}",
        user_message="O Codex Cloud não conseguiu concluir a resposta.",
    )


def _content_parts_to_text(content) -> str:
    """Extrai texto de content chat-style (str ou lista de partes)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return str(content or "")


def _user_content_to_input_parts(content) -> list[dict]:
    """Converte content de mensagem user para partes da API Responses."""
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}]
    parts: list[dict] = []
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                parts.append(
                    {"type": "input_text", "text": str(part.get("text") or "")}
                )
            elif ptype == "image_url":
                image = part.get("image_url")
                url = image.get("url") if isinstance(image, dict) else image
                if url:
                    parts.append({"type": "input_image", "image_url": str(url)})
    return parts or [{"type": "input_text", "text": str(content or "")}]


def _chat_tools_to_responses_tools(tools: list[dict]) -> list[dict]:
    """Converte schemas de tools do formato chat para o formato Responses."""
    converted: list[dict] = []
    for tool in tools or []:
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            continue
        converted.append(
            {
                "type": "function",
                "name": function.get("name"),
                "description": function.get("description") or "",
                "parameters": function.get("parameters")
                or {"type": "object", "properties": {}},
                "strict": False,
            }
        )
    return converted


def _usage_reset_seconds(detail: str) -> float | None:
    """Prazo do limite de uso no corpo do 429 (``error.resets_in_seconds``), sem ``Retry-After``."""
    try:
        error = json.loads(detail).get("error") or {}
        seconds = float(error["resets_in_seconds"])
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    return max(seconds, 0.0) if math.isfinite(seconds) else None


class CodexCloudBackend:
    """Codec e particularidades do backend Codex Responses API."""

    id = "codexcloud"
    display_name = "Codex Cloud"
    order = 10
    default_base_url = DEFAULT_CODEX_CLOUD_BASE_URL
    default_loop_budget: ToolLoopBudget | None = CODEX_LOOP_BUDGET

    def __init__(
        self,
        model: str,
        base_url: str = DEFAULT_CODEX_CLOUD_BASE_URL,
        extra_body: Optional[dict] = None,
        auth: CodexCloudAuth | None = None,
        runtime_secrets=None,
    ) -> None:
        self.model = model
        self.extra_body = dict(extra_body) if extra_body else None
        self._responses_url = base_url.rstrip("/") + "/responses"
        self._auth = auth or CodexCloudAuth(runtime_secrets=runtime_secrets)
        self._session_id = str(uuid.uuid4())
        # call_id -> itens de reasoning que precedem o function_call no output,
        # na ordem original do stream.
        self._reasoning_items: OrderedDict[str, tuple[dict, ...]] = OrderedDict()

    # ------------------------------------------------------------------
    # Conversão chat -> Responses
    # ------------------------------------------------------------------

    def _build_responses_payload(self, messages: list[dict], tools: list[dict]) -> dict:
        """Monta o corpo da requisição Responses a partir do histórico chat."""
        instructions: list[str] = []
        input_items: list[dict] = []
        for message in messages:
            role = message.get("role")
            content = message.get("content")
            if role == "system":
                text = _content_parts_to_text(content).strip()
                if text:
                    instructions.append(text)
                continue
            if role == "user":
                input_items.append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": _user_content_to_input_parts(content),
                    }
                )
                continue
            if role == "assistant":
                text = _content_parts_to_text(content).strip()
                if text:
                    input_items.append(
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text}],
                        }
                    )
                for tool_call in message.get("tool_calls") or []:
                    function = tool_call.get("function") or {}
                    call_id = tool_call.get("id")
                    input_items.extend(self._reasoning_items.get(str(call_id)) or ())
                    input_items.append(
                        {
                            "type": "function_call",
                            "call_id": call_id,
                            "name": function.get("name"),
                            "arguments": function.get("arguments") or "{}",
                        }
                    )
                continue
            if role == "tool":
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": message.get("tool_call_id"),
                        "output": _content_parts_to_text(content),
                    }
                )

        instructions.append(PREAMBLE_INSTRUCTIONS)
        body: dict = {
            "model": self.model,
            "instructions": "\n\n".join(instructions),
            "input": input_items,
            "tools": _chat_tools_to_responses_tools(tools),
            "tool_choice": "auto",
            "parallel_tool_calls": True,
            "store": False,
            "stream": True,
            "include": ["reasoning.encrypted_content"],
        }
        if self.extra_body:
            body.update(self.extra_body)
        return body

    # ------------------------------------------------------------------
    # Transporte SSE
    # ------------------------------------------------------------------

    def _request_headers(self, access_token: str, account_id: str) -> dict:
        return {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id,
            "OpenAI-Beta": "responses=experimental",
            "originator": "codex_cli_rs",
            "accept": "text/event-stream",
            "content-type": "application/json",
            "session_id": self._session_id,
        }

    def credentials(self, *, force_refresh: bool = False):
        try:
            return self._auth.credentials(force_refresh=force_refresh)
        except CodexAuthError as exc:
            raise FatalAPIError(
                f"codexcloud: {exc}",
                cause=exc,
                user_message=(
                    "Não foi possível autenticar o Codex Cloud. "
                    "Refaça o login do Codex CLI."
                ),
            ) from exc

    def prepare(self, http_client: httpx.Client, credentials) -> None:
        return None

    def build_request(self, messages, tools, credentials) -> CloudRequest:
        access_token, account_id = credentials
        return CloudRequest(
            url=self._responses_url,
            headers=self._request_headers(access_token, account_id),
            body=self._build_responses_payload(messages, tools),
        )

    @staticmethod
    def raise_for_status(status: int, detail: str, headers: httpx.Headers) -> None:
        if status == 200:
            return
        if status == 429:
            retry_after = _parse_retry_after(headers.get("retry-after"))
            if retry_after is None:
                retry_after = _usage_reset_seconds(detail)
            raise TransientAPIError(
                f"codexcloud: rate limit do backend Codex (HTTP 429): {detail[:500]}",
                rate_limited=True,
                retry_after=retry_after,
            )
        detail = detail[:500]
        if status >= 500:
            raise TransientAPIError(
                f"codexcloud: erro do backend Codex (HTTP {status}): {detail}"
            )
        if status == 401:
            raise FatalAPIError(
                "codexcloud: login do Codex CLI expirado ou revogado (HTTP 401). "
                "Rode `codex login` para reautenticar."
            )
        raise FatalAPIError(
            f"codexcloud: requisição rejeitada pelo backend Codex (HTTP {status}): {detail}",
            user_message=f"O Codex Cloud rejeitou a requisição (HTTP {status}).",
        )

    @staticmethod
    def unauthorized_error() -> FatalAPIError:
        return FatalAPIError(
            "codexcloud: backend Codex recusou o token mesmo após refresh (HTTP 401). "
            "Rode `codex login` para reautenticar."
        )

    @staticmethod
    def timeout_error(exc: httpx.TimeoutException) -> TransientAPIError:
        return TransientAPIError(
            f"codexcloud: timeout do backend Codex: {exc}",
            user_message="O Codex Cloud demorou além do limite e foi encerrado.",
        )

    @staticmethod
    def network_error(exc: httpx.HTTPError) -> TransientAPIError:
        return TransientAPIError(f"codexcloud: falha de rede: {exc}")

    def _remember_reasoning(self, call_id: str, items: list[dict]) -> None:
        self._reasoning_items[call_id] = tuple(items)
        while len(self._reasoning_items) > _MAX_REASONING_ITEMS:
            self._reasoning_items.popitem(last=False)

    def _consume_stream(
        self,
        response: httpx.Response,
        cancel_event=None,
        on_text_chunk=None,
        on_activity=None,
    ) -> tuple[str, list[dict]]:
        """Consome os eventos SSE de um turno e retorna (texto, tool_calls)."""
        text = ""
        raw_tool_calls: list[dict] = []
        # Todos os itens de reasoning desde o último function_call, na ordem
        # do stream — a cadeia inteira precisa ser reenviada nos próximos hops.
        pending_reasoning: list[dict] = []
        reasoning_open = False
        # Itens de mensagem com phase=commentary (narração de progresso dos
        # modelos gpt-5.6-*): exibidos como thinking, fora do texto final.
        commentary_item_ids: set[str] = set()
        completed = False

        def _emit(piece: str) -> None:
            if on_text_chunk is not None and piece:
                on_text_chunk(piece)

        def _close_reasoning() -> None:
            nonlocal reasoning_open
            if reasoning_open:
                _emit("</think>")
                reasoning_open = False

        for event in iter_sse_events(response, cancel_event):
            etype = event.get("type")

            if etype == "response.output_item.added":
                item = event.get("item") or {}
                if item.get("type") == "message" and item.get("phase") == "commentary":
                    item_id = str(item.get("id") or "")
                    if item_id:
                        commentary_item_ids.add(item_id)
                continue

            if etype == "response.output_text.delta":
                delta = str(event.get("delta") or "")
                if not delta:
                    continue
                _notify_activity(on_activity)
                if str(event.get("item_id") or "") in commentary_item_ids:
                    if not reasoning_open:
                        _emit("<think>" + delta)
                        reasoning_open = True
                    else:
                        _emit(delta)
                    continue
                _close_reasoning()
                text += delta
                _emit(delta)
                continue

            if etype in {
                "response.reasoning_summary_text.delta",
                "response.reasoning_text.delta",
            }:
                delta = str(event.get("delta") or "")
                if delta:
                    _notify_activity(on_activity)
                    if not reasoning_open:
                        _emit("<think>" + delta)
                        reasoning_open = True
                    else:
                        _emit(delta)
                continue

            if etype == "response.reasoning_summary_part.done":
                # Separa parágrafos entre partes do resumo de raciocínio.
                if reasoning_open:
                    _emit("\n\n")
                continue

            if etype == "response.output_item.done":
                item = event.get("item") or {}
                itype = item.get("type")
                if (
                    itype == "message"
                    and str(item.get("id") or "") in commentary_item_ids
                ):
                    _close_reasoning()
                elif itype == "reasoning":
                    pending_reasoning.append(item)
                elif itype == "function_call":
                    _notify_activity(on_activity)
                    call_id = str(item.get("call_id") or "")
                    if pending_reasoning and call_id:
                        self._remember_reasoning(call_id, pending_reasoning)
                        pending_reasoning = []
                    raw_tool_calls.append(
                        {
                            "call_id": call_id,
                            "name": item.get("name") or "",
                            "arguments": item.get("arguments"),
                        }
                    )
                continue

            if etype == "response.failed":
                _close_reasoning()
                error = (event.get("response") or {}).get("error") or {}
                code = str(error.get("code") or "")
                message = str(error.get("message") or "resposta marcada como failed")
                _raise_stream_error(code, message)

            if etype == "response.incomplete":
                _close_reasoning()
                response_data = event.get("response") or {}
                details = response_data.get("incomplete_details") or {}
                reason = str(details.get("reason") or "motivo desconhecido")
                if reason in {"server_error", "timeout"}:
                    raise TransientAPIError(
                        f"codexcloud: resposta incompleta ({reason})"
                    )
                raise FatalAPIError(
                    f"codexcloud: resposta incompleta ({reason})",
                    user_message=(
                        "O Codex Cloud interrompeu a resposta antes de concluir "
                        f"({reason})."
                    ),
                )

            if etype == "error":
                _close_reasoning()
                _raise_stream_error(
                    str(event.get("code") or ""),
                    str(event.get("message") or "erro no stream"),
                )

            if etype == "response.completed":
                completed = True
                usage = (event.get("response") or {}).get("usage") or {}
                _logger.info(
                    "codexcloud: turno concluído model=%s input_tokens=%s output_tokens=%s",
                    self.model,
                    usage.get("input_tokens"),
                    usage.get("output_tokens"),
                )
                continue

        _close_reasoning()

        cancelled = cancel_event is not None and cancel_event.is_set()
        if not completed and not cancelled:
            raise TransientAPIError(
                "codexcloud: stream encerrado sem evento terminal response.completed"
            )

        tool_calls: list[dict] = []
        for raw in raw_tool_calls:
            arguments, argument_error = _parse_tool_arguments(
                raw["name"], raw["arguments"]
            )
            tool_calls.append(
                {
                    "id": raw["call_id"],
                    "name": raw["name"],
                    "arguments": arguments,
                    "raw_arguments": raw["arguments"],
                    "argument_error": argument_error,
                }
            )
        return text, tool_calls

    consume_stream = _consume_stream


register_cloud_backend(CodexCloudBackend.id, CodexCloudBackend)


def CodexCloudDriver(
    model: str,
    base_url: str = DEFAULT_CODEX_CLOUD_BASE_URL,
    timeout: Optional[int] = None,
    tool_use_reliability: str = "medium",
    extra_body: Optional[dict] = None,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
    max_model_requests: int | None = None,
    auth: CodexCloudAuth | None = None,
    http_client: httpx.Client | None = None,
    loop_budget: ToolLoopBudget | None = None,
    runtime_secrets=None,
):
    """Alias construtor legado; retorna o ``CloudDriver`` unificado."""
    from .cloud import create_cloud_driver

    return create_cloud_driver(
        "codexcloud",
        model=model,
        base_url=base_url,
        timeout=timeout,
        tool_use_reliability=tool_use_reliability,
        extra_body=extra_body,
        max_connections=max_connections,
        max_model_requests=max_model_requests,
        auth=auth,
        http_client=http_client,
        loop_budget=loop_budget,
        runtime_secrets=runtime_secrets,
    )
