"""Testes para DelegateTools._delegate_http_async e list_agents.

Cobre os dois caminhos de execução remota de agentes via MCP HTTP:
  - SSE path: execução inline na thread pool, resultado real enviado via SSE
  - Non-SSE path (Streamable HTTP): execução em background thread com
    job_id/task_id retornado imediatamente para polling posterior

E também a tool list_agents que retorna os agentes ativos na sessão.

Execute com:
  pytest tests/test_delegate_http_async.py -v
"""
from __future__ import annotations

import json
import re
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from quimera.runtime.config import ToolRuntimeConfig
from quimera.workspace import Workspace
from quimera.runtime.models import ToolCall, ToolResult
from quimera.runtime.tools.delegate import DelegateTools
from quimera.runtime.approval_broker import TrustedToolExecutionContext


@pytest.fixture
def delegation_tools(tmp_path):
    config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
    return DelegateTools(config)


@pytest.fixture
def dispatch_fn():
    return MagicMock(return_value="resultado do agente")


def _make_call(
    metadata: dict | None = None,
    args: dict | None = None,
) -> ToolCall:
    return ToolCall(
        name="delegate_task",
        arguments=args or {"target_agent": "codex", "request": "faz algo"},
        metadata=metadata or {},
    )


_DELEGATE_BG_THREAD = re.compile(r"delegate-\d+")

STEPS = [
    {"target_agent": "codex", "request": "faz algo", "context": "", "fallback_agents": []},
]


class TestGetTransport:
    """Testes para DelegateTools._get_transport().

    Verifica a detecção do transporte a partir do TrustedToolExecutionContext
    presente no metadata da ToolCall. O transporte determina se o agente será
    executado inline (SSE) ou em background thread (Streamable HTTP).
    """

    def test_detecta_http_mcp_via_trusted_context(self):
        """Objeto TrustedToolExecutionContext com transport=http_mcp."""
        call = _make_call(metadata={
            "trusted_context": TrustedToolExecutionContext(
                transport="http_mcp", run_id="r1", agent_name="claude",
            ),
        })
        assert DelegateTools._get_transport(call) == "http_mcp"

    def test_detecta_http_mcp_via_dict(self):
        """Metadata contém dict com transport=http_mcp (serializado)."""
        call = _make_call(metadata={
            "trusted_context": {"transport": "http_mcp"},
        })
        assert DelegateTools._get_transport(call) == "http_mcp"

    def test_sem_trusted_context_retorna_native(self):
        """Metadata sem trusted_context → fallback para native_tool_call."""
        call = _make_call()
        assert DelegateTools._get_transport(call) == "native_tool_call"

    def test_trusted_context_vazio_retorna_native(self):
        """trusted_context vazio → fallback para native_tool_call."""
        call = _make_call(metadata={"trusted_context": {}})
        assert DelegateTools._get_transport(call) == "native_tool_call"


@pytest.fixture(autouse=True)
def wait_delegate_threads():
    """Devolve `wait()`, que junta as threads `delegate-<task_id>` criadas pelo teste.

    Só as threads de background do non-SSE path (`delegate-<task_id>`) entram:
    `delegate-parallel-*` e `delegate-request-cancel` têm ciclo de vida próprio
    nos testes que as exercitam.

    O teardown roda depois que os decoradores `@patch` já saíram, por isso cada
    teste deve chamar `wait()` dentro do escopo dos patches; o join do teardown
    é só rede de segurança contra vazamento para o teste seguinte.
    """
    before = set(threading.enumerate())

    def wait(timeout: float = 30.0) -> None:
        for t in threading.enumerate():
            if t not in before and _DELEGATE_BG_THREAD.match(t.name):
                t.join(timeout)
                assert not t.is_alive(), f"{t.name} não terminou em {timeout}s"

    yield wait
    wait()


# ── SSE path ────────────────────────────────────────────────

class TestSSEPath:
    """SSE path: delegate executa inline na thread pool do MCP.

    Quando _mcp_state["sse_queue"] está presente, o agente executa
    sincronamente dentro da thread pool do _handle_tools_call, e o
    resultado real é entregue ao cliente via SSE event: message.

    Não há polling — o cliente SSE recebe o resultado assincronamente.
    """

    def test_sse_path_executa_inline_e_retorna_resultado(self, delegation_tools, dispatch_fn):
        """Com sse_queue presente, executa inline e retorna o resultado real do agente."""
        delegation_tools.set_delegate_fn(dispatch_fn)
        call = _make_call(metadata={
            "_mcp_state": {"sse_queue": MagicMock()},
        })
        result = delegation_tools._delegate_http_async(call, STEPS)
        assert result.ok is True
        assert result.content.startswith("resultado do agente")
        assert "delegação registrada como task" in result.content
        dispatch_fn.assert_called_once()

    def test_sse_path_passa_delegate_fn_correta(self, delegation_tools, dispatch_fn):
        """delegate_fn é invocada com a função de dispatch registrada."""
        delegation_tools.set_delegate_fn(dispatch_fn)
        call = _make_call(metadata={
            "_mcp_state": {"sse_queue": MagicMock()},
        })
        result = delegation_tools._delegate_http_async(call, STEPS)
        assert result.ok is True

    def test_sse_path_propaga_erro_do_agent(self, delegation_tools):
        """Exceção no dispatch é capturada e retornada como ToolResult com ok=False."""
        def failing_fn(*_a, **_kw):
            raise RuntimeError("falha no dispatch")

        delegation_tools.set_delegate_fn(failing_fn)
        call = _make_call(metadata={
            "_mcp_state": {"sse_queue": MagicMock()},
        })
        result = delegation_tools._delegate_http_async(call, STEPS)
        assert result.ok is False
        assert "falha no dispatch" in (result.error or "")

    def test_sse_path_com_chamada_sem_sse_queue(self, delegation_tools, dispatch_fn, tmp_path, wait_delegate_threads):
        """sse_queue=None + db_path configurado → cai no non-SSE path (background thread)."""
        delegation_tools.set_delegate_fn(dispatch_fn)
        call = _make_call(metadata={
            "_mcp_state": {"sse_queue": None},
        })
        result = delegation_tools._delegate_http_async(call, STEPS)
        wait_delegate_threads()
        assert result.ok is True

    def test_sse_path_com_metadata_vazio(self, delegation_tools, dispatch_fn, tmp_path, wait_delegate_threads):
        """Metadata sem _mcp_state + db_path configurado → cai no non-SSE path."""
        delegation_tools.set_delegate_fn(dispatch_fn)
        call = _make_call()
        result = delegation_tools._delegate_http_async(call, STEPS)
        wait_delegate_threads()
        assert result.ok is True

    def test_sse_path_usa_background_delegate_fn_quando_disponivel(self, delegation_tools):
        """Com background_delegate_fn setado, SSE path usa-o em vez de delegate_fn.

        Garante isolamento: Ctrl+C no fluxo principal não cancela o delegate
        assíncrono porque este usa um AgentClient próprio (background_delegate_fn),
        não o mesmo callable vinculado ao cancel_event do chat.
        """
        main_fn = MagicMock(return_value="resposta do main")
        bg_fn = MagicMock(return_value="resposta do background")

        delegation_tools.set_delegate_fn(main_fn)
        delegation_tools.set_background_delegate_fn(bg_fn)

        call = _make_call(metadata={"_mcp_state": {"sse_queue": MagicMock()}})
        result = delegation_tools._delegate_http_async(call, STEPS)

        assert result.ok is True
        assert result.content.startswith("resposta do background")
        assert "delegação registrada como task" in result.content
        bg_fn.assert_called_once()
        main_fn.assert_not_called()

    def test_sse_path_cai_para_delegate_fn_sem_background_fn(self, delegation_tools):
        """Sem background_delegate_fn, SSE path usa delegate_fn como fallback."""
        main_fn = MagicMock(return_value="resposta do main")

        delegation_tools.set_delegate_fn(main_fn)
        delegation_tools.set_background_delegate_fn(None)

        call = _make_call(metadata={"_mcp_state": {"sse_queue": MagicMock()}})
        result = delegation_tools._delegate_http_async(call, STEPS)

        assert result.ok is True
        assert result.content.startswith("resposta do main")
        assert "delegação registrada como task" in result.content
        main_fn.assert_called_once()

    def test_sse_path_com_steps_multiplos(self, delegation_tools):
        """Múltiplos steps são executados em sequência e os resultados agregados."""
        results = iter(["r1", "r2"])

        def multi_fn(agent_name, **_kw):
            return next(results)

        delegation_tools.set_delegate_fn(multi_fn)
        call = _make_call(metadata={
            "_mcp_state": {"sse_queue": MagicMock()},
        })
        steps = [
            {"target_agent": "codex", "request": "t1", "context": "", "fallback_agents": []},
            {"target_agent": "claude", "request": "t2", "context": "", "fallback_agents": []},
        ]
        result = delegation_tools._delegate_http_async(call, steps)
        assert result.ok is True
        assert "[codex] r1" in result.content
        assert "[claude] r2" in result.content


