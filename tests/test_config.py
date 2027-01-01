"""Tests for quimera.config - simplified to avoid module isolation issues."""
import json

import pytest


class TestConfigManagerBasics:
    """Basic tests for ConfigManager."""

    def test_default_values(self):
        """Test default values are correctly defined."""
        from quimera.config import (
            DEFAULT_USER_NAME,
            DEFAULT_HISTORY_WINDOW,
            DEFAULT_AUTO_SUMMARIZE_THRESHOLD,
            DEFAULT_IDLE_TIMEOUT_SECONDS,
            DEFAULT_MAX_AGENT_EXECUTION_HOURS,
            DEFAULT_MAX_AGENT_EXECUTION_SECONDS,
        )

        assert DEFAULT_USER_NAME == ">>>"
        assert DEFAULT_HISTORY_WINDOW == 12
        assert DEFAULT_AUTO_SUMMARIZE_THRESHOLD == 30
        assert DEFAULT_IDLE_TIMEOUT_SECONDS == 360
        assert DEFAULT_MAX_AGENT_EXECUTION_HOURS == 1
        assert DEFAULT_MAX_AGENT_EXECUTION_SECONDS == 3600


class TestConfigManagerWithTempDir:
    """Test ConfigManager using temporary directory."""

    def test_load_empty_when_no_file(self, tmp_path):
        """Test _load returns empty dict when no file exists."""
        from quimera.config import ConfigManager

        cm = ConfigManager(tmp_path / "config.json")
        assert cm._load() == {}

    def test_load_reads_existing_file(self, tmp_path):
        """Test _load reads existing config file."""
        from quimera.config import ConfigManager

        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({"user_name": "Alice"}))

        cm = ConfigManager(config_file)
        assert cm._load()["user_name"] == "Alice"

    def test_load_handles_corrupted_json(self, tmp_path):
        """Test _load handles corrupted JSON gracefully."""
        from quimera.config import ConfigManager

        config_file = tmp_path / "config.json"
        config_file.write_text("{invalid json")

        cm = ConfigManager(config_file)
        assert cm._load() == {}

    def test_save_creates_directory_and_file(self, tmp_path):
        """Test _save creates directory and file."""
        from quimera.config import ConfigManager

        config_file = tmp_path / "config.json"
        cm = ConfigManager(config_file)
        cm._save({"test": "value"})
        assert config_file.exists()
        assert json.loads(config_file.read_text())["test"] == "value"


@pytest.mark.parametrize("prop,value,default", [
    ("user_name", "Bob", ">>>"),
    ("history_window", 20, 12),
    ("idle_timeout_seconds", 120, 360),
    ("max_agent_execution_seconds", 900, 3600),
    ("auto_summarize_threshold", 48, 24),  # default is history_window * 2 = 24
])
def test_property_reads_from_config(tmp_path, prop, value, default):
    """Test properties read from config and fall back to defaults."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({prop: value}))
    cm = ConfigManager(config_file)
    assert getattr(cm, prop) == value

    config_file.write_text(json.dumps({}))
    cm = ConfigManager(config_file)
    assert getattr(cm, prop) == default


@pytest.mark.parametrize("prop,invalid_value,expected", [
    ("history_window", "bad", 12),
    ("history_window", 0, 12),
    ("idle_timeout_seconds", "bad", 360),
    ("idle_timeout_seconds", 0, 360),
    ("max_agent_execution_seconds", "bad", 3600),
    ("max_agent_execution_seconds", 0, 3600),
    ("auto_summarize_threshold", "bad", 24),  # falls back to history_window * 2
    ("auto_summarize_threshold", 0, 24),      # falls back to history_window * 2
])
def test_property_invalid_type_falls_back(tmp_path, prop, invalid_value, expected):
    """Test properties fall back for invalid type or zero."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({prop: invalid_value}))
    cm = ConfigManager(config_file)
    assert getattr(cm, prop) == expected


