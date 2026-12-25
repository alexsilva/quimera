"""Adapters de canal de system prompt por perfil CLI (Fases 3/4)."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from quimera.profiles import get as get_profile
from quimera.profiles.base import CliConnection, ExecutionProfile
from quimera.prompt_kinds import PromptKind
from quimera.prompt_templates import PromptText
from quimera.runtime.drivers.prompt_adapter import (
    ROLES_BY_KIND,
    _build_openai_messages_from_prompt,
    render_cli_prompt,
)

_ALL_BLOCK_NAMES = (
    "header",
    "recent_conversation",
    "session_state",
    "current_turn",
    "debug_state",
    "delegation",
    "rules",
    "task_delegation",
    "execution_state",
    "task_review",
    "execution_mode",
    "task_review_rules",
    "bug_context",
    "shared_state",
    "completed_tasks",
    "persistent_context",
    "delegation_rules",
    "task_execution_rules",
    "agent_metrics",  # fora de ROLES_BY_KIND: nunca deve vazar
)


def _blocks_prompt(kind: PromptKind = PromptKind.CHAT) -> PromptText:
    return PromptText(
        "\n".join(
            f'<{name} title="TITULO[{name}]">\nCONTEUDO[{name}]\n</{name}>'
            for name in _ALL_BLOCK_NAMES
        ),
        kind,
    )


def _simple_prompt() -> PromptText:
    return PromptText(
        '<current_turn title="Pedido">apenas o turno atual</current_turn>',
        PromptKind.CHAT,
        strict=False,
    )


def _assert_partition(kind: PromptKind, system_text: str, conversation: str) -> None:
    roles = ROLES_BY_KIND[kind]
    for name in _ALL_BLOCK_NAMES:
        marker = f"CONTEUDO[{name}]"
        role = roles.get(name)
        if role == "system":
            assert system_text.count(marker) == 1, name
            assert marker not in conversation, name
        elif role == "user":
            assert conversation.count(marker) == 1, name
            assert marker not in system_text, name
        else:
            assert marker not in system_text, name
            assert marker not in conversation, name


def _claude(channel: str, cmd: list[str], prompt_as_arg: bool = False):
    profile = get_profile("claude")
    return replace(
        profile,
        name="claude-test",
        system_prompt_channel=channel,
        cmd=list(cmd),
        _connection_override=CliConnection(
            cmd=list(cmd),
            prompt_as_arg=prompt_as_arg,
            output_format=profile.output_format,
        ),
    )


def _opencode(channel: str, *, socket: str = "/tmp/quimera-test.sock"):
    profile = get_profile("opencode")
    cmd = ["opencode", "run", "--standalone"]
    return replace(
        profile,
        name="opencode-test",
        system_prompt_channel=channel,
        cmd=list(cmd),
        _mcp_socket_path=socket,
        _connection_override=CliConnection(
            cmd=list(cmd),
            prompt_as_arg=False,
            output_format=profile.output_format,
        ),
    )


def _codex(channel: str, cmd: list[str]):
    profile = get_profile("codex")
    return replace(
        profile,
        name="codex-test",
        system_prompt_channel=channel,
        cmd=list(cmd),
        _connection_override=CliConnection(
            cmd=list(cmd),
            prompt_as_arg=False,
            output_format=profile.output_format,
        ),
    )


@pytest.mark.parametrize("kind", list(PromptKind))
def test_api_and_cli_share_same_role_policy_and_content(kind):
    prompt = _blocks_prompt(kind)
    messages = _build_openai_messages_from_prompt(prompt, prompt_kind=kind)
    cli = render_cli_prompt(prompt, prompt_kind=kind)

    system_texts = [m["content"] for m in messages if m["role"] == "system"]
    user_texts = [m["content"] for m in messages if m["role"] == "user"]
    assert cli.system == "\n\n".join(system_texts)
    for name in _ALL_BLOCK_NAMES:
        role = ROLES_BY_KIND[kind].get(name)
        if role == "system":
            assert f"CONTEUDO[{name}]" in cli.system
            assert f"CONTEUDO[{name}]" not in cli.conversation
        elif role == "user":
            assert any(f"CONTEUDO[{name}]" in text for text in user_texts)
            assert f"CONTEUDO[{name}]" in cli.conversation
            assert f"CONTEUDO[{name}]" not in cli.system
        else:
            assert f"CONTEUDO[{name}]" not in cli.system
            assert f"CONTEUDO[{name}]" not in cli.conversation
    _assert_partition(kind, cli.system, cli.conversation)


def test_folded_keeps_all_blocks_in_single_channel():
    prompt = _blocks_prompt()
    profile = ExecutionProfile(name="folded", prefix="/folded", style=("white", "F"))

    plan = profile.prepare_cli_prompt(prompt, cmd=["agent"], prompt_as_arg=False)

    assert plan.channel == "folded"
    assert str(plan.stdin_text) == str(prompt)
    assert str(plan.prompt_arg) == str(prompt)
    for name in _ALL_BLOCK_NAMES:
        assert str(plan.stdin_text).count(f"CONTEUDO[{name}]") == 1


def test_claude_flag_channel_text_input_separates_system_to_file():
    prompt = _blocks_prompt()
    cmd = ["claude", "--print"]
    profile = _claude("flag", cmd)
    rendered = render_cli_prompt(prompt)

    plan = profile.prepare_cli_prompt(
        prompt, cmd=cmd, prompt_as_arg=False, extra_env={"KEEP": "1"}
    )

    assert plan.channel == "flag"
    assert plan.disable_warm_pool is True
    assert plan.extra_env == {"KEEP": "1"}
    assert plan.cleanup_paths
    assert "--append-system-prompt-file" in plan.cmd
    idx = plan.cmd.index("--append-system-prompt-file")
    system_file = plan.cmd[idx + 1]
    assert system_file == plan.cleanup_paths[0]
    path = Path(system_file)
    assert path.exists()
    assert path.read_text(encoding="utf-8") == rendered.system.strip()
    assert plan.stdin_text == rendered.conversation
    _assert_partition(
        PromptKind.CHAT, path.read_text(encoding="utf-8"), plan.stdin_text
    )


def test_claude_flag_channel_stream_json_wraps_only_conversation():
    prompt = _blocks_prompt()
    cmd = ["claude", "--print", "--input-format", "stream-json"]
    profile = _claude("flag", cmd)
    rendered = render_cli_prompt(prompt)

    plan = profile.prepare_cli_prompt(prompt, cmd=cmd, prompt_as_arg=False)

    assert plan.channel == "flag"
    lines = plan.stdin_text.strip().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["type"] == "user"
    content = event["message"]["content"]
    assert content == rendered.conversation
    assert "TITULO[header]" not in content
    assert "CONTEUDO[header]" not in content
    path = Path(plan.cleanup_paths[0])
    assert path.exists()
    _assert_partition(PromptKind.CHAT, path.read_text(encoding="utf-8"), content)


def test_claude_existing_system_flag_folds_without_duplication():
    prompt = _blocks_prompt()
    cmd = ["claude", "--append-system-prompt", "ja-existente"]
    profile = _claude("flag", cmd)

    plan = profile.prepare_cli_prompt(prompt, cmd=cmd, prompt_as_arg=False)

    assert plan.channel == "folded"
    assert plan.cmd == cmd
    assert plan.cleanup_paths == ()
    assert "CONTEUDO[header]" in plan.stdin_text
    assert "CONTEUDO[current_turn]" in plan.stdin_text


def test_claude_without_system_blocks_folds_as_conversation():
    prompt = _simple_prompt()
    cmd = ["claude", "--print"]
    profile = _claude("flag", cmd)
    rendered = render_cli_prompt(prompt)

    plan = profile.prepare_cli_prompt(prompt, cmd=cmd, prompt_as_arg=False)

    assert plan.channel == "folded"
    assert plan.stdin_text == rendered.conversation
    assert plan.cleanup_paths == ()


def test_claude_unsupported_channel_and_prompt_as_arg_fold():
    prompt = _blocks_prompt()
    cmd = ["claude", "--print"]
    config_profile = _claude("config", cmd)
    assert (
        config_profile.prepare_cli_prompt(
            prompt, cmd=cmd, prompt_as_arg=False
        ).channel
        == "folded"
    )
    arg_profile = _claude("flag", cmd, prompt_as_arg=True)
    arg_plan = arg_profile.prepare_cli_prompt(prompt, cmd=cmd, prompt_as_arg=True)
    assert arg_plan.channel == "folded"
    assert arg_plan.cleanup_paths == ()
    assert "CONTEUDO[header]" in str(arg_plan.prompt_arg)


def test_opencode_config_channel_preserves_permissions_mcp_and_moves_system():
    prompt = _blocks_prompt()
    profile = _opencode("config")
    rendered = render_cli_prompt(prompt)
    baseline = json.loads(profile.env_for_cli()["OPENCODE_CONFIG_CONTENT"])

    plan = profile.prepare_cli_prompt(
        prompt,
        cmd=list(profile.cmd),
        prompt_as_arg=False,
        extra_env={
            "OPENCODE_CONFIG_CONTENT": "estado-antigo",
            "QUIMERA_MCP_TOOL_DEFERRAL": "on",
            "OUTRA": "x",
        },
    )

    assert plan.channel == "config"
    assert plan.disable_warm_pool is True
    assert plan.cleanup_paths
    path = Path(plan.cleanup_paths[0])
    assert path.exists()
    system_text = path.read_text(encoding="utf-8")
    assert system_text == rendered.system.strip()
    config = json.loads(plan.extra_env["OPENCODE_CONFIG_CONTENT"])
    assert config["permissions"] == baseline["permissions"]
    assert config["mcp"] == baseline["mcp"]
    assert config["instructions"] == [str(path)]
    assert "instructions" not in baseline
    assert plan.extra_env["QUIMERA_MCP_TOOL_DEFERRAL"] == "on"
    assert plan.extra_env["OUTRA"] == "x"
    assert plan.stdin_text == rendered.conversation
    _assert_partition(PromptKind.CHAT, system_text, plan.stdin_text)


def test_opencode_config_channel_preserves_existing_config_and_appends_instructions():
    prompt = _blocks_prompt()
    profile = _opencode("config")
    rendered = render_cli_prompt(prompt)
    existing = {
        "instructions": ["/tmp/AGENTS.md"],
        "theme": "dark",
        "permissions": [{"action": "read", "resource": "*", "effect": "allow"}],
        "mcp": {
            "servers": {
                "custom": {"type": "remote", "url": "http://example.invalid"},
            }
        },
    }

    plan = profile.prepare_cli_prompt(
        prompt,
        cmd=list(profile.cmd),
        prompt_as_arg=False,
        extra_env={"OPENCODE_CONFIG_CONTENT": json.dumps(existing)},
    )

    assert plan.channel == "config"
    config = json.loads(plan.extra_env["OPENCODE_CONFIG_CONTENT"])
    assert config["theme"] == "dark"
    assert config["instructions"] == [
        "/tmp/AGENTS.md",
        plan.cleanup_paths[0],
    ]
    assert config["permissions"][0] == existing["permissions"][0]
    assert any(
        entry.get("action") == "external_directory"
        for entry in config["permissions"]
    )
    assert "custom" in config["mcp"]["servers"]
    assert "quimera" in config["mcp"]["servers"]
    path = Path(plan.cleanup_paths[0])
    assert path.read_text(encoding="utf-8") == rendered.system.strip()
    path.unlink()


def test_opencode_default_channel_is_config_and_folded_remains_opt_out():
    prompt = _blocks_prompt()
    default_profile = get_profile("opencode")
    assert default_profile is not None
    assert default_profile.declared_system_prompt_channel() == "config"
    plan = default_profile.prepare_cli_prompt(
        prompt,
        cmd=list(default_profile.effective_cmd()),
        prompt_as_arg=default_profile.effective_prompt_as_arg(),
        extra_env={},
    )
    assert plan.channel == "config"
    assert plan.cleanup_paths
    config = json.loads(plan.extra_env["OPENCODE_CONFIG_CONTENT"])
    assert config["instructions"] == [plan.cleanup_paths[0]]
    system_path = Path(plan.cleanup_paths[0])
    _assert_partition(
        PromptKind.CHAT, system_path.read_text(encoding="utf-8"), plan.stdin_text
    )
    system_path.unlink()

    folded_profile = _opencode("folded")
    folded_plan = folded_profile.prepare_cli_prompt(
        prompt,
        cmd=list(folded_profile.cmd),
        prompt_as_arg=False,
        extra_env={"OPENCODE_CONFIG_CONTENT": "antigo"},
    )
    assert folded_plan.channel == "folded"
    assert folded_plan.extra_env["OPENCODE_CONFIG_CONTENT"] == "antigo"
    assert folded_plan.cleanup_paths == ()
    assert "CONTEUDO[header]" in str(folded_plan.stdin_text)

    flag_profile = _opencode("flag")
    flag_plan = flag_profile.prepare_cli_prompt(
        prompt, cmd=list(flag_profile.cmd), prompt_as_arg=False
    )
    assert flag_plan.channel == "folded"
    assert flag_plan.cleanup_paths == ()


def test_opencode_without_system_blocks_folds_as_conversation():
    prompt = _simple_prompt()
    profile = _opencode("config")
    rendered = render_cli_prompt(prompt)

    plan = profile.prepare_cli_prompt(
        prompt, cmd=list(profile.cmd), prompt_as_arg=False
    )

    assert plan.channel == "folded"
    assert plan.stdin_text == rendered.conversation
    assert plan.cleanup_paths == ()


def test_codex_config_channel_preserves_mcp_args_and_trailing_stdin_dash():
    prompt = _blocks_prompt()
    cmd = ["codex", "exec", "-c", "mcp_servers.quimera.command=proxy", "-"]
    profile = _codex("config", cmd)
    rendered = render_cli_prompt(prompt)

    plan = profile.prepare_cli_prompt(prompt, cmd=list(cmd), prompt_as_arg=False)

    assert plan.channel == "config"
    assert plan.disable_warm_pool is True
    assert plan.cleanup_paths == ()
    assert plan.cmd[:4] == cmd[:4]
    assert plan.cmd[4] == "-c"
    assert plan.cmd[5].startswith("developer_instructions=")
    assert plan.cmd[6] == "-"
    assert len(plan.cmd) == 7
    toml_value = plan.cmd[5].split("=", 1)[1]
    assert json.loads(toml_value) == rendered.system.strip()
    assert plan.stdin_text == rendered.conversation
    _assert_partition(PromptKind.CHAT, rendered.system.strip(), plan.stdin_text)


def test_codex_existing_developer_instructions_folds_without_duplication():
    prompt = _blocks_prompt()
    cmd = ["codex", "exec", "-c", 'developer_instructions="ja"', "-"]
    profile = _codex("config", cmd)

    plan = profile.prepare_cli_prompt(prompt, cmd=list(cmd), prompt_as_arg=False)

    assert plan.channel == "folded"
    assert plan.cmd == cmd
    assert plan.cleanup_paths == ()
    assert " ".join(plan.cmd).count("developer_instructions=") == 1
    assert "CONTEUDO[header]" in str(plan.stdin_text)


def test_codex_unsupported_channel_and_without_system_fold():
    prompt = _blocks_prompt()
    cmd = ["codex", "exec", "-"]
    flag_profile = _codex("flag", cmd)
    assert flag_profile.prepare_cli_prompt(
        prompt, cmd=list(cmd), prompt_as_arg=False
    ).channel == "folded"

    config_profile = _codex("config", cmd)
    rendered = render_cli_prompt(_simple_prompt())
    plan = config_profile.prepare_cli_prompt(
        _simple_prompt(), cmd=list(cmd), prompt_as_arg=False
    )
    assert plan.channel == "folded"
    assert plan.stdin_text == rendered.conversation
    assert plan.cleanup_paths == ()


def test_claude_and_codex_default_profiles_remain_folded_until_explicit_opt_in():
    prompt = _blocks_prompt()
    for name in ("claude", "codex"):
        profile = get_profile(name)
        assert profile is not None
        assert profile.declared_system_prompt_channel() == "folded"
        plan = profile.prepare_cli_prompt(
            prompt,
            cmd=list(profile.effective_cmd()),
            prompt_as_arg=profile.effective_prompt_as_arg(),
            extra_env={},
        )
        assert plan.channel == "folded"
        for name_marker in _ALL_BLOCK_NAMES:
            assert str(plan.stdin_text).count(f"CONTEUDO[{name_marker}]") == 1


def test_feature_flag_off_forces_folded_in_cli_adapters(monkeypatch):
    monkeypatch.setenv("QUIMERA_CLI_SYSTEM_CHANNEL", "off")
    prompt = _blocks_prompt()

    claude = _claude("flag", ["claude", "--print"])
    claude_plan = claude.prepare_cli_prompt(
        prompt, cmd=["claude", "--print"], prompt_as_arg=False
    )
    assert claude_plan.channel == "folded"
    assert "--append-system-prompt-file" not in claude_plan.cmd
    assert "CONTEUDO[header]" in str(claude_plan.stdin_text)

    opencode = _opencode("config")
    opencode_plan = opencode.prepare_cli_prompt(
        prompt,
        cmd=list(opencode.cmd),
        prompt_as_arg=False,
        extra_env={"OPENCODE_CONFIG_CONTENT": "original"},
    )
    assert opencode_plan.channel == "folded"
    assert opencode_plan.extra_env["OPENCODE_CONFIG_CONTENT"] == "original"
    assert "CONTEUDO[header]" in str(opencode_plan.stdin_text)

    codex = _codex("config", ["codex", "exec", "-"])
    codex_plan = codex.prepare_cli_prompt(
        prompt, cmd=["codex", "exec", "-"], prompt_as_arg=False
    )
    assert codex_plan.channel == "folded"
    assert codex_plan.cmd == ["codex", "exec", "-"]
    assert "CONTEUDO[header]" in str(codex_plan.stdin_text)


def test_antigravity_prompt_as_arg_stays_explicitly_folded():
    profile = get_profile("antigravity")
    cmd = ["agy", "--dangerously-skip-permissions", "-p"]
    test_profile = replace(
        profile,
        name="antigravity-test",
        system_prompt_channel="flag",
        cmd=list(cmd),
        _connection_override=CliConnection(cmd=list(cmd), prompt_as_arg=True),
    )
    prompt = _blocks_prompt()

    plan = test_profile.prepare_cli_prompt(prompt, cmd=list(cmd), prompt_as_arg=True)

    assert plan.channel == "folded"
    assert plan.cmd == cmd
    assert plan.prompt_arg == test_profile.format_stdin_input(prompt)
    assert "CONTEUDO[header]" in str(plan.prompt_arg)
    assert plan.cleanup_paths == ()
