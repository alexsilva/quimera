"""Testes puros do adapter de prompt para payload OpenAI-compatible."""
from __future__ import annotations

import base64
from unittest.mock import MagicMock

import pytest

from quimera.context import ContextManager
from quimera.prompt import PromptBuilder
from quimera.prompt_kinds import PromptKind
from quimera.prompt_templates import PromptText
from quimera.runtime.drivers.prompt_adapter import (
    ROLES_BY_KIND,
    _build_openai_messages_from_prompt,
    _build_tool_system_prompt,
    render_cli_prompt,
    split_prompt_blocks,
)


def _rendered(text="", kind=PromptKind.CHAT):
    return PromptText(text, kind)


def test_build_openai_messages_from_prompt_uses_current_turn_as_active_user_message():
    """current_turn vira a última mensagem user ativa."""
    prompt = (
        '<rules title="Suas regras">contexto</rules>\n'
        '<recent_conversation title="Conversa recente">\n'
        'USER: Leia o README\nASSISTANT: já li\n'
        '</recent_conversation>\n'
        '<current_turn title="Pedido atual de >>>">\n'
        'Execute pwd via shell usando MCP\n'
        '</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt))

    assert messages[-1] == {"role": "user", "content": "Execute pwd via shell usando MCP"}
    # recent_conversation é injetada como "user" para compatibilidade com modelos como Qwen
    assert messages[-2]["role"] == "user"
    assert "Leia o README" in messages[-2]["content"]
    assert all(message["role"] == "system" for message in messages[:-2])
    assert "Execute pwd" not in messages[0]["content"]


def test_build_openai_messages_can_restore_recent_conversation_roles_for_codexcloud():
    prompt = (
        '<header title="Identificação">\n'
        'Você é codexcloud-gpt-5-6.\nUsuário humano: ALEX\n'
        '</header>\n'
        '<recent_conversation title="Conversa recente">\n'
        '[ALEX]: investigue o erro\n'
        '[CODEXCLOUD-GPT-5-6]: vou verificar\nlinha complementar\n'
        '[ALEX]: prossiga\n'
        '</recent_conversation>\n'
        '<current_turn title="Pedido atual de ALEX">\n'
        'corrija agora\n'
        '</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(
        _rendered(prompt),
        split_recent_conversation=True,
    )

    assert [message["role"] for message in messages] == [
        "system", "user", "assistant", "user", "user",
    ]
    assert messages[1]["content"] == "investigue o erro"
    assert messages[2]["content"] == "vou verificar\nlinha complementar"
    assert messages[-1]["content"] == "corrija agora"


def test_split_recent_conversation_parses_compact_header_format():
    """Header atual (sem lista de agentes) preserva papéis de humano e do eu."""
    prompt = (
        '<header title="Identificação">\n'
        'Você é CODEX-GPT-5-6, em uma conversa com o usuário humano ALEX '
        'e outros agentes de IA.\n'
        '</header>\n'
        '<recent_conversation title="Conversa recente">\n'
        '[ALEX]: analisa isso\n'
        '[CLAUDE-FABLE]: já olhei o arquivo\n'
        '[CODEX-GPT-5-6]: vou revisar\n'
        '</recent_conversation>\n'
        '<current_turn title="Pedido atual de ALEX">segue</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(
        _rendered(prompt),
        split_recent_conversation=True,
    )

    assert [message["role"] for message in messages] == [
        "system", "user", "user", "assistant", "user",
    ]
    assert messages[1]["content"] == "analisa isso"
    assert messages[2]["content"] == "[CLAUDE-FABLE]: já olhei o arquivo"
    assert messages[3]["content"] == "vou revisar"


def test_split_recent_conversation_parses_compact_header_single_agent():
    """Header compacto sem outros agentes mantém a mesma reconstrução de papéis."""
    prompt = (
        '<header title="Identificação">\n'
        'Você é CODEX, em uma conversa com o usuário humano ALEX.\n'
        '</header>\n'
        '<recent_conversation title="Conversa recente">\n'
        '[ALEX]: pedido\n'
        '[CODEX]: resposta\n'
        '</recent_conversation>\n'
        '<current_turn title="Pedido atual de ALEX">continua</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(
        _rendered(prompt),
        split_recent_conversation=True,
    )

    assert [message["role"] for message in messages] == [
        "system", "user", "assistant", "user",
    ]
    assert messages[1]["content"] == "pedido"
    assert messages[2]["content"] == "resposta"


def test_split_recent_conversation_roundtrips_real_prompt_builder_header():
    """Header real do PromptBuilder continua reconstruindo papéis no adapter."""
    context_manager = MagicMock(spec=ContextManager)
    context_manager.load.return_value = ""
    builder = PromptBuilder(
        context_manager=context_manager,
        user_name="ALEX",
        active_agents=["codex", "claude"],
    )
    prompt = builder.build(
        agent="codex",
        history=[
            {"role": "human", "content": "pedido anterior"},
            {"role": "codex", "content": "resposta do próprio agente"},
            {"role": "claude", "content": "fala de outro agente"},
            {"role": "human", "content": "pedido atual"},
        ],
    )

    messages = _build_openai_messages_from_prompt(
        prompt,
        split_recent_conversation=True,
    )

    assert (
        "Você é codex, em uma conversa com o usuário humano ALEX "
        "e outros agentes de IA."
    ) in messages[0]["content"]
    assert [message["role"] for message in messages[2:]] == [
        "user", "assistant", "user", "user",
    ]
    assert messages[2]["content"] == "pedido anterior"
    assert messages[3]["content"] == "resposta do próprio agente"
    assert messages[4]["content"] == "[CLAUDE]: fala de outro agente"
    assert messages[5]["content"] == "pedido atual"


def test_split_recent_conversation_keeps_other_agents_as_labeled_user():
    """Falas de outros agentes não podem chegar como assistant sem rótulo.

    O papel assistant significa "eu disse isso"; mensagens alheias nesse papel
    fazem o modelo confundir identidade em salas multiagente. Elas viram user
    com o rótulo [NOME]: preservado para manter a atribuição.
    """
    prompt = (
        '<header title="Identificação">\n'
        'Você é claude-fable.\nUsuário humano: ALEX\n'
        'Agentes de IA nesta conversa: claude-sonnet, codex-gpt-5-6\n'
        '</header>\n'
        '<recent_conversation title="Conversa recente">\n'
        '[ALEX]: analisa isso\n'
        '[CODEX-GPT-5-6]: já olhei o arquivo\n'
        '[CLAUDE-FABLE]: vou revisar\n'
        '</recent_conversation>\n'
        '<current_turn title="Pedido atual de ALEX">segue</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(
        _rendered(prompt),
        split_recent_conversation=True,
    )

    assert [message["role"] for message in messages] == [
        "system", "user", "user", "assistant", "user",
    ]
    assert messages[1]["content"] == "analisa isso"
    assert messages[2]["content"] == "[CODEX-GPT-5-6]: já olhei o arquivo"
    assert messages[3]["content"] == "vou revisar"


def test_split_recent_conversation_does_not_treat_bracketed_content_as_speaker():
    """Rótulos técnicos desconhecidos no corpo permanecem na fala original."""
    prompt = (
        '<header title="Identificação">\n'
        'Você é claude-fable.\nUsuário humano: ALEX\n'
        'Agentes de IA nesta conversa: claude-fable, codex-gpt-5-6\n'
        '</header>\n'
        '<recent_conversation title="Conversa recente">\n'
        '[ALEX]: revise o log\n'
        '[CLAUDE-FABLE]: encontrei isto\n'
        '[INFO]: conexão reiniciada\n'
        '[ALEX]: continue\n'
        '</recent_conversation>'
    )

    messages = _build_openai_messages_from_prompt(
        _rendered(prompt),
        split_recent_conversation=True,
    )

    assert [message["role"] for message in messages] == [
        "system", "user", "assistant", "user",
    ]
    assert messages[2]["content"] == (
        "encontrei isto\n[INFO]: conexão reiniciada"
    )


def test_split_recent_conversation_preserves_leading_disconnected_agent():
    """Fala antiga não some só porque o agente não está mais ativo no header."""
    prompt = (
        '<header title="Identificação">\n'
        'Você é claude-fable.\nUsuário humano: ALEX\n'
        'Agentes de IA nesta conversa: claude-fable\n'
        '</header>\n'
        '<recent_conversation title="Conversa recente">\n'
        '[AGENTE-DESCONECTADO]: achei a causa\n'
        '[ALEX]: confirme\n'
        '[CLAUDE-FABLE]: confirmado\n'
        '</recent_conversation>'
    )

    messages = _build_openai_messages_from_prompt(
        _rendered(prompt),
        split_recent_conversation=True,
    )

    assert [message["role"] for message in messages] == [
        "system", "user", "user", "assistant",
    ]
    assert messages[1]["content"] == (
        "[AGENTE-DESCONECTADO]: achei a causa"
    )


def test_split_recent_conversation_without_self_name_keeps_legacy_assistant():
    """Sem "Você é <nome>" no header, todo não-humano segue como assistant."""
    prompt = (
        '<header title="Identificação">\nUsuário humano: ALEX\n</header>\n'
        '<recent_conversation title="Conversa recente">\n'
        '[ALEX]: pedido\n[AGENTE-X]: resposta\n'
        '</recent_conversation>\n'
        '<current_turn title="Pedido atual de ALEX">segue</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(
        _rendered(prompt),
        split_recent_conversation=True,
    )

    assert [message["role"] for message in messages] == [
        "system", "user", "assistant", "user",
    ]
    assert messages[2]["content"] == "resposta"


def test_split_recent_conversation_omits_empty_history_sentinel():
    prompt = (
        '<recent_conversation title="Conversa recente">\n'
        '[sem itens residuais na conversa recente]\n'
        '</recent_conversation>\n'
        '<current_turn title="Pedido atual">ação</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(
        _rendered(prompt),
        split_recent_conversation=True,
    )

    assert messages == [{"role": "user", "content": "ação"}]


def test_build_openai_messages_returns_empty_for_blank_prompt():
    """Prompt vazio não gera mensagem user vazia."""
    assert _build_openai_messages_from_prompt(_rendered("")) == []
    assert _build_openai_messages_from_prompt(_rendered("  \n\t  ")) == []


def test_build_openai_messages_keeps_current_turn_last_with_embedded_xml():
    """XML/HTML dentro de current_turn não é interpretado como bloco do template."""
    prompt = (
        '<recent_conversation title="Conversa recente">\n'
        'Histórico anterior\n'
        '</recent_conversation>\n'
        '<current_turn title="Pedido atual">\n'
        'Analise este HTML/XML:\n'
        '```html\n'
        '<section>\n'
        '<recent_conversation>não é histórico</recent_conversation>\n'
        '</section>\n'
        '```\n'
        '</current_turn>\n'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt))

    assert messages[-1]["role"] == "user"
    assert "Analise este HTML/XML" in messages[-1]["content"]
    assert "<recent_conversation>não é histórico</recent_conversation>" in messages[-1]["content"]
    assert messages[-1]["content"].count("não é histórico") == 1