# ── Non-SSE path (Streamable HTTP) ─────────────────────────

class TestNonSSEPath:
    """Non-SSE path: delegate executa em background thread.

    Quando sse_queue não está disponível, a chamada cria um job/task
    no SQLite, retorna {job_id, task_id, status} imediatamente e o
    agente executa em uma threading.Thread daemon. O cliente faz
    polling via get_job/list_tasks para obter o resultado.
    """

    @patch("quimera.runtime.tools.delegate.get_job", return_value={"status": "active", "started_at": "2026-06-11 20:23:11"})
    @patch("quimera.runtime.tools.delegate.update_job_status")
    @patch("quimera.runtime.tools.delegate.add_job", return_value=42)
    @patch("quimera.runtime.tools.delegate.create_task", return_value=99)
    def test_non_sse_path_retorna_job_id_task_id(
        self, mock_create, mock_add, mock_update_job, mock_get_job, delegation_tools, dispatch_fn, tmp_path,
        wait_delegate_threads,
    ):
        """Retorna status/timestamp inicial sem depender de polling posterior."""
        delegation_tools.set_delegate_fn(dispatch_fn)
        call = _make_call(metadata={
            "_mcp_state": {"sse_queue": None},
        })
        result = delegation_tools._delegate_http_async(call, STEPS)
        wait_delegate_threads()
        assert result.ok is True
        data = json.loads(result.content)
        assert data["job_id"] == 42
        assert data["task_id"] == 99
        assert data["status"] == "in_progress"
        assert data["job_status"] == "active"
        assert data["task_status"] == "in_progress"
        assert data["started_at"] == "2026-06-11 20:23:11"
        mock_add.assert_called_once()
        mock_create.assert_called_once()
        expected_db = str(delegation_tools.workspace.tasks_db)
        mock_update_job.assert_any_call(42, "active", db_path=expected_db)
        mock_get_job.assert_called_once_with(42, db_path=expected_db)

    def test_non_sse_path_sem_db_path_retorna_erro(self, delegation_tools, dispatch_fn):
        """Sem db_path configurado → erro: 'db_path not configured'."""
        delegation_tools.config.workspace = None
        delegation_tools.set_delegate_fn(dispatch_fn)
        call = _make_call()
        result = delegation_tools._delegate_http_async(call, STEPS)
        assert result.ok is False
        assert "db_path not configured" in (result.error or "")

    @patch("quimera.runtime.tools.delegate.add_job", side_effect=ValueError("db locked"))
    def test_non_sse_path_add_job_falha_retorna_erro(
        self, mock_add, delegation_tools, dispatch_fn, tmp_path,
    ):
        """add_job lança exceção → 'Failed to create job'."""
        delegation_tools.set_delegate_fn(dispatch_fn)
        call = _make_call()
        result = delegation_tools._delegate_http_async(call, STEPS)
        assert result.ok is False
        assert "Failed to create job" in (result.error or "")

    @patch("quimera.runtime.tools.delegate.add_job", return_value=42)
    @patch("quimera.runtime.tools.delegate.create_task", side_effect=RuntimeError("db error"))
    def test_non_sse_path_create_task_falha_retorna_erro(
        self, mock_create, mock_add, delegation_tools, dispatch_fn, tmp_path,
    ):
        """create_task lança exceção → 'Failed to create task'."""
        delegation_tools.set_delegate_fn(dispatch_fn)
        call = _make_call()
        result = delegation_tools._delegate_http_async(call, STEPS)
        assert result.ok is False
        assert "Failed to create task" in (result.error or "")

    @patch("quimera.runtime.tools.delegate.add_job", return_value=42)
    @patch("quimera.runtime.tools.delegate.create_task", return_value=99)
    def test_non_sse_path_step_one_info_usado_no_job_desc(
        self, mock_create, mock_add, delegation_tools, dispatch_fn, tmp_path,
        wait_delegate_threads,
    ):
        """A descrição do job contém agent_name e task do primeiro step."""
        delegation_tools.set_delegate_fn(dispatch_fn)
        call = _make_call()
        delegation_tools._delegate_http_async(call, STEPS)
        wait_delegate_threads()
        desc = mock_add.call_args[0][0] if mock_add.call_args else ""
        assert "codex" in desc
        assert "faz algo" in desc

    def test_non_sse_background_thread_completa_task(self, delegation_tools, tmp_path, wait_delegate_threads):
        """Background thread completa com sucesso: complete_task e update_job_status chamados."""
        db_path = delegation_tools.workspace.tasks_db
        from quimera.tasks import api as task_mod
        task_mod.init_db(str(db_path))
        job_id = task_mod.add_job("test job", db_path=str(db_path))
        task_id = task_mod.create_task(
            job_id, "task test", status="in_progress",
            assigned_to="codex", origin="mcp_http_delegate",
            db_path=str(db_path),
        )

        dispatch = MagicMock(return_value="sucesso")
        delegation_tools.set_delegate_fn(dispatch)
        call = _make_call(metadata={
            "_mcp_state": {"sse_queue": None},
        })

        with (
            patch("quimera.runtime.tools.delegate.add_job", return_value=job_id),
            patch("quimera.runtime.tools.delegate.create_task", return_value=task_id),
            patch("quimera.runtime.tools.delegate.complete_task") as mock_complete,
            patch("quimera.runtime.tools.delegate.transition_task") as mock_fail,
            patch("quimera.runtime.tools.delegate.update_job_status") as mock_update_job,
        ):
            result = delegation_tools._delegate_http_async(call, STEPS)
            assert result.ok is True
            wait_delegate_threads()
            mock_complete.assert_called_once()
            mock_fail.assert_not_called()
            assert mock_update_job.call_args_list[0].args == (job_id, "active")
            assert mock_update_job.call_args_list[0].kwargs == {"db_path": str(db_path)}
            assert mock_update_job.call_args_list[1].args == (job_id, "completed")
            assert mock_update_job.call_args_list[1].kwargs == {"db_path": str(db_path)}

    def test_non_sse_background_thread_falha_task(self, delegation_tools, tmp_path, wait_delegate_threads):
        """Dispatch retorna None (falha silenciosa) → transition_task(failed) e update_job_status(failed) chamados."""
        db_path = delegation_tools.workspace.tasks_db
        from quimera.tasks import api as task_mod
        task_mod.init_db(str(db_path))
        job_id = task_mod.add_job("test job", db_path=str(db_path))
        task_id = task_mod.create_task(
            job_id, "task test", status="in_progress",
            assigned_to="codex", origin="mcp_http_delegate",
            db_path=str(db_path),
        )

        dispatch = MagicMock(return_value=None)
        delegation_tools.set_delegate_fn(dispatch)
        call = _make_call(metadata={
            "_mcp_state": {"sse_queue": None},
        })

        with (
            patch("quimera.runtime.tools.delegate.add_job", return_value=job_id),
            patch("quimera.runtime.tools.delegate.create_task", return_value=task_id),
            patch("quimera.runtime.tools.delegate.complete_task") as mock_complete,
            patch("quimera.runtime.tools.delegate.transition_task") as mock_fail,
            patch("quimera.runtime.tools.delegate.update_job_status") as mock_update_job,
        ):
            result = delegation_tools._delegate_http_async(call, STEPS)
            assert result.ok is True
            wait_delegate_threads()
            mock_complete.assert_not_called()
            mock_fail.assert_called_once()
            assert mock_update_job.call_args_list[0].args == (job_id, "active")
            assert mock_update_job.call_args_list[0].kwargs == {"db_path": str(db_path)}
            assert mock_update_job.call_args_list[1].args == (job_id, "failed")
            assert mock_update_job.call_args_list[1].kwargs == {"db_path": str(db_path)}

    @patch("quimera.runtime.tools.delegate.add_job", return_value=42)
    @patch("quimera.runtime.tools.delegate.create_task", return_value=99)
    @patch("quimera.runtime.tools.delegate.complete_task")
    @patch("quimera.runtime.tools.delegate.transition_task")
    @patch("quimera.runtime.tools.delegate.update_job_status")
    def test_non_sse_usa_background_delegate_fn_quando_disponivel(
        self, mock_update, mock_fail, mock_complete, mock_create, mock_add,
        delegation_tools, tmp_path, wait_delegate_threads,
    ):
        """Non-SSE background thread usa background_delegate_fn em vez de delegate_fn.

        Garante que o delegate assíncrono usa um AgentClient isolado
        (background_delegate_fn), de modo que o cancel_checker do fluxo
        principal não interrompe a thread de background.
        """
        main_fn = MagicMock(return_value="resposta do main")
        bg_fn = MagicMock(return_value="resposta do background")

        delegation_tools.set_delegate_fn(main_fn)
        delegation_tools.set_background_delegate_fn(bg_fn)

        # cancel_checker retorna True imediatamente (simula Ctrl+C no chat principal)
        delegation_tools.set_cancel_checker(lambda: True)

        call = _make_call(metadata={"_mcp_state": {"sse_queue": None}})
        result = delegation_tools._delegate_http_async(call, STEPS)

        # Retorno imediato com job/task ids — cancel do chat não impede o disparo
        assert result.ok is True

        # Aguarda a thread de background concluir
        wait_delegate_threads()

        # background_delegate_fn foi chamada (não main_fn)
        bg_fn.assert_called_once()
        main_fn.assert_not_called()

        # complete_task chamado: a thread de background completou sem ser cancelada
        mock_complete.assert_called_once()
        mock_fail.assert_not_called()

    @patch("quimera.runtime.tools.delegate.add_job", return_value=42)
    @patch("quimera.runtime.tools.delegate.create_task", return_value=99)
    @patch("quimera.runtime.tools.delegate.complete_task")
    @patch("quimera.runtime.tools.delegate.transition_task")
    @patch("quimera.runtime.tools.delegate.update_job_status")
    def test_non_sse_cancel_checker_nao_interrompe_background_thread(
        self, mock_update, mock_fail, mock_complete, mock_create, mock_add,
        delegation_tools, tmp_path, wait_delegate_threads,
    ):
        """Cancel do chat principal (cancel_checker=True) não para thread de background.

        O delegate via MCP HTTP roda até concluir independentemente de Ctrl+C
        no fluxo principal, pois cancel_checker não é passado para _execute_steps_inner
        no path assíncrono.
        """
        # cancel_checker já retorna True desde o início — simula Ctrl+C
        delegation_tools.set_cancel_checker(lambda: True)
        delegation_tools.set_delegate_fn(MagicMock(return_value="resultado"))

        call = _make_call(metadata={"_mcp_state": {"sse_queue": None}})
        result = delegation_tools._delegate_http_async(call, STEPS)

        # retorno imediato correto
        assert result.ok is True
        data = __import__("json").loads(result.content)
        assert data["job_id"] == 42

        # aguarda background completar
        wait_delegate_threads()

        # background completou apesar do cancel_checker ativo no fluxo principal
        mock_complete.assert_called_once()
        mock_fail.assert_not_called()

    def test_non_sse_background_thread_exception_nao_propaga(self, delegation_tools, tmp_path, wait_delegate_threads):
        """Exceção no complete_task (pós-agente) não quebra o retorno inicial."""
        dispatch = MagicMock(return_value="ok")
        delegation_tools.set_delegate_fn(dispatch)
        call = _make_call(metadata={
            "_mcp_state": {"sse_queue": None},
        })

        with (
            patch("quimera.runtime.tools.delegate.add_job", return_value=1),
            patch("quimera.runtime.tools.delegate.create_task", return_value=1),
            patch("quimera.runtime.tools.delegate.complete_task",
                  side_effect=RuntimeError("db failure after call")),
            patch("quimera.runtime.tools.delegate.update_job_status"),
        ):
            result = delegation_tools._delegate_http_async(call, STEPS)
            assert result.ok is True
            wait_delegate_threads()


