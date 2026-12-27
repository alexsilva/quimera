"""Abstração de contagem de tokens usada pelo harness.

O contrato não depende de um fornecedor: uma implementação alternativa pode
substituir ``TiktokenTokenCounter`` sem alterar os drivers ou a lógica de poda.
As contagens são estimativas da serialização local, não uma promessa de
equivalência com o tokenizer ou o template interno de qualquer servidor.
"""
from __future__ import annotations

import json
from typing import Protocol, Sequence


class TokenCounter(Protocol):
    """Contrato mínimo para estimar o custo de contexto de um request."""

    def count_text(self, text: str) -> int: ...

    def count_messages(self, messages: Sequence[dict]) -> int: ...

    def count_tools(self, tools: Sequence[dict]) -> int: ...


class TiktokenTokenCounter:
    """Contador padrão baseado na codificação estável ``o200k_base``.

    A codificação é deliberadamente fixa: o Quimera não escolhe tokenizers por
    nome de modelo ou provedor. Cada mensagem recebe uma margem estrutural
    simples para representar role/separadores; schemas de tools são contados
    pela sua serialização JSON compacta.
    """

    def __init__(self, encoding_name: str = "o200k_base") -> None:
        try:
            import tiktoken
        except ImportError as exc:  # pragma: no cover - instalação incompleta
            raise ImportError(
                "A dependência 'tiktoken' é necessária para estimar tokens. "
                "Reinstale o Quimera com: pip install -e ."
            ) from exc
        self._encoding = tiktoken.get_encoding(encoding_name)
        self.encoding_name = encoding_name

    def count_text(self, text: str) -> int:
        return len(self._encoding.encode(str(text), disallowed_special=()))

    def count_messages(self, messages: Sequence[dict]) -> int:
        total = 0
        for message in messages:
            serialized = json.dumps(
                message, ensure_ascii=False, default=str, separators=(",", ":")
            )
            # Overhead aproximado por mensagem (role e delimitadores do chat).
            total += self.count_text(serialized) + 4
        return total

    def count_tools(self, tools: Sequence[dict]) -> int:
        if not tools:
            return 0
        serialized = json.dumps(
            list(tools), ensure_ascii=False, default=str, separators=(",", ":")
        )
        # Margem para o envelope de tools/function calling.
        return self.count_text(serialized) + 8


DEFAULT_TOKEN_COUNTER: TokenCounter = TiktokenTokenCounter()