def test_build_openai_messages_upgrades_current_turn_image_marker_for_openai(tmp_path):
    image_path = tmp_path / "clipboard.png"
    raw = b"\x89PNG\r\n\x1a\nfake"
    image_path.write_bytes(raw)
    expected = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    prompt = (
        '<rules title="Suas regras">contexto</rules>\n'
        '<current_turn title="Pedido atual">\n'
        f'Analise isto <attached_image path="{image_path}" mime="image/png" /> agora\n'
        '</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt))

    assert messages[-1]["role"] == "user"
    assert isinstance(messages[-1]["content"], list)
    assert messages[-1]["content"][0] == {"type": "text", "text": "Analise isto"}
    assert messages[-1]["content"][1] == {"type": "image_url", "image_url": {"url": expected}}
    assert messages[-1]["content"][2] == {"type": "text", "text": "agora"}


def test_build_openai_messages_upgrades_task_delegation_image_for_openai(tmp_path):
    """Imagem também chega multimodal no modo task (não só no chat)."""
    image_path = tmp_path / "clipboard.png"
    raw = b"\x89PNG\r\n\x1a\nfake"
    image_path.write_bytes(raw)
    expected = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    prompt = (
        '<task_execution_rules title="Protocolo">\n- Leia o alvo.\n</task_execution_rules>\n'
        '<task_delegation title="Task atribuída">\n'
        f'Corrija o layout <attached_image path="{image_path}" mime="image/png" />\n'
        '</task_delegation>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt, PromptKind.TASK_EXECUTOR))

    assert messages[-1]["role"] == "user"
    assert isinstance(messages[-1]["content"], list)
    assert messages[-1]["content"][0] == {"type": "text", "text": "Corrija o layout"}
    assert messages[-1]["content"][1] == {"type": "image_url", "image_url": {"url": expected}}


def test_build_openai_messages_keeps_current_turn_last_and_omits_metrics():
    """current_turn continua último, mas agent_metrics não entra no payload OpenAI."""
    prompt = (
        '<header title="Identificação">contexto</header>\n'
        '<current_turn title="Pedido atual">pedido atual</current_turn>\n'
        '<agent_metrics title="Métricas">métricas</agent_metrics>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt))

    assert messages[-1] == {"role": "user", "content": "pedido atual"}
    assert all(message["role"] == "system" for message in messages[:-1])
    assert all("métricas" not in message["content"] for message in messages)


def test_build_openai_messages_preserves_template_order_and_omits_metrics():
    """Adapter preserva ordem do template; agent_metrics é omitido."""
    prompt = (
        '<header title="Identificação">\nHEADER\n</header>\n'
        '<delegation title="Mensagem direta do outro agente">\nDELEGATION\n</delegation>\n'
        '<debug_state title="Debug de render ativo">\nDEBUG\n</debug_state>\n'
        '<agent_metrics title="Métricas">\nMETRICS\n</agent_metrics>\n'
        '<recent_conversation title="Conversa recente">\nHISTORY\n</recent_conversation>\n'
        '<current_turn title="Pedido atual">\nCURRENT\n</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt, PromptKind.CHAT))

    assert [message["content"] for message in messages] == [
        "Identificação\n\nHEADER",
        "DELEGATION",
        "Debug de render ativo\n\nDEBUG",
        "HISTORY",  # recent_conversation é "user": sem prefixo de título
        "CURRENT",
    ]


def test_build_openai_messages_rejects_free_text_outside_blocks():
    """Texto fora de blocos é bug de template, não contexto operacional implícito."""
    with pytest.raises(ValueError, match="Texto fora de blocos"):
        _build_openai_messages_from_prompt(
            _rendered('texto solto\n<header title="H">\nctx\n</header>')
        )


def test_build_openai_messages_uses_plain_titles_without_instructional_text():
    """Títulos vêm do atributo title, sem texto instrucional extra."""
    prompt = (
        '<header title="Identificação">\nVocê é OPENAI.\n</header>\n'
        '<recent_conversation title="Conversa recente">\nUSER: ação antiga\n</recent_conversation>\n'
        '<current_turn title="Pedido atual de >>>">\nAção atual\n</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt, PromptKind.CHAT))

    assert messages[0]["content"] == "Identificação\n\nVocê é OPENAI."
    assert messages[1]["content"] == "USER: ação antiga"
    assert "Não trate este bloco" not in messages[0]["content"]
    assert "Use para evitar duplicação" not in messages[1]["content"]


def test_build_openai_messages_uses_title_attribute_instead_of_raw_tag():
    """Blocos system usam title=... como título, não a tag renderizada inteira."""
    prompt = '<rules title="Suas regras">\n- Faça o certo.\n</rules>'

    messages = _build_openai_messages_from_prompt(_rendered(prompt, PromptKind.CHAT))

    assert messages == [{"role": "system", "content": "Suas regras\n\n- Faça o certo."}]
    assert "<rules" not in messages[0]["content"]


def test_build_openai_messages_keeps_debug_state_when_rendered_for_chat():
    """debug_state chega ao OpenAI quando o prompt renderizado o contém."""
    prompt = (
        '<debug_state title="Debug de render ativo">\n'
        '- Eventos estruturados: /tmp/render.jsonl\n'
        '</debug_state>\n'
        '<current_turn title="Pedido atual">\nInvestigue o bug visual.\n</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt, PromptKind.CHAT))

    assert messages[0] == {
        "role": "system",
        "content": "Debug de render ativo\n\n- Eventos estruturados: /tmp/render.jsonl",
    }
    assert messages[-1] == {"role": "user", "content": "Investigue o bug visual."}


def test_build_openai_messages_uses_prompt_kind_policy_for_task_executor():
    """Política task_executor preserva debug/rules da task e omite blocos de chat."""
    prompt = (
        '<debug_state title="Debug de render ativo">\nDEBUG\n</debug_state>\n'
        '<rules title="Suas regras">\nRegra de chat que não deve entrar.\n</rules>\n'
        '<task_execution_rules title="Protocolo operacional">\n- Leia o alvo.\n</task_execution_rules>\n'
        '<task_delegation title="Task atribuída">\nTASK:\nEditar.\n</task_delegation>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt, PromptKind.TASK_EXECUTOR))

    contents = [message["content"] for message in messages]
    assert "Debug de render ativo\n\nDEBUG" in contents
    assert "Protocolo operacional\n\n- Leia o alvo." in contents
    assert messages[-1] == {"role": "user", "content": "TASK:\nEditar."}
    assert all("Regra de chat" not in content for content in contents)


def test_build_openai_messages_uses_prompt_kind_policy_for_task_reviewer():
    """Política task_reviewer preserva debug/rules de review e material de validação."""
    prompt = (
        '<debug_state title="Debug de render ativo">\nDEBUG\n</debug_state>\n'
        '<task_review_rules title="Critério de review">\n- Responda ACEITE ou RETENTATIVA.\n</task_review_rules>\n'
        '<task_review title="Material para validação">\nTASK:\nValidar.\n</task_review>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt, PromptKind.TASK_REVIEWER))

    contents = [message["content"] for message in messages]
    assert "Debug de render ativo\n\nDEBUG" in contents
    assert "Critério de review\n\n- Responda ACEITE ou RETENTATIVA." in contents
    assert messages[-1] == {"role": "user", "content": "TASK:\nValidar."}


def test_build_openai_messages_maps_task_reviewer_rules_to_system_and_material_to_user():
    """Task reviewer mapeia regras para system e material para user."""
    prompt = (
        '<header title="Task Reviewer">\nVocê é OPENAI.\n</header>\n'
        '<task_review_rules title="Critério de review">\n'
        '- Responda com ACEITE ou RETENTATIVA.\n'
        '</task_review_rules>\n'
        '<task_review title="Material para validação">\n'
        'TASK:\nValidar execução\n'
        '</task_review>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt, PromptKind.TASK_REVIEWER))

    assert messages[-1] == {"role": "user", "content": "TASK:\nValidar execução"}
    assert all(message["role"] == "system" for message in messages[:-1])
    assert "Critério de review" in messages[1]["content"]
    assert "ACEITE ou RETENTATIVA" in messages[1]["content"]


def test_build_tool_system_prompt_includes_workspace_hint():
    """Prompt de ferramentas permanece curto e sem lista explícita de ferramentas."""
    prompt = _build_tool_system_prompt(["read_file", "apply_patch"], "/tmp/workspace")

    assert "Use as ferramentas disponíveis" in prompt
    assert "não repita o mesmo payload inválido" in prompt
    assert "read_file, apply_patch" not in prompt
    assert "Workspace raiz: /tmp/workspace." not in prompt


def test_build_tool_system_prompt_avoids_unavailable_tool_guidance():
    """Prompt curto não injeta orientação específica de tools individuais."""
    prompt = _build_tool_system_prompt(["read_file"], "/tmp/workspace")

    assert "ferramentas disponíveis" in prompt
    assert "read_file usa 'path', não 'file_path'" not in prompt
    assert "run_shell" not in prompt
    assert "exec_command" not in prompt
    assert "começar exatamente com '*** Begin Patch'" not in prompt


def test_build_tool_system_prompt_prefers_delegate_for_delegation():
    """Prompt curto não duplica instruções específicas de delegate."""
    prompt = _build_tool_system_prompt(["read_file", "delegate_task"], "/tmp/workspace")

    assert "ferramentas disponíveis" in prompt
    assert "Para delegação entre agentes, use a tool `delegate`" not in prompt
    assert "use `fallback_agents` para failover sequencial" not in prompt
    assert "e `delegations` para múltiplos passos no mesmo envio" not in prompt
    assert "Se precisar delegar e `delegate` não estiver disponível" not in prompt


def test_build_tool_system_prompt_reports_limitation_without_delegate():
    """Prompt curto não injeta limitação específica quando delegate não está disponível."""
    prompt = _build_tool_system_prompt(["read_file"], "/tmp/workspace")

    assert "ferramentas disponíveis" in prompt
    assert "Se precisar delegar e `delegate` não estiver disponível" not in prompt


def test_build_tool_system_prompt_includes_shell_policy_rules():
    """Prompt curto não duplica política detalhada de shell no system prompt."""
    prompt = _build_tool_system_prompt(
        ["run_shell", "exec_command"],
        "/tmp/workspace",
        shell_allowlist=["ls", "cat", "pytest"],
    )

    assert "ferramentas disponíveis" in prompt
    assert "sem operadores de encadeamento" not in prompt
    assert "comandos permitidos" not in prompt


# ---------------------------------------------------------------------------
# Invariante de contrato: todo PromptKind deve terminar com role "user"
#
# Por que esse teste existe?
#
# `_build_openai_messages_from_prompt` converte blocos de template em
# mensagens da API OpenAI-compatible.  A API exige que a última mensagem
# seja sempre do role "user" — caso contrário o modelo recebe o turno errado
# e pode se recusar a responder ou produzir saída incoerente.
#
# O contrato é declarado em ROLES_BY_KIND: cada PromptKind mapeia nomes de
# blocos a roles.  A última entrada (em ordem de inserção do dict) define o
# bloco que fecha o prompt — e deve obrigatoriamente ter role "user".
#
# Motivação do teste:
#   Se alguém adicionar um novo PromptKind sem garantir que o último bloco
#   seja "user", ou reordenar as entradas de um kind existente de forma que
#   um bloco "system" fique por último, o erro nunca aparecerá em runtime
#   (não há exceção) — o modelo simplesmente recebe o turno errado.
#   Esse teste captura o bug no CI antes de chegar à produção.
#
# Dois níveis de verificação:
#   1. Estrutural  — lê ROLES_BY_KIND diretamente; detecta o problema sem
#                    montar nenhum prompt (mais rápido, mensagem de erro clara).
#   2. Integração  — constrói um prompt completo com todos os blocos de cada
#                    kind e verifica que a mensagem final gerada tem role "user".
#                    Garante que a lógica de filtragem de blocos em
#                    `_build_openai_messages_from_prompt` não quebra o contrato.
# ---------------------------------------------------------------------------

def test_roles_by_kind_always_ends_with_user_block():
    """Invariante estrutural: o último bloco de cada PromptKind deve ter role 'user'.

    Detecta imediatamente se alguém adicionar um novo PromptKind sem terminar
    com um bloco 'user', ou reordenar entradas existentes de forma errada.
    """
    for kind, roles in ROLES_BY_KIND.items():
        last_block_name, last_role = list(roles.items())[-1]
        assert last_role == "user", (
            f"PromptKind.{kind.name}: o último bloco mapeado é '{last_block_name}' "
            f"com role '{last_role}', mas deve ser 'user'. "
            f"A API OpenAI-compatible exige que a última mensagem seja do role 'user'."
        )


def test_build_openai_messages_ends_with_user_for_every_prompt_kind():
    """Integração: mensagens geradas terminam com role 'user' para todo PromptKind.

    Para cada PromptKind, monta um prompt com todos os blocos definidos em
    ROLES_BY_KIND (na ordem do mapa) e verifica que `messages[-1]["role"]`
    é "user".  Cobre cenários onde a lógica de filtragem de blocos pudesse
    consumir o último bloco 'user' ou alterá-lo silenciosamente.
    """
    for kind, roles in ROLES_BY_KIND.items():
        blocks_xml = "\n".join(
            f'<{name} title="{name.upper()}">\nconteúdo de {name}\n</{name}>'
            for name in roles
        )
        prompt = _rendered(blocks_xml, kind)
        messages = _build_openai_messages_from_prompt(prompt)

        assert messages, f"PromptKind.{kind.name}: nenhuma mensagem gerada"
        assert messages[-1]["role"] == "user", (
            f"PromptKind.{kind.name}: última mensagem tem role '{messages[-1]['role']}', "
            f"esperado 'user'. Verifique a ordem e os roles em ROLES_BY_KIND[PromptKind.{kind.name}]."
        )


def test_build_openai_messages_maps_delegation_kind_blocks():
    """Delegação agente→agente: identificação/protocolo viram system; payload e instrução viram user."""
    prompt = (
        '<header title="Delegação entre agentes">\nVocê é codex.\nAgente solicitante: claude\n</header>\n'
        '<session_state title="Estado da sessão">\n- SESSÃO ATUAL: s1\n</session_state>\n'
        '<delegation_rules title="Protocolo de delegação">\n- Inicie com [ACK:<DELEGATION_ID>].\n</delegation_rules>\n'
        '<execution_mode title="Modo de execução ativo">\nsomente leitura\n</execution_mode>\n'
        '<delegation title="Pedido do agente solicitante">\nREQUEST:\nRevise o parser\n</delegation>\n'
        '<current_turn title="Instrução detalhada do agente solicitante">\nCompare com o contrato.\n</current_turn>'
    )

    messages = _build_openai_messages_from_prompt(_rendered(prompt, PromptKind.DELEGATION))

    assert [m["role"] for m in messages] == ["system", "system", "system", "system", "user", "user"]
    assert messages[0]["content"].startswith("Delegação entre agentes")
    assert "[ACK:<DELEGATION_ID>]" in messages[2]["content"]
    assert messages[-2]["content"] == "REQUEST:\nRevise o parser"
    assert messages[-1]["content"] == "Compare com o contrato."


def test_every_block_rendered_by_templates_has_role_mapping():
    """Contrato: todo bloco que o modo folded renderiza tem papel definido."""
    import re

    from quimera.prompt_templates import get_prompt_template

    for kind in PromptKind:
        template = get_prompt_template(kind)
        raw = template._load()
        condition_keys = set(
            re.findall(
                r"<!--\s*(?:NOT_)?IF:([A-Za-z_][A-Za-z0-9_]*)\s*-->",
                raw,
            )
        )
        rendered = template.render_prompt(
            kind, **{key: "sim" for key in condition_keys}
        )
        rendered_names = {block.name for block in rendered.blocks}
        assert rendered_names
        missing = rendered_names - set(ROLES_BY_KIND[kind])
        assert not missing, (
            f"PromptKind.{kind.name}: blocos renderizados no folded sem papel em "
            f"ROLES_BY_KIND: {sorted(missing)}"
        )


# ---------------------------------------------------------------------------
# Política de papéis compartilhada (API × CLI)
# ---------------------------------------------------------------------------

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


def _all_blocks_prompt(kind: PromptKind = PromptKind.CHAT) -> PromptText:
    """Prompt com todos os blocos conhecidos, intercalando system/user/omitidos."""
    return PromptText(
        "\n".join(
            f'<{name} title="TITULO[{name}]">\nCONTEUDO[{name}]\n</{name}>'
            for name in _ALL_BLOCK_NAMES
        ),
        kind,
    )


def _expected_names(kind: PromptKind, role: str) -> list[str]:
    roles = ROLES_BY_KIND[kind]
    return [name for name in _ALL_BLOCK_NAMES if roles.get(name) == role]


@pytest.mark.parametrize("kind", list(PromptKind))
def test_split_prompt_blocks_partitions_every_kind_without_leaks(kind):
    """Cada PromptKind recebe exatamente os blocos system e user do mapa."""
    prompt = _all_blocks_prompt(kind)
    expected_system = _expected_names(kind, "system")
    expected_conversation = _expected_names(kind, "user")
    omitted = set(_ALL_BLOCK_NAMES) - set(expected_system) - set(expected_conversation)

    split = split_prompt_blocks(prompt)

    assert isinstance(split, tuple)
    assert [block.name for block in split.system] == expected_system
    assert [block.name for block in split.conversation] == expected_conversation
    assert [block.title for block in split.system] == [f"TITULO[{n}]" for n in expected_system]
    assert [block.title for block in split.conversation] == [
        f"TITULO[{n}]" for n in expected_conversation
    ]
    assert not {block.name for block in split.system} & {
        block.name for block in split.conversation
    }
    leaked = {
        block.name
        for block in (*split.system, *split.conversation)
        if block.name in omitted
    }
    assert leaked == set()


@pytest.mark.parametrize("kind", list(PromptKind))
def test_split_prompt_blocks_honors_explicit_prompt_kind(kind):
    """prompt_kind explícito overrideia prompt.kind sem alterar a política."""
    prompt = _all_blocks_prompt(PromptKind.CHAT)

    split = split_prompt_blocks(prompt, prompt_kind=kind)

    assert [block.name for block in split.system] == _expected_names(kind, "system")
    assert [block.name for block in split.conversation] == _expected_names(kind, "user")


@pytest.mark.parametrize("kind", list(PromptKind))
def test_render_cli_prompt_preserves_system_titles_and_conversation_tags(kind):
    """CLI separa canais: system com título+conteúdo, conversa com tags e ordem."""
    prompt = _all_blocks_prompt(kind)
    expected_system = _expected_names(kind, "system")
    expected_conversation = _expected_names(kind, "user")
    omitted = set(_ALL_BLOCK_NAMES) - set(expected_system) - set(expected_conversation)

    cli = render_cli_prompt(prompt, prompt_kind=kind)

    system_positions = [
        cli.system.index(f"TITULO[{name}]\n\nCONTEUDO[{name}]")
        for name in expected_system
    ]
    assert system_positions == sorted(system_positions)
    conversation_positions = [
        cli.conversation.index(f'<{name} title="TITULO[{name}]">')
        for name in expected_conversation
    ]
    assert conversation_positions == sorted(conversation_positions)
    for name in expected_conversation:
        assert f"CONTEUDO[{name}]" in cli.conversation
    forbidden = set(expected_conversation) | omitted
    assert all(f"CONTEUDO[{name}]" not in cli.system for name in forbidden)
    assert all(f"TITULO[{name}]" not in cli.system for name in forbidden)
    assert all(f"CONTEUDO[{name}]" not in cli.conversation for name in expected_system)
    assert all(f"TITULO[{name}]" not in cli.conversation for name in set(expected_system) | omitted)


@pytest.mark.parametrize("kind", list(PromptKind))
def test_cli_and_openai_share_the_same_role_policy(kind):
    """A política de ROLES_BY_KIND produz o mesmo particionamento em API e CLI."""
    prompt = _all_blocks_prompt(kind)
    expected_system = _expected_names(kind, "system")
    expected_conversation = _expected_names(kind, "user")

    messages = _build_openai_messages_from_prompt(prompt, prompt_kind=kind)
    cli = render_cli_prompt(prompt, prompt_kind=kind)

    assert [m["content"] for m in messages if m["role"] == "system"] == [
        f"TITULO[{name}]\n\nCONTEUDO[{name}]" for name in expected_system
    ]
    assert [m["content"] for m in messages if m["role"] == "user"] == [
        f"CONTEUDO[{name}]" for name in expected_conversation
    ]
    assert cli.system == "\n\n".join(
        f"TITULO[{name}]\n\nCONTEUDO[{name}]" for name in expected_system
    )


@pytest.mark.parametrize("kind", list(PromptKind))
def test_split_and_render_fallback_for_plain_str(kind):
    """str simples é classificada integralmente como conversa."""
    split = split_prompt_blocks("texto livre sem blocos", prompt_kind=kind)
    cli = render_cli_prompt("texto livre sem blocos", prompt_kind=kind)

    assert split.system == ()
    assert len(split.conversation) == 1
    assert split.conversation[0].content == "texto livre sem blocos"
    assert cli.system == ""
    assert cli.conversation == "texto livre sem blocos"


@pytest.mark.parametrize("kind", list(PromptKind))
def test_split_and_render_fallback_for_prompt_text_without_blocks(kind):
    """PromptText sem blocos é classificada integralmente como conversa."""
    prompt = PromptText("texto sem blocos estruturados", kind, strict=False)
    assert prompt.blocks == ()

    split = split_prompt_blocks(prompt)
    cli = render_cli_prompt(prompt)

    assert split.system == ()
    assert len(split.conversation) == 1
    assert split.conversation[0].content == "texto sem blocos estruturados"
    assert cli.system == ""
    assert cli.conversation == "texto sem blocos estruturados"


def test_split_and_render_blank_prompt_are_empty():
    assert split_prompt_blocks("   \n\t ") == ((), ())
    assert render_cli_prompt("   \n\t ") == ("", "")