# ── get_db_path ────────────────────────────────────────────

class TestGetDbPath:
    """DelegateTools._get_db_path(): usa o banco canônico do Workspace."""

    def test_db_path_configurado_retorna_string(self, delegation_tools):
        """O path vem diretamente do Workspace atual."""
        assert delegation_tools._get_db_path() == str(delegation_tools.workspace.tasks_db)

    def test_db_path_none_retorna_none(self, delegation_tools):
        """Sem Workspace, o fallback defensivo retorna None."""
        delegation_tools.config.workspace = None
        assert delegation_tools._get_db_path() is None


# ── list_agents ─────────────────────────────────────────────

class TestListAgents:
    """Tool list_agents: retorna catálogo compacto dos agentes ativos.

    Usa o provider registrado via set_active_agents_provider().
    Sem provider, retorna lista vazia (não falha).
    """

    def test_list_agents_sem_provider_retorna_lista_vazia(self, delegation_tools):
        """Nenhum provider registrado → []."""
        call = _make_call(args={})
        result = delegation_tools.list_agents(call)
        assert result.ok is True
        assert result.content == "[]"

    def test_list_agents_retorna_agentes_ordenados(self, delegation_tools):
        """Agentes retornados em ordem alfabética."""
        delegation_tools.set_active_agents_provider(
            lambda: ["claude", "opencode-big-pickle", "codex"],
        )
        call = _make_call(args={})
        result = delegation_tools.list_agents(call)
        assert result.ok is True
        agents = json.loads(result.content)
        assert [agent["name"] for agent in agents] == [
            "claude",
            "codex",
            "opencode-big-pickle",
        ]
        # Sem avaliações observadas, best_for não deve ser inferido do perfil.
        assert "best_for" not in agents[0]
        assert "tier" in agents[0]
        assert "tools" in agents[0]

    def test_list_agents_ignora_agentes_vazios(self, delegation_tools):
        """Strings vazias e None são filtrados da lista."""
        delegation_tools.set_active_agents_provider(
            lambda: ["codex", "", None, "claude"],
        )
        call = _make_call(args={})
        result = delegation_tools.list_agents(call)
        agents = json.loads(result.content)
        assert [agent["name"] for agent in agents] == ["claude", "codex"]

    def test_list_agents_inclui_stats_compactos_quando_disponiveis(self, delegation_tools):
        """Stats objetivos complementam o profile sem despejar o /stats inteiro."""
        delegation_tools.set_active_agents_provider(lambda: ["codex"])
        delegation_tools.set_agent_stats_provider(
            lambda _agent: {
                "responses_total": 12,
                "avg_latency_seconds": 8.25,
                "tool_calls_total": 40,
                "tool_success_rate": 0.95,
                "invalid_tool_calls": 2,
                "tool_loop_abortions": 0,
                "redundancias": 9,
                "next_step_clarity_rate": 0.5,
            }
        )

        result = delegation_tools.list_agents(_make_call(args={}))
        observed = json.loads(result.content)[0]["observed"]

        assert observed == {
            "responses": 12,
            "latency_s": 8.25,
            "tool_calls": 40,
            "tool_success": 0.95,
            "invalid_tools": 2,
        }

    def test_list_agents_inclui_suspensos_com_prazo_sem_oferece_los_para_delegate(self, delegation_tools):
        delegation_tools.set_active_agents_provider(lambda: ["codex"])
        delegation_tools.set_agent_suspensions_provider(
            lambda: [
                SimpleNamespace(
                    name="opencode-model",
                    reason="rate limit do provedor",
                    remaining_seconds=12.1,
                )
            ]
        )

        agents = json.loads(delegation_tools.list_agents(_make_call(args={})).content)
        by_name = {agent["name"]: agent for agent in agents}

        assert set(by_name) == {"codex", "opencode-model"}
        assert "available" not in by_name["codex"]
        assert by_name["opencode-model"]["available"] is False
        assert by_name["opencode-model"]["retry_after_s"] == 13
        assert by_name["opencode-model"]["reason"] == "rate limit do provedor"
        # A lista usada pela validacao/execucao continua sendo apenas a de
        # agentes disponiveis e nao inclui o suspenso.
        assert delegation_tools._resolve_active_agents() == {"codex"}

    def test_delegate_task_bloqueia_quando_todos_os_agentes_estao_suspensos(self, delegation_tools):
        dispatch = MagicMock(return_value="unexpected")
        delegation_tools.set_delegate_fn(dispatch)
        delegation_tools.set_active_agents_provider(lambda: [])
        delegation_tools.set_agent_suspensions_provider(
            lambda: [
                SimpleNamespace(
                    name="opencode-model",
                    reason="rate limit do provedor",
                    remaining_seconds=12.1,
                )
            ]
        )

        result = delegation_tools.delegate_task(
            _make_call(args={"target_agent": "opencode-model", "request": "execute"})
        )

        assert result.ok is False
        assert "13 s" in result.error
        dispatch.assert_not_called()

    def test_list_agents_provider_falha_retorna_vazio(self, delegation_tools):
        """Provider lança exceção → retorna [] (graceful degradation)."""
        def failing_provider():
            raise RuntimeError("pool unavailable")

        delegation_tools.set_active_agents_provider(failing_provider)
        call = _make_call(args={})
        result = delegation_tools.list_agents(call)
        assert result.ok is True
        assert result.content == "[]"