@pytest.mark.parametrize("prop,setter,value,expected_key_present", [
    ("user_name", "set_user_name", "Charlie", True),
    ("user_name", "set_user_name", "", False),
    ("history_window", "set_history_window", 25, True),
    ("history_window", "set_history_window", None, False),
    ("idle_timeout_seconds", "set_idle_timeout_seconds", 90, True),
    ("idle_timeout_seconds", "set_idle_timeout_seconds", None, False),
    (
        "max_agent_execution_hours",
        "set_max_agent_execution_hours",
        0.5,
        True,
    ),
    (
        "max_agent_execution_hours",
        "set_max_agent_execution_hours",
        None,
        False,
    ),
    ("auto_summarize_threshold", "set_auto_summarize_threshold", 20, True),
    ("auto_summarize_threshold", "set_auto_summarize_threshold", None, False),
])
def test_setter_writes_config(tmp_path, prop, setter, value, expected_key_present):
    """Test setters write to config and handle removal."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({
        "user_name": "Old",
        "history_window": 10,
        "idle_timeout_seconds": 111,
        "max_agent_execution_hours": 2,
        "auto_summarize_threshold": 22,
    }))
    cm = ConfigManager(config_file)
    getattr(cm, setter)(value)
    data = json.loads(config_file.read_text())
    if expected_key_present:
        assert data[prop] == value
    else:
        assert prop not in data


def test_max_agent_execution_hours_property_and_legacy_migration(tmp_path):
    """Horas são persistidas; segundos legados continuam legíveis e migram."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"max_agent_execution_seconds": 5400}))
    cm = ConfigManager(config_file)
    assert cm.max_agent_execution_hours == 1.5
    assert cm.max_agent_execution_seconds == 5400

    cm.set_max_agent_execution_hours(2)
    data = json.loads(config_file.read_text())
    assert data == {"max_agent_execution_hours": 2}

    cm.set_max_agent_execution_seconds(7200)
    data = json.loads(config_file.read_text())
    assert data == {"max_agent_execution_hours": 2}
    assert ConfigManager(config_file).max_agent_execution_seconds == 7200


def test_max_agent_execution_hours_rejects_invalid_values(tmp_path):
    """Valores inválidos voltam ao default em horas e segundos."""
    from quimera.config import ConfigManager

    for invalid in (0, -1, "2", True, float("inf"), float("nan")):
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({"max_agent_execution_hours": invalid}))
        cm = ConfigManager(config_file)
        assert cm.max_agent_execution_hours == 1
        assert cm.max_agent_execution_seconds == 3600


def test_max_agent_execution_hours_accepts_decimals_ceiling_and_rejects_overflow(tmp_path):
    """Aceita decimais/vírgula via parser, respeita teto e não estoura para 1e305."""
    from quimera.config import (
        ConfigManager,
        MAX_AGENT_EXECUTION_HOURS,
        normalize_max_agent_execution_hours,
        parse_max_agent_execution_hours,
    )

    assert parse_max_agent_execution_hours("1,5") == 1.5
    assert parse_max_agent_execution_hours(" 2.0 ") == 2
    assert parse_max_agent_execution_hours(168) == 168
    assert parse_max_agent_execution_hours(MAX_AGENT_EXECUTION_HOURS) == MAX_AGENT_EXECUTION_HOURS
    # menor valor aceitável que gera >= 1s
    assert parse_max_agent_execution_hours(1 / 3600) == pytest.approx(1 / 3600)
    assert parse_max_agent_execution_hours("0.001") == 0.001

    for invalid in (0, -1, "0", "-0.5", "nan", "inf", "-inf", "1e305", 169, "168,1", True, None, "", 0.0001, "0.0001"):
        with pytest.raises((ValueError, TypeError)):
            parse_max_agent_execution_hours(invalid)
        assert normalize_max_agent_execution_hours(invalid) is None

    cm = ConfigManager(tmp_path / "config.json")
    cm.set_max_agent_execution_hours(1.5)
    assert cm.max_agent_execution_hours == 1.5
    assert cm.max_agent_execution_seconds == 5400

    # teto máximo aceito
    cm.set_max_agent_execution_hours(168)
    assert cm.max_agent_execution_hours == 168
    assert cm.max_agent_execution_seconds == 168 * 3600

    # acima do teto / overflow não persiste valor absurdo e não apaga o válido
    with pytest.raises(ValueError):
        cm.set_max_agent_execution_hours(1e305)
    assert cm.max_agent_execution_hours == 168
    assert cm.max_agent_execution_seconds == 168 * 3600
    data = json.loads((tmp_path / "config.json").read_text())
    assert data["max_agent_execution_hours"] == 168

    # legado gigante também não estoura
    (tmp_path / "legacy.json").write_text(json.dumps({"max_agent_execution_seconds": 10**30}))
    legacy = ConfigManager(tmp_path / "legacy.json")
    assert legacy.max_agent_execution_hours == 1
    assert legacy.max_agent_execution_seconds == 3600


