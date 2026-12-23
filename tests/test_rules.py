from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from quimera.rules import (
    BASE_RULES_FILE,
    RulesManager,
    load_base_rules_text,
    load_effective_rules_text,
)


def test_base_rules_contains_only_editable_text_without_conditional_flows():
    text = load_base_rules_text()

    assert text.startswith("- Mantenha foco no pedido de {user_name}.")
    assert "<!--" not in text
    assert "is_reviewer" not in text
    assert "is_orchestrator" not in text


def test_effective_rules_prefers_workspace_version(tmp_path):
    override = tmp_path / "rules.md"
    workspace = SimpleNamespace(rules_persistent=override)

    assert load_effective_rules_text(workspace) == load_base_rules_text()

    override.write_text("- Regra da versão do workspace.\n", encoding="utf-8")

    assert load_effective_rules_text(workspace) == "- Regra da versão do workspace."


def test_rules_manager_show_uses_workspace_version_when_present(tmp_path):
    override = tmp_path / "rules.md"
    override.write_text("regra própria\n", encoding="utf-8")
    renderer = MagicMock()
    manager = RulesManager(SimpleNamespace(rules_persistent=override), renderer)

    manager.show()

    renderer.show_text_window.assert_called_once_with("Regras", "regra própria")


def test_rules_manager_show_falls_back_to_base_rules(tmp_path):
    renderer = MagicMock()
    override = tmp_path / "rules.md"
    manager = RulesManager(SimpleNamespace(rules_persistent=override), renderer)

    manager.show()

    renderer.show_text_window.assert_called_once_with("Regras", load_base_rules_text())


def test_rules_edit_creates_workspace_version_without_touching_base(tmp_path):
    override = tmp_path / "rules" / "_default" / "rules.md"
    base_before = BASE_RULES_FILE.read_text(encoding="utf-8")
    renderer = MagicMock()
    manager = RulesManager(SimpleNamespace(rules_persistent=override), renderer)

    with patch("quimera.rules.Editor") as editor_cls:
        manager.edit()

    assert override.exists()
    assert override.read_text(encoding="utf-8") == load_base_rules_text() + "\n"
    assert BASE_RULES_FILE.read_text(encoding="utf-8") == base_before
    assert str(override) in renderer.show_system.call_args.args[0]
    editor_cls.assert_called_once_with(renderer)
    editor_cls.return_value.open_file.assert_called_once_with(override)


def test_rules_edit_preserves_existing_workspace_version(tmp_path):
    override = tmp_path / "rules.md"
    override.write_text("minha versão\n", encoding="utf-8")
    manager = RulesManager(SimpleNamespace(rules_persistent=override), MagicMock())

    with patch("quimera.rules.Editor") as editor_cls:
        manager.edit()

    assert override.read_text(encoding="utf-8") == "minha versão\n"
    editor_cls.return_value.open_file.assert_called_once_with(override)