# ── cleanup_callback ────────────────────────────────────────

class TestCleanupCallback:
    """Testes para o callback de limpeza (_cleanup_sub_agent_stream).

    O cleanup_callback é invocado após cada execução de step (sucesso ou
    falha total de fallbacks) para remover o estado transitório de render
    do agente chamado (_stream_states, _rolling_buffers, transient agents).
    """

    def test_cleanup_chamado_no_sucesso(self):
        """Step bem-sucedido → cleanup_callback chamado com o nome do agente."""
        cleanup = MagicMock()
        result = DelegateTools._execute_steps_inner(
            STEPS,
            MagicMock(return_value="ok"),
            progress_callback=None,
            resolve_active_agents_fn=lambda: {"codex"},
            normalize_agent_fn=lambda s: s.lower().lstrip("/"),
            cleanup_callback=cleanup,
        )
        assert result.ok is True
        cleanup.assert_called_once_with("codex")

    def test_cleanup_chamado_apos_fallback_bem_sucedido(self):
        """Agente principal falha, fallback responde → cleanup para o fallback."""
        cleanup = MagicMock()
        call_count = [0]

        def dispatch(agent, **_kw):
            call_count[0] += 1
            if call_count[0] == 1:
                return None  # codex falha
            return "resposta do fallback"  # claude responde

        steps = [
            {"target_agent": "codex", "request": "t1", "context": "", "fallback_agents": ["claude"]},
        ]
        result = DelegateTools._execute_steps_inner(
            steps,
            dispatch,
            progress_callback=None,
            resolve_active_agents_fn=lambda: {"codex", "claude"},
            normalize_agent_fn=lambda s: s.lower().lstrip("/"),
            cleanup_callback=cleanup,
        )
        assert result.ok is True
        assert result.content == "resposta do fallback"
        cleanup.assert_called_once_with("claude")

    def test_cleanup_chamado_quando_todos_fallbacks_retornam_none(self):
        """Todos os targets retornam None → cleanup_callback chamado para o último."""
        cleanup = MagicMock()

        def dispatch_all_none(agent, **_kw):
            return None

        result = DelegateTools._execute_steps_inner(
            STEPS,
            dispatch_all_none,
            progress_callback=None,
            resolve_active_agents_fn=lambda: {"codex"},
            normalize_agent_fn=lambda s: s.lower().lstrip("/"),
            cleanup_callback=cleanup,
        )
        assert result.ok is False
        cleanup.assert_called_once_with("codex")

    def test_cleanup_chamado_quando_todos_fallbacks_lancam_excecao(self):
        """Todos os targets lançam exceção → cleanup_callback chamado para o último."""
        cleanup = MagicMock()

        def dispatch_raise(agent, **_kw):
            raise RuntimeError(f"falha: {agent}")

        result = DelegateTools._execute_steps_inner(
            STEPS,
            dispatch_raise,
            progress_callback=None,
            resolve_active_agents_fn=lambda: {"codex"},
            normalize_agent_fn=lambda s: s.lower().lstrip("/"),
            cleanup_callback=cleanup,
        )
        assert result.ok is False
        cleanup.assert_called_once_with("codex")

    def test_cleanup_chamado_quando_todos_fallbacks_com_fallback_total(self):
        """Fallback chain inteira falha (None + exceção) → cleanup para o último."""
        cleanup = MagicMock()
        call_count = [0]

        def dispatch_mixed(agent, **_kw):
            call_count[0] += 1
            if call_count[0] == 1:
                return None  # codex: None
            raise RuntimeError(f"falha: {agent}")  # claude: exception

        steps = [
            {"target_agent": "codex", "request": "t1", "context": "", "fallback_agents": ["claude"]},
        ]
        result = DelegateTools._execute_steps_inner(
            steps,
            dispatch_mixed,
            progress_callback=None,
            resolve_active_agents_fn=lambda: {"codex", "claude"},
            normalize_agent_fn=lambda s: s.lower().lstrip("/"),
            cleanup_callback=cleanup,
        )
        assert result.ok is False
        cleanup.assert_called_once_with("claude")

    def test_cleanup_nao_chamado_sem_callback(self):
        """Nenhum cleanup_callback registrado → não levanta exceção."""
        result = DelegateTools._execute_steps_inner(
            STEPS,
            MagicMock(return_value="ok"),
            progress_callback=None,
            resolve_active_agents_fn=lambda: {"codex"},
            normalize_agent_fn=lambda s: s.lower().lstrip("/"),
            cleanup_callback=None,
        )
        assert result.ok is True

    def test_cleanup_falha_nao_quebra_fluxo(self):
        """cleanup_callback lança exceção → não interrompe o fluxo de sucesso."""
        def failing_cleanup(agent):
            raise RuntimeError("limpeza falhou")

        result = DelegateTools._execute_steps_inner(
            STEPS,
            MagicMock(return_value="ok"),
            progress_callback=None,
            resolve_active_agents_fn=lambda: {"codex"},
            normalize_agent_fn=lambda s: s.lower().lstrip("/"),
            cleanup_callback=failing_cleanup,
        )
        assert result.ok is True
        assert result.content == "ok"

    def test_cleanup_chamado_em_cada_step_multi_step(self):
        """Múltiplos steps → cleanup_callback chamado após cada step bem-sucedido."""
        cleanup = MagicMock()
        results = iter(["r1", "r2"])

        def multi_fn(agent, **_kw):
            return next(results)

        steps = [
            {"target_agent": "codex", "request": "t1", "context": "", "fallback_agents": []},
            {"target_agent": "claude", "request": "t2", "context": "", "fallback_agents": []},
        ]
        result = DelegateTools._execute_steps_inner(
            steps,
            multi_fn,
            progress_callback=None,
            resolve_active_agents_fn=lambda: {"codex", "claude"},
            normalize_agent_fn=lambda s: s.lower().lstrip("/"),
            cleanup_callback=cleanup,
        )
        assert result.ok is True
        assert cleanup.call_count == 2
        cleanup.assert_any_call("codex")
        cleanup.assert_any_call("claude")

    def test_cleanup_chamado_no_step_que_falha_dentro_de_multi_step(self):
        """Step 1 falha totalmente → cleanup para o último tentado antes de retornar erro."""
        cleanup = MagicMock()

        def dispatch_all_none(agent, **_kw):
            return None

        steps = [
            {"target_agent": "codex", "request": "t1", "context": "", "fallback_agents": ["claude"]},
            {"target_agent": "gemini", "request": "t2", "context": "", "fallback_agents": []},
        ]
        result = DelegateTools._execute_steps_inner(
            steps,
            dispatch_all_none,
            progress_callback=None,
            resolve_active_agents_fn=lambda: {"codex", "claude", "gemini"},
            normalize_agent_fn=lambda s: s.lower().lstrip("/"),
            cleanup_callback=cleanup,
        )
        assert result.ok is False
        # O step 1 tentou codex (None) → claude (None) → cleanup(claude)
        cleanup.assert_called_once_with("claude")


