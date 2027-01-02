"""Helpers para comparar identificadores de agentes."""


def normalize_agent_name(name: object | None) -> str:
    """Normaliza um identificador para comparação."""
    return str(name if name is not None else "").strip().lower().lstrip("/")