def test_max_agent_execution_hours_rejects_giant_int_without_overflow(tmp_path):
    """Inteiro gigante (10**400) deve ser tratado como inválido, sem OverflowError."""
    from quimera.config import (
        ConfigManager,
        normalize_max_agent_execution_hours,
        parse_max_agent_execution_hours,
    )

    huge = 10**400
    with pytest.raises(ValueError):
        parse_max_agent_execution_hours(huge)
    assert normalize_max_agent_execution_hours(huge) is None

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"max_agent_execution_hours": 1}))
    cm = ConfigManager(config_file)
    # setter rejeita o valor sem estourar e preserva a config válida
    with pytest.raises(ValueError):
        cm.set_max_agent_execution_hours(huge)  # type: ignore[arg-type]
    assert cm.max_agent_execution_hours == 1
    assert cm.max_agent_execution_seconds == 3600


def test_set_max_agent_execution_seconds_rejects_invalid_without_clearing(tmp_path):
    """Setter em segundos segue a mesma regra estrita do setter em horas."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    cm = ConfigManager(config_file)
    cm.set_max_agent_execution_hours(2)

    for invalid in (0, -1, True, 7200.5, "7200", 169 * 3600, 10**400):
        with pytest.raises(ValueError):
            cm.set_max_agent_execution_seconds(invalid)  # type: ignore[arg-type]
        assert cm.max_agent_execution_hours == 2
        assert cm.max_agent_execution_seconds == 7200

    cm.set_max_agent_execution_seconds(3600)
    assert cm.max_agent_execution_hours == 1
    assert cm.max_agent_execution_seconds == 3600

    cm.set_max_agent_execution_seconds(None)
    assert cm.max_agent_execution_hours == 1
    assert "max_agent_execution_hours" not in json.loads(config_file.read_text())


def test_legacy_giant_hours_overflow_falls_back_to_default(tmp_path):
    """Legado em horas com inteiro gigante não deve causar OverflowError na divisão/cálculo."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"max_agent_execution_hours": 10**400}))
    cm = ConfigManager(config_file)
    assert cm.max_agent_execution_hours == 1
    assert cm.max_agent_execution_seconds == 3600

    # legado em segundos gigante também não deve estourar na divisão
    legacy_seconds = tmp_path / "legacy_seconds.json"
    legacy_seconds.write_text(json.dumps({"max_agent_execution_seconds": 10**400}))
    legacy = ConfigManager(legacy_seconds)
    assert legacy.max_agent_execution_hours == 1
    assert legacy.max_agent_execution_seconds == 3600


