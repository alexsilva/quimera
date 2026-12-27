"""Componentes leves e exports auxiliares do pacote quimera.app.

A aplicação principal deve ser importada explicitamente de quimera.app.core.
O pacote não importa o composition root aqui para evitar carregar a árvore de
dependências da UI/runtime durante imports de submódulos do pacote.
"""

from .config import logger
from .handlers import PromptAwareStderrHandler

__all__ = ["logger", "PromptAwareStderrHandler"]
