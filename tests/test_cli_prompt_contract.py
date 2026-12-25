"""Contrato do canal de system prompt no caminho CLI (Fase 2)."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from quimera.agents import AgentClient
from quimera.profiles.base import (
    CliPromptPlan,
    ExecutionProfile,
    ProfileRegistry,
    register_connection_profile,
)
from quimera.profiles.claude import ClaudeProfile
from quimera.prompt_kinds import PromptKind
from quimera.prompt_templates import PromptText


def _prompt() -> PromptText:
    return PromptText(
        '<header title="Cabecalho">SECRET_SYSTEM</header>'
        '<current_turn title="Pedido">SECRET_PROMPT</current_turn>',
        PromptKind.CHAT,
        strict=False,
    )


def _profile(**kwargs) -> ExecutionProfile:
    data = dict(name="base-test", prefix="/base-test", style=("white", "Base"))
    data.update(kwargs)
    return ExecutionProfile(**data)


def test_default_profile_plan_is_folded_and_preserves_legacy_format():
    profile = _profile(cmd=["legacy"])
    prompt = _prompt()

    plan = profile.prepare_cli_prompt(
        prompt, cmd=["legacy"], prompt_as_arg=False, extra_env={"K": "V"}
    )

    assert plan.channel == "folded"
    assert plan.disable_warm_pool is False
    assert plan.cleanup_paths == ()
    assert plan.stdin_text == profile.format_stdin_input(prompt)
    assert plan.prompt_arg == profile.format_stdin_input(prompt)
    assert plan.cmd == ["legacy"]
    assert plan.extra_env == {"K": "V"}
    assert profile.declared_system_prompt_channel() == "folded"
    assert profile.resolve_system_prompt_channel() == "folded"


def test_default_profile_plan_keeps_custom_format_stdin_input():
    class CustomProfile(ExecutionProfile):
        def format_stdin_input(self, prompt):
            return f"ENVELOPE:{prompt}"

    profile = CustomProfile(name="custom", prefix="/custom", style=("white", "C"))
    prompt = _prompt()

    plan = profile.prepare_cli_prompt(prompt, cmd=[], prompt_as_arg=True)

    assert plan.channel == "folded"
    assert plan.stdin_text == f"ENVELOPE:{prompt}"
    assert plan.prompt_arg == f"ENVELOPE:{prompt}"


@pytest.mark.parametrize("channel", ["folded", "flag", "config", "native_roles"])
def test_valid_system_prompt_channels_are_normalized(channel):
    profile = _profile(system_prompt_channel=f"  {channel.upper()}  ")
    assert profile.resolve_system_prompt_channel() == channel


@pytest.mark.parametrize("channel", ["banana", "suportado?"])
def test_invalid_system_prompt_channel_falls_back_to_folded_with_warning(caplog, channel):
    profile = _profile(system_prompt_channel=channel)
    with caplog.at_level(logging.WARNING, logger="quimera.profiles.base"):
        assert profile.resolve_system_prompt_channel() == "folded"
    assert "cli_prompt_channel" in caplog.text
    assert "folded" in caplog.text
    assert str(channel) in caplog.text


@pytest.mark.parametrize("channel", ["", None])
def test_missing_system_prompt_channel_defaults_to_folded_silently(caplog, channel):
    profile = _profile(system_prompt_channel=channel)
    with caplog.at_level(logging.WARNING, logger="quimera.profiles.base"):
        assert profile.resolve_system_prompt_channel() == "folded"
    assert caplog.text == ""


@pytest.mark.parametrize("channel", ["flag", "config", "native_roles"])
def test_env_rollback_flag_forces_folded(monkeypatch, channel):
    monkeypatch.setenv("QUIMERA_CLI_SYSTEM_CHANNEL", "off")
    profile = _profile(system_prompt_channel=channel)
    assert profile.resolve_system_prompt_channel() == "folded"
    plan = profile.prepare_cli_prompt("texto", cmd=[], prompt_as_arg=False)
    assert plan.channel == "folded"


def test_env_without_off_keeps_declared_channel(monkeypatch):
    monkeypatch.setenv("QUIMERA_CLI_SYSTEM_CHANNEL", "on")
    profile = _profile(system_prompt_channel="flag")
    assert profile.resolve_system_prompt_channel() == "flag"


def test_connection_metadata_explicit_channel_overrides_inherited_profile_default():
    registry = ProfileRegistry()
    base = ClaudeProfile(
        name="claude-base",
        prefix="/claude-base",
        style=("magenta", "Claude Base"),
        cmd=["claude"],
        system_prompt_channel="folded",
    )
    registry.register(base)

    profile = register_connection_profile(
        "minha-conexao",
        metadata={"profile": "claude-base", "system_prompt_channel": "flag"},
        registry=registry,
    )

    assert profile.system_prompt_channel == "flag"
    assert profile.resolve_system_prompt_channel() == "flag"


def test_connection_metadata_without_channel_inherits_profile_channel():
    registry = ProfileRegistry()
    base = ClaudeProfile(
        name="claude-base",
        prefix="/claude-base",
        style=("magenta", "Claude Base"),
        cmd=["claude"],
        system_prompt_channel="flag",
    )
    registry.register(base)

    profile = register_connection_profile(
        "minha-conexao", metadata={"profile": "claude-base"}, registry=registry
    )

    assert profile.system_prompt_channel == "flag"


def test_prepare_rejects_callables_fabricated_by_magicmock():
    profile = MagicMock()
    plan = AgentClient._prepare_cli_prompt_plan(
        profile, "texto livre", cmd=["x"], prompt_as_arg=False, extra_env={}
    )
    assert isinstance(plan, CliPromptPlan)
    assert plan.channel == "folded"
    assert plan.stdin_text == "texto livre"
    assert plan.prompt_arg == "texto livre"
    assert plan.disable_warm_pool is False


def test_prepare_accepts_simple_namespace_callable():
    profile = SimpleNamespace(
        prepare_cli_prompt=lambda prompt, **kwargs: CliPromptPlan(
            stdin_text="conversa",
            prompt_arg="conversa",
            cmd=[*kwargs["cmd"], "--x"],
            extra_env={"A": "B"},
            channel="config",
        )
    )
    plan = AgentClient._prepare_cli_prompt_plan(
        profile, "original", cmd=["cmd"], prompt_as_arg=False, extra_env={}
    )
    assert plan.channel == "config"
    assert plan.stdin_text == "conversa"
    assert plan.cmd == ["cmd", "--x"]
    assert plan.extra_env == {"A": "B"}
    assert plan.disable_warm_pool is True


def test_prepare_exception_falls_back_to_folded(caplog):
    class BrokenProfile(ExecutionProfile):
        def prepare_cli_prompt(self, prompt, *, cmd, prompt_as_arg, extra_env=None):
            raise RuntimeError("falha proposital")

    profile = BrokenProfile(name="broken", prefix="/broken", style=("white", "B"))
    with caplog.at_level(logging.ERROR, logger="quimera.agents.client"):
        plan = AgentClient._prepare_cli_prompt_plan(
            profile, "texto", cmd=["x"], prompt_as_arg=False, extra_env={"E": "1"}
        )

    assert plan.channel == "folded"
    assert plan.stdin_text == "texto"
    assert plan.cmd == ["x"]
    assert plan.extra_env == {"E": "1"}
    assert "prepare_cli_prompt falhou" in caplog.text


def test_prompt_as_arg_forces_folded_and_cleans_rejected_plan(tmp_path):
    created = tmp_path / "system.txt"
    created.write_text("system")

    class FlagPlanProfile(ExecutionProfile):
        def prepare_cli_prompt(self, prompt, *, cmd, prompt_as_arg, extra_env=None):
            return CliPromptPlan(
                stdin_text="conversa",
                prompt_arg="conversa",
                cmd=[*cmd, "--flag"],
                extra_env={"X": "1"},
                channel="flag",
                disable_warm_pool=True,
                cleanup_paths=(str(created),),
            )

    profile = FlagPlanProfile(
        name="flag-plan", prefix="/flag-plan", style=("white", "F")
    )
    prompt = _prompt()
    plan = AgentClient._prepare_cli_prompt_plan(
        profile, prompt, cmd=["agent"], prompt_as_arg=True, extra_env={"E": "1"}
    )

    assert plan.channel == "folded"
    assert plan.cmd == ["agent"]
    assert plan.extra_env == {"E": "1"}
    assert plan.prompt_arg == profile.format_stdin_input(prompt)
    assert plan.stdin_text == profile.format_stdin_input(prompt)
    assert plan.disable_warm_pool is False
    assert plan.cleanup_paths == ()
    assert not created.exists()


def test_unsupported_native_roles_plan_falls_back_to_folded(tmp_path):
    created = tmp_path / "system.txt"
    created.write_text("system")

    class NativePlanProfile(ExecutionProfile):
        def prepare_cli_prompt(self, prompt, *, cmd, prompt_as_arg, extra_env=None):
            return CliPromptPlan(
                stdin_text="conversa",
                prompt_arg="conversa",
                cmd=cmd,
                extra_env={},
                channel="native_roles",
                cleanup_paths=(str(created),),
            )

    profile = NativePlanProfile(name="native", prefix="/native", style=("white", "N"))
    plan = AgentClient._prepare_cli_prompt_plan(
        profile, "texto completo", cmd=["agent"], prompt_as_arg=False, extra_env={}
    )

    assert plan.channel == "folded"
    assert plan.stdin_text == "texto completo"
    assert not created.exists()


def test_client_calls_plan_once_logs_channel_and_cleans_temp_file(tmp_path, caplog):
    created = tmp_path / "system.txt"
    created.write_text("SECRET_SYSTEM")

    class PreparedProfile(ExecutionProfile):
        prepare_calls = 0

        def prepare_cli_prompt(self, prompt, *, cmd, prompt_as_arg, extra_env=None):
            type(self).prepare_calls += 1
            return CliPromptPlan(
                stdin_text="CONVERSATION_ONLY",
                prompt_arg="CONVERSATION_ONLY",
                cmd=[*cmd, "--flag"],
                extra_env={**(extra_env or {}), "FLAG_ENV": "1"},
                channel="flag",
                disable_warm_pool=True,
                cleanup_paths=(str(created),),
            )

    profile = PreparedProfile(
        name="prepared",
        prefix="/prepared",
        style=("white", "P"),
        cmd=["mock-agent"],
        supports_warm_pool=True,
    )
    client = AgentClient(MagicMock())
    prompt = _prompt()
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        seen["file_exists"] = created.exists()
        return "ok"

    with patch("quimera.profiles.get", return_value=profile), patch.object(
        client, "run", side_effect=fake_run
    ) as mock_run, patch.object(
        client, "_should_use_warm_pool"
    ) as should_warm, patch.object(
        client._warm_pool, "schedule_warm"
    ) as schedule_warm, caplog.at_level(
        logging.INFO, logger="quimera.agents.client"
    ):
        result = client.call("prepared", prompt)

    assert result == "ok"
    assert PreparedProfile.prepare_calls == 1
    mock_run.assert_called_once()
    assert seen["args"] == ["mock-agent", "--flag"]
    assert seen["kwargs"]["input_text"] == "CONVERSATION_ONLY"
    assert seen["kwargs"]["extra_env"]["FLAG_ENV"] == "1"
    assert seen["file_exists"] is True
    assert not created.exists()
    should_warm.assert_not_called()
    schedule_warm.assert_not_called()
    assert "cli_prompt_channel=flag" in caplog.text
    assert "SECRET_SYSTEM" not in caplog.text
    assert "SECRET_PROMPT" not in caplog.text


def test_config_channel_discards_warm_slot_instead_of_reusing_process():
    class ConfigPlanProfile(ExecutionProfile):
        def prepare_cli_prompt(self, prompt, *, cmd, prompt_as_arg, extra_env=None):
            return CliPromptPlan(
                stdin_text="CONVERSATION_ONLY",
                prompt_arg="CONVERSATION_ONLY",
                cmd=list(cmd),
                extra_env=dict(extra_env or {}),
                channel="config",
            )

    profile = ConfigPlanProfile(
        name="config-plan",
        prefix="/config-plan",
        style=("white", "C"),
        cmd=["mock-agent"],
        supports_warm_pool=True,
    )
    client = AgentClient(MagicMock())
    stale_slot = MagicMock()
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return "ok"

    with patch("quimera.profiles.get", return_value=profile), patch.object(
        client, "run", side_effect=fake_run
    ), patch.object(
        client._warm_pool, "take", return_value=stale_slot
    ) as mock_take, patch.object(
        client._warm_pool, "schedule_warm"
    ) as mock_schedule, patch.object(
        client, "_should_use_warm_pool"
    ) as should_warm:
        result = client.call("config-plan", _prompt())

    assert result == "ok"
    assert seen["kwargs"]["_primed_proc"] is None
    assert seen["kwargs"]["input_text"] == "CONVERSATION_ONLY"
    stale_slot.discard.assert_called_once()
    mock_take.assert_called_once()
    should_warm.assert_not_called()
    mock_schedule.assert_not_called()