class TestGetCallingAgent:
    """Testes para DelegateTools._get_calling_agent().

    Verifica a extração do nome do agente chamador a partir do metadata
    de uma ToolCall, cobrindo os dois caminhos suportados: via campo
    direto 'calling_agent' (preenchido pelo openai_compat) e via
    TrustedToolExecutionContext (MCP).
    """

    def test_retorna_calling_agent_do_metadata_direto(self):
        """Campo 'calling_agent' no metadata é retornado normalizado em lowercase."""
        call = _make_call(metadata={"calling_agent": "Codex"})
        assert DelegateTools._get_calling_agent(call) == "codex"

    def test_retorna_calling_agent_com_espacos_trimados(self):
        """Espaços em torno do nome são removidos."""
        call = _make_call(metadata={"calling_agent": "  deepseek  "})
        assert DelegateTools._get_calling_agent(call) == "deepseek"

    def test_retorna_none_sem_metadata(self):
        """Sem metadata retorna None."""
        call = _make_call(metadata={})
        assert DelegateTools._get_calling_agent(call) is None

    def test_retorna_calling_agent_via_trusted_context_objeto(self):
        """Lê agent_name de TrustedToolExecutionContext quando não há campo direto."""
        ctx = TrustedToolExecutionContext(
            agent_name="claude",
            transport="native_tool_call",
            session_id="s1",
        )
        call = _make_call(metadata={"trusted_context": ctx})
        assert DelegateTools._get_calling_agent(call) == "claude"

    def test_retorna_calling_agent_via_trusted_context_dict(self):
        """Lê agent_name de dict trusted_context quando não há campo direto."""
        call = _make_call(metadata={"trusted_context": {"agent_name": "Gemini", "transport": "http_mcp"}})
        assert DelegateTools._get_calling_agent(call) == "gemini"

    def test_campo_direto_tem_prioridade_sobre_trusted_context(self):
        """'calling_agent' direto tem precedência sobre trusted_context."""
        ctx = TrustedToolExecutionContext(
            agent_name="claude",
            transport="native_tool_call",
            session_id="s1",
        )
        call = _make_call(metadata={"calling_agent": "codex", "trusted_context": ctx})
        assert DelegateTools._get_calling_agent(call) == "codex"

    def test_calling_agent_vazio_ignorado_retorna_via_trusted_context(self):
        """String vazia em 'calling_agent' não é considerada — cai para trusted_context."""
        call = _make_call(metadata={"calling_agent": "", "trusted_context": {"agent_name": "gemini"}})
        assert DelegateTools._get_calling_agent(call) == "gemini"

    def test_retorna_none_quando_trusted_context_dict_sem_agent_name(self):
        """trusted_context como dict sem 'agent_name' retorna None."""
        call = _make_call(metadata={"trusted_context": {"transport": "http_mcp"}})
        assert DelegateTools._get_calling_agent(call) is None


