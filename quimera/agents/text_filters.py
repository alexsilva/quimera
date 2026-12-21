"""Filtros e detecções de texto para saída de agentes externos."""
import re
from functools import lru_cache

import quimera.profiles as profiles

_BRALLE_RANGE = re.compile(r'[\u2800-\u28FF]')
_ANSI_ESCAPE = re.compile(r'\x1B\[[0-?]*[ -/]*[@-~]')
_CONTROL_CHARS = re.compile(r'[\x00-\x02\x04-\x1F\x7F]')
_RATE_LIMIT_RE = re.compile(
    r"""
    \brate[\s-]?limit(?:ed|ing)?\b
    | \btoo\s+many\s+requests\b
    | \bthrottl(?:e|ed|ing)?\b
    | \bexhausted\s+your\s+capacity\b
    | \bquota\s+will\s+reset\b
    | \busage\s+limit\s+reached\b
    | \bout\s+of\s+usage\s+credits\b
    | \b(?:http|status|status code|code)\b[^\n]{0,20}\b429\b
    | \b429\b[^\n]{0,20}\btoo\s+many\s+requests\b
    """,
    re.IGNORECASE | re.VERBOSE,
)
_RATE_LIMIT_YIELD_SECONDS = 5  # grace period after rate limit detection before yielding to other agents


def _strip_spinner(text: str) -> str:
    """Remove caracteres Braille de spinner do texto."""
    return _BRALLE_RANGE.sub('', text)


def _is_interrupt_echo(text: str) -> bool:
    """Detecta eco cru de Ctrl+C emitido por alguns CLIs no stderr/stdout."""
    cleaned = _ANSI_ESCAPE.sub("", _strip_spinner(text)).replace("\r", "").strip()
    if not cleaned:
        return False

    # Alguns terminais/CLIs ecoam ETX bruto (\x03) em vez de "^C".
    normalized = _CONTROL_CHARS.sub("", cleaned).replace("\x03", "^C")
    normalized = "".join(normalized.split())
    if not normalized:
        return False
    return bool(re.fullmatch(r"(?:\^C)+", normalized))


@lru_cache(maxsize=32)
def _compile_noise_patterns(patterns: tuple) -> tuple:
    """Compila e armazena em cache os padrões regex de ruído de stderr."""
    return tuple(re.compile(p) for p in patterns)


def _should_ignore_stderr_line(agent: str | None, line: str) -> bool:
    """Filtra ruído conhecido de stderr que não representa erro real."""
    if _is_interrupt_echo(line):
        return True
    if not agent:
        return False
    profile = profiles.get(agent)
    if not profile:
        return False
    cleaned = _ANSI_ESCAPE.sub("", _strip_spinner(line)).replace("\r", "").strip()
    if profile.stderr_noise and cleaned in profile.stderr_noise:
        return True
    if profile.stderr_noise_patterns:
        compiled = _compile_noise_patterns(tuple(profile.stderr_noise_patterns))
        return any(p.search(cleaned) for p in compiled)
    return False


def _filter_stderr_lines(agent: str | None, lines: list[str]) -> list[str]:
    """Remove linhas de stderr conhecidas como ruído para o agente."""
    return [line for line in lines if not _should_ignore_stderr_line(agent, line)]


def _is_rate_limit_signal(text: str | None) -> bool:
    """Detecta sinais explícitos de rate limit sem tratar qualquer `429` isolado como limite."""
    if not text:
        return False
    return bool(_RATE_LIMIT_RE.search(text))


# Formatos em que o CLI relata a recusa do provedor no stream de eventos
# (``parsers.stream_rate_limit``) e refaz sozinho os 429 transitórios.
_STREAM_RATE_LIMIT_FORMATS = frozenset({"stream-json", "codex-json", "opencode-json"})


def _reports_rate_limit_in_stream(agent: str | None) -> bool:
    """CLI que relata rate limit e cota no stream de eventos, não no stderr.

    Só nesses formatos uma linha JSON de topo é evento do CLI: o texto do
    modelo vem aninhado nos eventos. Em texto puro, a resposta que cita um
    evento (um fixture de teste, por exemplo) não pode virar cota esgotada.
    """
    profile = profiles.get(agent) if agent else None
    return getattr(profile, "output_format", None) in _STREAM_RATE_LIMIT_FORMATS