def test_workspace_policy_property_and_setter(tmp_path):
    """Test workspace_policy reads and persists valid presets."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    cm = ConfigManager(config_file)

    assert cm.workspace_policy == "strict"

    cm.set_workspace_policy("autonomous")
    assert ConfigManager(config_file).workspace_policy == "autonomous"

    cm.set_workspace_policy("invalid")
    assert ConfigManager(config_file).workspace_policy == "strict"


def test_sandbox_enabled_property_and_setter(tmp_path):
    """Sandbox é opt-in e o setter remove a chave ao desativar."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    cm = ConfigManager(config_file)

    assert cm.sandbox_enabled is False
    cm.set_sandbox_enabled(True)
    assert ConfigManager(config_file).sandbox_enabled is True
    cm.set_sandbox_enabled(False)
    assert ConfigManager(config_file).sandbox_enabled is False
    assert "sandbox_enabled" not in json.loads(config_file.read_text())


def test_preserves_existing_keys(tmp_path):
    """Test setting one value preserves others."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({
        "user_name": "Alice",
        "history_window": 5,
        "max_agent_execution_seconds": 2222,
    }))

    cm = ConfigManager(config_file)
    cm.set_idle_timeout_seconds(90)
    data = json.loads(config_file.read_text())
    assert data["user_name"] == "Alice"
    assert data["history_window"] == 5
    assert data["idle_timeout_seconds"] == 90
    assert data["max_agent_execution_seconds"] == 2222


def test_visibility_property_and_setter(tmp_path):
    """visibility persiste níveis válidos e cai no default para inválidos."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    cm = ConfigManager(config_file)

    assert cm.visibility == "summary"

    cm.set_visibility("full")
    assert ConfigManager(config_file).visibility == "full"

    cm.set_visibility("invalid")
    assert ConfigManager(config_file).visibility == "summary"
    assert "visibility" not in json.loads(config_file.read_text())


def test_threads_property_and_setter(tmp_path):
    """threads persiste inteiros positivos e ignora valores inválidos."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    cm = ConfigManager(config_file)

    assert cm.threads == 1

    cm.set_threads(4)
    assert ConfigManager(config_file).threads == 4

    cm.set_threads(0)
    assert ConfigManager(config_file).threads == 1
    assert "threads" not in json.loads(config_file.read_text())


def test_selected_agents_property_and_setter(tmp_path):
    """selected_agents persiste a seleção; lista vazia remove a chave."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    cm = ConfigManager(config_file)

    assert cm.selected_agents is None

    cm.set_selected_agents(["claude", "codex"])
    assert ConfigManager(config_file).selected_agents == ["claude", "codex"]

    cm.set_selected_agents([])
    assert ConfigManager(config_file).selected_agents is None
    assert "selected_agents" not in json.loads(config_file.read_text())


def test_agent_routing_property_and_setter(tmp_path):
    """frozen/orchestrator persistem juntos e limpam ao voltar para None."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    cm = ConfigManager(config_file)

    assert cm.frozen_agent is None
    assert cm.orchestrator_agent is None

    cm.set_agent_routing("claude", None)
    assert ConfigManager(config_file).frozen_agent == "claude"
    assert ConfigManager(config_file).orchestrator_agent is None

    cm.set_agent_routing("claude", "claude")
    assert ConfigManager(config_file).orchestrator_agent == "claude"

    cm.set_agent_routing(None, None)
    data = json.loads(config_file.read_text())
    assert "frozen_agent" not in data
    assert "orchestrator_agent" not in data


def test_resumer_agent_property_and_setter(tmp_path):
    """resumer_agent persiste o agente escolhido para /context resumer; None remove a chave."""
    from quimera.config import ConfigManager

    config_file = tmp_path / "config.json"
    cm = ConfigManager(config_file)

    assert cm.resumer_agent is None

    cm.set_resumer_agent("gemma4")
    assert ConfigManager(config_file).resumer_agent == "gemma4"

    cm.set_resumer_agent(None)
    assert ConfigManager(config_file).resumer_agent is None
    assert "resumer_agent" not in json.loads(config_file.read_text())