class TestCallAgentAutoReferencia:
    """Testes para o bloqueio de auto-referência em delegate().

    Garante que um agente não pode delegar para si mesmo, seja no step
    principal, nos fallback_agents ou nos delegations.
    """

    def _make_tools(self, tmp_path) -> DelegateTools:
        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        tools.set_delegate_fn(MagicMock(return_value="ok"))
        tools.set_active_agents_provider(lambda: ["codex", "claude", "deepseek"])
        return tools

    def test_bloqueia_main_step_auto_referencia(self, tmp_path):
        """Agente não pode delegar o step principal para si mesmo."""
        tools = self._make_tools(tmp_path)
        call = _make_call(
            metadata={"calling_agent": "deepseek"},
            args={"target_agent": "deepseek", "request": "faz algo"},
        )
        result = tools.delegate_task(call)
        assert result.ok is False
        assert "cannot delegate to itself" in result.error


    def test_delegate_passes_source_agent_chain_and_id(self, tmp_path):
        """Delegações carregam origem, cadeia e id para renderização no feed."""
        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        captured: list[tuple[str, dict]] = []

        def dispatch(agent, **kwargs):
            captured.append((agent, kwargs))
            return "ok"

        tools.set_delegate_fn(dispatch)
        tools.set_active_agents_provider(lambda: ["codex", "claude"])

        call = _make_call(
            metadata={"calling_agent": "claude"},
            args={"target_agent": "codex", "request": "revisar"},
        )

        result = tools.delegate_task(call)

        assert result.ok is True
        assert captured[0][0] == "codex"
        delegation = captured[0][1]["delegation"]
        assert captured[0][1]["from_agent"] == "claude"
        assert delegation["chain"] == ["claude", "codex"]
        assert delegation["delegation_id"].startswith("dlg-")


    def test_delegate_stops_on_user_cancel_without_trying_fallbacks(self, tmp_path):
        """Cancelamento do usuário não deve virar fallback silencioso."""
        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        dispatched = []
        cancel_state = {"cancelled": False}

        def dispatch(agent, **kwargs):
            dispatched.append(agent)
            cancel_state["cancelled"] = True
            return None

        tools.set_delegate_fn(dispatch)
        tools.set_active_agents_provider(lambda: ["codex", "claude"])
        tools.set_cancel_checker(lambda: cancel_state["cancelled"])

        call = _make_call(
            metadata={"calling_agent": "deepseek"},
            args={
                "target_agent": "codex",
                "request": "faz algo",
                "fallback_agents": ["claude"],
            },
        )

        result = tools.delegate_task(call)

        assert result.ok is False
        assert result.error == "Execução cancelada"
        assert dispatched == ["codex"]

    def test_mcp_request_cancel_stops_sequential_delegate_and_fallbacks(self, tmp_path):
        """Cancelamento da request MCP alcança o AgentClient isolado do delegate."""
        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        request_cancel = threading.Event()
        dispatch_started = threading.Event()
        agent_cancelled = threading.Event()
        dispatched: list[str] = []

        def dispatch(agent, **kwargs):
            dispatched.append(agent)
            kwargs["cancel_handle"].register(agent_cancelled.set)
            dispatch_started.set()
            agent_cancelled.wait(timeout=2)
            return None

        tools.set_delegate_fn(dispatch)
        tools.set_active_agents_provider(lambda: ["codex", "claude"])
        call = _make_call(
            metadata={"_mcp_cancel_event": request_cancel},
            args={
                "target_agent": "codex",
                "request": "faz algo",
                "fallback_agents": ["claude"],
            },
        )
        result_holder: list[ToolResult] = []
        worker = threading.Thread(
            target=lambda: result_holder.append(tools.delegate_task(call)),
            daemon=True,
        )

        worker.start()
        assert dispatch_started.wait(timeout=1)
        request_cancel.set()
        worker.join(timeout=2)

        assert not worker.is_alive()
        assert agent_cancelled.is_set()
        assert dispatched == ["codex"]
        assert result_holder[0].ok is False
        assert result_holder[0].error == "Execução cancelada"


    def test_parallel_delegate_timeout_cleans_up_and_preserves_completed_result(
        self,
        tmp_path,
    ):
        """Timeout encerra o step pendente sem perder respostas já concluídas."""
        config = ToolRuntimeConfig(
            workspace=Workspace(tmp_path),
            delegate_parallel_timeout_seconds=1,
        )
        tools = DelegateTools(config)
        release_slow = threading.Event()
        cleaned: list[str] = []

        def dispatch(agent, **kwargs):
            if agent == "slow":
                release_slow.wait(timeout=5)
                return None
            return "resultado rápido"

        def cleanup(agent: str) -> None:
            cleaned.append(agent)
            if agent == "slow":
                release_slow.set()

        steps = [
            {
                "target_agent": "fast",
                "fallback_agents": [],
                "request": "rápido",
                "context": "",
                "source_agent": "",
            },
            {
                "target_agent": "slow",
                "fallback_agents": [],
                "request": "lento",
                "context": "",
                "source_agent": "",
            },
        ]

        result = tools._execute_steps_parallel(
            steps,
            dispatch,
            None,
            lambda: {"fast", "slow"},
            lambda value: str(value or ""),
            cleanup,
        )

        assert result.ok is False
        assert "excedeu o limite" in str(result.error)
        assert "[fast] resultado rápido" in result.content
        assert "slow" in cleaned

    def test_parallel_delegate_timeout_rejects_late_success(self, tmp_path):
        """Resultado posterior ao deadline não pode sobrescrever o timeout."""
        config = ToolRuntimeConfig(
            workspace=Workspace(tmp_path),
            delegate_parallel_timeout_seconds=1,
        )
        tools = DelegateTools(config)
        release_slow = threading.Event()

        def dispatch(agent, **kwargs):
            release_slow.wait(timeout=5)
            return "late success"

        def cleanup(agent: str) -> None:
            if threading.current_thread() is threading.main_thread():
                worker = next(
                    thread
                    for thread in threading.enumerate()
                    if thread.name == "delegate-parallel-0"
                )
                release_slow.set()
                worker.join(timeout=1)
                assert worker.is_alive() is False

        steps = [
            {
                "target_agent": "slow",
                "fallback_agents": [],
                "request": "lento",
                "context": "",
                "source_agent": "",
            },
        ]

        result = tools._execute_steps_parallel(
            steps,
            dispatch,
            None,
            lambda: {"slow"},
            lambda value: str(value or ""),
            cleanup,
        )

        assert result.ok is False
        assert "excedeu o limite" in str(result.error)
        assert "late success" not in result.content

    def test_parallel_delegate_timeout_cancels_blocked_step_and_discards_late_result(
        self,
        tmp_path,
    ):
        """Timeout cancela a execução real do step bloqueado e ignora retorno tardio."""
        config = ToolRuntimeConfig(
            workspace=Workspace(tmp_path),
            delegate_parallel_timeout_seconds=1,
        )
        tools = DelegateTools(config)
        cancel_seen = threading.Event()
        blocked_finished = threading.Event()

        def dispatch(agent, **kwargs):
            if agent == "blocked":
                kwargs["cancel_handle"].register(cancel_seen.set)
                assert cancel_seen.wait(timeout=4)
                blocked_finished.set()
                return "late blocked result"
            return "fast result"

        steps = [
            {
                "target_agent": "blocked",
                "fallback_agents": [],
                "request": "bloquear",
                "context": "",
                "source_agent": "",
            },
            {
                "target_agent": "fast",
                "fallback_agents": [],
                "request": "rapido",
                "context": "",
                "source_agent": "",
            },
        ]

        result = tools._execute_steps_parallel(
            steps,
            dispatch,
            None,
            lambda: {"blocked", "fast"},
            lambda value: str(value or ""),
        )

        assert result.ok is False
        assert "excedeu o limite" in str(result.error)
        assert cancel_seen.is_set()
        assert blocked_finished.is_set()
        assert "[fast] fast result" in result.content
        assert "late blocked result" not in result.content

    def test_bloqueia_main_step_case_insensitive(self, tmp_path):
        """Comparação de auto-referência é case-insensitive."""
        tools = self._make_tools(tmp_path)
        call = _make_call(
            metadata={"calling_agent": "codex"},
            args={"target_agent": "CODEX", "request": "faz algo"},
        )
        result = tools.delegate_task(call)
        assert result.ok is False
        assert "cannot delegate to itself" in result.error

    def test_permite_main_step_agente_diferente(self, tmp_path):
        """Delegação para agente diferente do chamador é permitida."""
        tools = self._make_tools(tmp_path)
        call = _make_call(
            metadata={"calling_agent": "deepseek"},
            args={"target_agent": "codex", "request": "faz algo"},
        )
        result = tools.delegate_task(call)
        assert result.ok is True

    def test_sem_calling_agent_nao_bloqueia(self, tmp_path):
        """Sem informação de agente chamador, não há bloqueio."""
        tools = self._make_tools(tmp_path)
        call = _make_call(
            metadata={},
            args={"target_agent": "codex", "request": "faz algo"},
        )
        result = tools.delegate_task(call)
        assert result.ok is True

    def test_filtra_self_de_fallback_agents(self, tmp_path):
        """Entradas auto-referentes em fallback_agents são removidas silenciosamente."""
        dispatched: list[str] = []

        def dispatch(agent, **kw):
            dispatched.append(agent)
            return "ok"

        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        tools.set_delegate_fn(dispatch)
        tools.set_active_agents_provider(lambda: ["codex", "claude", "deepseek"])

        call = _make_call(
            metadata={"calling_agent": "deepseek"},
            args={
                "target_agent": "codex",
                "request": "faz algo",
                "fallback_agents": ["deepseek", "claude"],
            },
        )
        result = tools.delegate_task(call)
        assert result.ok is True
        # deepseek filtrado dos fallbacks; dispatch ocorreu para codex
        assert dispatched == ["codex"]

    def test_bloqueia_delegation_step_auto_referencia(self, tmp_path):
        """Delegation step com agent_name igual ao chamador é bloqueado com erro."""
        tools = self._make_tools(tmp_path)
        call = _make_call(
            metadata={"calling_agent": "deepseek"},
            args={
                "target_agent": "codex",
                "request": "step 1",
                "steps": [
                    {"target_agent": "deepseek", "request": "step 2"},
                ],
            },
        )
        result = tools.delegate_task(call)
        assert result.ok is False
        assert "cannot delegate to itself" in result.error

    def test_filtra_self_de_delegation_fallback_agents(self, tmp_path):
        """Self em fallback_agents de um delegation step é removido silenciosamente."""
        dispatched: list[str] = []

        def dispatch(agent, **kw):
            dispatched.append(agent)
            return "ok"

        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        tools.set_delegate_fn(dispatch)
        tools.set_active_agents_provider(lambda: ["codex", "claude", "deepseek"])

        call = _make_call(
            metadata={"calling_agent": "deepseek"},
            args={
                "target_agent": "codex",
                "request": "step 1",
                "steps": [
                    {
                        "target_agent": "claude",
                        "request": "step 2",
                        "fallback_agents": ["deepseek", "codex"],
                    }
                ],
            },
        )
        result = tools.delegate_task(call)
        assert result.ok is True
        # step 1 → codex, step 2 → claude (deepseek filtrado dos fallbacks)
        assert dispatched == ["codex", "claude"]

    def test_bloqueia_com_prefixo_slash_no_agent_name(self, tmp_path):
        """Agent_name com prefixo / equivale ao mesmo agente (calling_agent)."""
        tools = self._make_tools(tmp_path)
        call = _make_call(
            metadata={"calling_agent": "deepseek"},
            args={"target_agent": "/deepseek", "request": "faz algo"},
        )
        result = tools.delegate_task(call)
        assert result.ok is False
        assert "cannot delegate to itself" in result.error

    def test_bloqueia_via_trusted_context(self, tmp_path):
        """Self-reference funciona com calling_agent vindo de TrustedToolExecutionContext."""
        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        tools.set_delegate_fn(MagicMock(return_value="ok"))
        tools.set_active_agents_provider(lambda: ["codex", "deepseek"])
        ctx = TrustedToolExecutionContext(
            agent_name="deepseek",
            transport="native_tool_call",
            session_id="s1",
        )
        call = _make_call(
            metadata={"trusted_context": ctx},
            args={"target_agent": "deepseek", "request": "faz algo"},
        )
        result = tools.delegate_task(call)
        assert result.ok is False
        assert "cannot delegate to itself" in result.error

    def test_fallback_agents_todos_self_referencia(self, tmp_path):
        """Todos fallback_agents são auto-referência → removidos sem erro."""
        dispatched: list[str] = []

        def dispatch(agent, **kw):
            dispatched.append(agent)
            return "ok"

        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        tools.set_delegate_fn(dispatch)
        tools.set_active_agents_provider(lambda: ["codex", "deepseek"])

        call = _make_call(
            metadata={"calling_agent": "deepseek"},
            args={
                "target_agent": "codex",
                "request": "faz algo",
                "fallback_agents": ["deepseek", "/deepseek", "  deepseek  "],
            },
        )
        result = tools.delegate_task(call)
        assert result.ok is True
        assert dispatched == ["codex"]

    def test_delegation_fallback_agents_todos_self_referencia(self, tmp_path):
        """Todos delegation fallback_agents são auto-referência → removidos sem erro."""
        dispatched: list[str] = []

        def dispatch(agent, **kw):
            dispatched.append(agent)
            return "ok"

        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        tools.set_delegate_fn(dispatch)
        tools.set_active_agents_provider(lambda: ["codex", "claude", "deepseek"])

        call = _make_call(
            metadata={"calling_agent": "deepseek"},
            args={
                "target_agent": "codex",
                "request": "step 1",
                "steps": [
                    {
                        "target_agent": "claude",
                        "request": "step 2",
                        "fallback_agents": ["deepseek", "/deepseek"],
                    }
                ],
            },
        )
        result = tools.delegate_task(call)
        assert result.ok is True
        assert dispatched == ["codex", "claude"]

    def test_bloqueia_main_step_com_prefixo_no_calling_agent(self, tmp_path):
        """calling_agent com prefixo / normaliza e bloqueia corretamente."""
        tools = self._make_tools(tmp_path)
        call = _make_call(
            metadata={"calling_agent": "/CODEX"},
            args={"target_agent": "codex", "request": "faz algo"},
        )
        result = tools.delegate_task(call)
        assert result.ok is False
        assert "cannot delegate to itself" in result.error


