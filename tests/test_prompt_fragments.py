from unittest.mock import MagicMock

import pytest

from quimera.context import ContextManager
from quimera.prompt import PromptBuilder
from quimera.prompt_templates import PromptTemplate


def _context_manager():
    manager = MagicMock(spec=ContextManager)
    manager.load.return_value = "contexto"
    return manager


def test_prompt_template_expands_conditional_markdown_fragments(tmp_path):
    """Fragmentos são expandidos somente quando a condição que os contém é verdadeira."""
    (tmp_path / "main.md").write_text(
        '<rules title="Regras">\n'
        '<!-- IF:enabled -->\n'
        '<!-- INCLUDE:orchestrator.md -->\n'
        '<!-- ENDIF:enabled -->\n'
        '</rules>\n',
        encoding="utf-8",
    )
    (tmp_path / "orchestrator.md").write_text(
        "- Coordenador: {agent}; equipe: {agents}.\n",
        encoding="utf-8",
    )
    template = PromptTemplate(tmp_path / "main.md")

    enabled = template.render(enabled=True, agent="codex", agents="claude, gemini")
    disabled = template.render(enabled=False, agent="codex", agents="claude, gemini")

    assert "Coordenador: codex; equipe: claude, gemini." in enabled
    assert "INCLUDE:" not in enabled
    assert "Coordenador:" not in disabled
    assert "INCLUDE:" not in disabled


def test_prompt_template_rejects_recursive_fragment_includes(tmp_path):
    """Inclusões cíclicas falham explicitamente em vez de recursar indefinidamente."""
    (tmp_path / "main.md").write_text("<!-- INCLUDE:fragment.md -->", encoding="utf-8")
    (tmp_path / "fragment.md").write_text("<!-- INCLUDE:main.md -->", encoding="utf-8")

    with pytest.raises(ValueError, match="Ciclo de inclusão"):
        PromptTemplate(tmp_path / "main.md").render()


def test_orchestrator_prompt_is_separated_from_regular_chat():
    """O contrato especializado só aparece no chat do agente configurado como orquestrador."""
    builder = PromptBuilder(
        context_manager=_context_manager(),
        user_name="ALEX",
        active_agents=["codex", "claude"],
        orchestrator_provider=lambda: "codex",
    )
    history = [{"role": "human", "content": "pedido de teste"}]

    orchestrator_prompt = builder.build(agent="codex", history=history)
    regular_prompt = builder.build(agent="claude", history=history, primary=False)

    assert "Você é o ORQUESTRADOR desta sessão" in orchestrator_prompt
    assert "list_agents" in orchestrator_prompt
    assert "Agentes sob sua coordenação:" not in orchestrator_prompt
    assert "claude" not in orchestrator_prompt
    assert "Você é o ORQUESTRADOR desta sessão" not in regular_prompt
    assert "INCLUDE:orchestrator_prompt.md" not in orchestrator_prompt
    assert "INCLUDE:orchestrator_prompt.md" not in regular_prompt
