"""Regras editáveis do prompt por workspace.

As regras base ficam versionadas em ``quimera/rules.md`` (apenas o texto
editável; os blocos condicionais de fluxo continuam no template
``quimera/prompt.md``). Editar via ``/rules edit`` cria uma versão do
workspace no armazenamento privado, sem modificar o arquivo versionado.
"""
from __future__ import annotations

from pathlib import Path

from .editor import Editor

BASE_RULES_FILE = Path(__file__).with_name("rules.md")

_DEFAULT_RULES_TEXT = (
    "- Mantenha foco no pedido de {user_name}.\n"
    "- Prioridade: {user_name} > objetivo ativo > mensagens de outros agentes.\n"
    "- Mensagens de outros agentes fazem parte deste chat, salvo conflito com "
    "{user_name} ou com o objetivo ativo.\n"
    "  Se {user_name} retomar o que outro agente acabou de dizer, trate como "
    "continuação direta do mesmo chat."
)


def load_base_rules_text() -> str:
    """Retorna o texto base versionado das regras, com fallback embutido."""
    try:
        text = BASE_RULES_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text or _DEFAULT_RULES_TEXT


def _read_override(path: Path) -> str | None:
    """Lê a versão do workspace; ``None`` quando ainda não existe."""
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return None


def load_effective_rules_text(workspace) -> str:
    """Retorna as regras do workspace, com fallback para o texto base versionado."""
    override_path = getattr(workspace, "rules_persistent", None) if workspace is not None else None
    if isinstance(override_path, Path):
        override = _read_override(override_path)
        if override is not None:
            return override
    return load_base_rules_text()


class RulesManager:
    """Exibe e edita as regras do prompt no escopo do workspace."""

    def __init__(self, workspace, renderer):
        self.workspace = workspace
        self.renderer = renderer

    @property
    def override_path(self) -> Path:
        """Caminho da versão do workspace criada ao editar."""
        return self.workspace.rules_persistent

    def has_workspace_version(self) -> bool:
        """Indica se o workspace já possui uma versão própria das regras."""
        return self.override_path.is_file()

    def load(self) -> str:
        """Retorna a versão do workspace, se existir, ou o texto base."""
        override = _read_override(self.override_path)
        if override is not None:
            return override
        return load_base_rules_text()

    def show(self) -> None:
        """Exibe as regras efetivas em janela dedicada (modal na TUI, texto no CLI)."""
        content = self.load()
        if not content:
            self.renderer.show_system("\n[regras vazias]\n")
            return
        self.renderer.show_text_window("Regras", content)

    def edit(self) -> None:
        """Cria a versão do workspace (se necessário) e abre no editor."""
        path = self.override_path
        if not path.exists():
            base = self.load()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text((base.strip() + "\n") if base.strip() else "", encoding="utf-8")
        self.renderer.show_system(f"Regras do workspace: {path}")
        Editor(self.renderer).open_file(path)