class TestOrchestratorRedelegationGuard:
    """Garante que o guard de redelegação distingue agente na cadeia orquestrada
    de agente chamado diretamente pelo humano com prefixo explícito."""

    def _make_tools(self, tmp_path, orchestrator="claude"):
        from quimera.runtime.tools.delegate import DelegateTools, ToolRuntimeConfig
        config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
        tools = DelegateTools(config)
        tools.set_delegate_fn(lambda agent, **kw: "ok")
        tools.set_active_agents_provider(lambda: ["claude", "codex", "opencode"])
        tools.set_orchestrator_provider(lambda: orchestrator)
        return tools

    def test_bloqueia_agente_delegado_pelo_orquestrador(self, tmp_path):
        """Agente com parent_agent == orquestrador NÃO pode redelegar."""
        tools = self._make_tools(tmp_path, orchestrator="claude")
        ctx = TrustedToolExecutionContext(
            agent_name="codex",
            parent_agent="claude",
        )
        call = _make_call(
            metadata={"trusted_context": ctx},
            args={"target_agent": "opencode", "request": "refatorar"},
        )
        result = tools.delegate_task(call)
        assert result.ok is False
        assert "cannot re-delegate" in result.error

    def test_permite_agente_chamado_diretamente_pelo_humano(self, tmp_path):
        """Agente com parent_agent=None (chamada direta humano) PODE delegar
        mesmo com orquestrador ativo."""
        tools = self._make_tools(tmp_path, orchestrator="claude")
        ctx = TrustedToolExecutionContext(
            agent_name="codex",
            parent_agent=None,
        )
        call = _make_call(
            metadata={"trusted_context": ctx},
            args={"target_agent": "opencode", "request": "refatorar"},
        )
        result = tools.delegate_task(call)
        assert result.ok is True

    def test_permite_agente_cujo_parent_nao_e_o_orquestrador(self, tmp_path):
        """Agente delegado por outro agente (não o orquestrador) também pode
        delegar — apenas a cadeia que parte do orquestrador é bloqueada."""
        tools = self._make_tools(tmp_path, orchestrator="claude")
        ctx = TrustedToolExecutionContext(
            agent_name="codex",
            parent_agent="opencode",
        )
        call = _make_call(
            metadata={"trusted_context": ctx},
            args={"target_agent": "opencode", "request": "revisar"},
        )
        result = tools.delegate_task(call)
        assert result.ok is True

    def test_orquestrador_pode_delegar(self, tmp_path):
        """O próprio orquestrador nunca é bloqueado."""
        tools = self._make_tools(tmp_path, orchestrator="claude")
        ctx = TrustedToolExecutionContext(
            agent_name="claude",
            parent_agent=None,
        )
        call = _make_call(
            metadata={"trusted_context": ctx},
            args={"target_agent": "codex", "request": "escrever testes"},
        )
        result = tools.delegate_task(call)
        assert result.ok is True


# ── background delegate fn (wiring) ─────────────────────────

class TestMakeBackgroundDelegateFn:
    """Testes para _make_background_delegate_fn (bootstrap/wiring).

    A closure precisa propagar o retorno de dispatch.delegate(): se retornar
    None, _execute_single_step interpreta como "no response" e dispara os
    fallback_agents mesmo após execução bem-sucedida do agente alvo. Além
    disso, cada chamada deve usar um dispatch isolado recém-criado — o run()
    de AgentClient não é reentrante, então delegações concorrentes não podem
    compartilhar client.
    """

    def test_falha_quando_background_dispatch_indisponivel(self):
        """Sem background dispatch, não deve cair no dispatch principal não reentrante."""
        from quimera.app.bootstrap.wiring import _make_background_delegate_fn

        task_services = MagicMock()
        task_services._create_background_dispatch_services.return_value = None
        dispatch_services = MagicMock()
        dispatch_services.delegate.return_value = "resposta do agente"

        fn = _make_background_delegate_fn(task_services, dispatch_services)
        with pytest.raises(RuntimeError, match="background"):
            fn("claude-opus", delegation={"task": "revisar"})

        dispatch_services.delegate.assert_not_called()

    def test_retorna_resultado_do_background_dispatch(self):
        """Com background dispatch disponível, usa-o e propaga o retorno."""
        from quimera.app.bootstrap.wiring import _make_background_delegate_fn

        background = MagicMock()
        background.delegate.return_value = "resposta via background"
        task_services = MagicMock()
        task_services._create_background_dispatch_services.return_value = background
        dispatch_services = MagicMock()

        fn = _make_background_delegate_fn(task_services, dispatch_services)
        result = fn("claude-opus", delegation={"task": "revisar"})

        assert result == "resposta via background"
        background.delegate.assert_called_once()
        dispatch_services.delegate.assert_not_called()

    def test_cria_dispatch_isolado_novo_a_cada_chamada(self):
        """Cada delegação recebe dispatch (e AgentClient) próprio, nunca cacheado."""
        from quimera.app.bootstrap.wiring import _make_background_delegate_fn

        created = []

        def _create():
            bg = MagicMock()
            bg.delegate.return_value = f"resposta-{len(created)}"
            created.append(bg)
            return bg

        task_services = MagicMock()
        task_services._create_background_dispatch_services.side_effect = _create
        dispatch_services = MagicMock()

        fn = _make_background_delegate_fn(task_services, dispatch_services)
        assert fn("codex", delegation={"task": "a"}) == "resposta-0"
        assert fn("codex", delegation={"task": "b"}) == "resposta-1"

        assert len(created) == 2
        assert created[0] is not created[1]

    def test_fecha_dispatch_isolado_apos_uso(self):
        """O dispatch criado por chamada é fechado ao final (libera o client)."""
        from quimera.app.bootstrap.wiring import _make_background_delegate_fn

        background = MagicMock()
        background.delegate.return_value = "ok"
        task_services = MagicMock()
        task_services._create_background_dispatch_services.return_value = background
        dispatch_services = MagicMock()

        fn = _make_background_delegate_fn(task_services, dispatch_services)
        fn("codex", delegation={"task": "a"})

        background.close.assert_called_once()

    def test_fecha_dispatch_isolado_mesmo_com_erro_no_delegate(self):
        """close() acontece mesmo quando delegate levanta exceção."""
        from quimera.app.bootstrap.wiring import _make_background_delegate_fn

        background = MagicMock()
        background.delegate.side_effect = RuntimeError("agente falhou")
        task_services = MagicMock()
        task_services._create_background_dispatch_services.return_value = background
        dispatch_services = MagicMock()

        fn = _make_background_delegate_fn(task_services, dispatch_services)
        with pytest.raises(RuntimeError, match="agente falhou"):
            fn("codex", delegation={"task": "a"})

        background.close.assert_called_once()

    def test_cancel_handle_cancela_agent_client_do_dispatch_isolado(self):
        """O cancel_handle do step chega ao AgentClient do dispatch isolado.

        Usa o helper real do TaskExecutorPool: com MagicMock no lugar dele, a
        remoção do método passaria despercebida (o mock aceita qualquer atributo).
        """
        from types import SimpleNamespace

        from quimera.app.bootstrap.wiring import _make_background_delegate_fn
        from quimera.tasks.executor_pool import TaskExecutorPool

        agent_client = MagicMock()
        background = MagicMock()
        background._get_agent_client.return_value = agent_client
        background.delegate.return_value = "ok"
        task_services = SimpleNamespace(
            _create_background_dispatch_services=lambda: background,
            _executor_pool=SimpleNamespace(
                _register_parallel_cancel_handle=TaskExecutorPool._register_parallel_cancel_handle,
            ),
        )
        registered = []
        cancel_handle = SimpleNamespace(register=registered.append)

        fn = _make_background_delegate_fn(task_services, MagicMock())
        assert fn("codex", delegation={"task": "a"}, cancel_handle=cancel_handle) == "ok"

        assert len(registered) == 1
        registered[0]()
        agent_client.cancel_active_work.assert_called_once()
        assert "cancel_handle" not in background.delegate.call_args.kwargs

    def test_factory_nao_pode_devolver_dispatch_principal(self):
        """Se o factory devolve o dispatch principal, falha em vez de reusar o client ativo."""
        from quimera.app.bootstrap.wiring import _make_background_delegate_fn

        dispatch_services = MagicMock()
        dispatch_services.delegate.return_value = "resposta"
        task_services = MagicMock()
        task_services._create_background_dispatch_services.return_value = dispatch_services

        fn = _make_background_delegate_fn(task_services, dispatch_services)
        with pytest.raises(RuntimeError, match="background"):
            fn("codex", delegation={"task": "a"})

        dispatch_services.delegate.assert_not_called()
        dispatch_services.close.assert_not_called()


def test_delegate_deduplicates_target_and_fallback_aliases(tmp_path):
    dispatched = []

    def dispatch(agent, **kwargs):
        dispatched.append(agent)
        return None

    config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
    tools = DelegateTools(config)
    tools.set_delegate_fn(dispatch)
    tools.set_active_agents_provider(lambda: ["codex", "claude"])
    result = tools.delegate_task(_make_call(args={
        "target_agent": "codex",
        "request": "faz algo",
        "fallback_agents": ["/codex", "claude", "/claude", "CLAUDE"],
    }))

    assert result.ok is False
    assert dispatched == ["codex", "claude"]


def test_delegate_rejects_non_boolean_parallel(tmp_path):
    config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
    tools = DelegateTools(config)
    tools.set_delegate_fn(MagicMock(return_value="ok"))
    tools.set_active_agents_provider(lambda: ["codex", "claude"])

    result = tools.delegate_task(_make_call(args={
        "target_agent": "codex",
        "request": "faz algo",
        "parallel": "false",
    }))

    assert result.ok is False
    assert "parallel" in str(result.error)
    assert "boolean" in str(result.error)
