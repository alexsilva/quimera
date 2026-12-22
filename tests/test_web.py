"""Testes unitários para WebTool (search_web e fetch_webpage)."""

from unittest.mock import patch, MagicMock

import json
import pytest

from quimera.runtime.config import ToolRuntimeConfig
from quimera.workspace import Workspace
from quimera.runtime.models import ToolCall
from quimera.runtime.policy import ToolPolicyError
from quimera.runtime.tools.web import WebTool, WebToolValidator


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def web_tool(tmp_path):
    """Retorna uma instância de WebTool com workspace temporário."""
    config = ToolRuntimeConfig(workspace=Workspace(tmp_path))
    return WebTool(config)


@pytest.fixture
def mock_curl():
    """Mocka WebTool._curl para evitar dependência externa."""
    with patch.object(WebTool, "_curl") as mock:
        yield mock


@pytest.fixture
def mock_post_curl():
    """Mocka WebTool._write_and_curl para chamadas POST."""
    with patch.object(WebTool, "_write_and_curl") as mock:
        yield mock


PUBLIC_ADDRINFO = [(2, 1, 6, "", ("93.184.216.34", 443))]


@pytest.fixture
def mock_public_dns():
    """Mocka a resolução DNS para devolver um IP público fixo."""
    with patch(
        "quimera.runtime.tools.web.socket.getaddrinfo",
        return_value=PUBLIC_ADDRINFO,
    ) as mock:
        yield mock


# ---------------------------------------------------------------------------
# search_web – sucesso com DuckDuckGo Lite HTML
# ---------------------------------------------------------------------------

DUCK_HTML_SAMPLE = """\
<html>
<body>
<form action="/lite/" method="post">
  <input name="q" type="text" />
  <input type="submit" value="Search" />
</form>
<table>
  <tr>
    <td class="result-snippet">Exemplo de snippet 1</td>
    <td><a class="result-link" href="https://exemplo1.com">Título 1</a></td>
  </tr>
  <tr>
    <td class="result-snippet">Snippet dois</td>
    <td><a class="result-link" href="https://exemplo2.org">Título 2</a></td>
  </tr>
</table>
</body>
</html>
"""


def test_search_web_returns_links(web_tool, mock_post_curl):
    """search_web retorna lista de links do HTML do DuckDuckGo Lite."""
    mock_post_curl.return_value = DUCK_HTML_SAMPLE

    result = web_tool.search_web(ToolCall(
        name="search_web",
        arguments={"query": "teste", "count": 2},
    ))

    assert result.ok is True
    data = result.data
    assert data["total"] == 2
    assert len(data["results"]) == 2
    assert data["results"][0]["title"] == "Título 1"
    assert data["results"][0]["url"] == "https://exemplo1.com"
    assert data["results"][0]["snippet"] == "Exemplo de snippet 1"


def test_search_web_empty_query(web_tool, mock_curl, mock_post_curl):
    """Query vazia retorna erro sem chamar curl."""
    result = web_tool.search_web(ToolCall(
        name="search_web",
        arguments={"query": ""},
    ))

    assert result.ok is False
    assert "obrigatório" in result.error.lower() or "query" in result.error.lower()
    mock_curl.assert_not_called()
    mock_post_curl.assert_not_called()


def test_search_web_uses_configured_urls(web_tool, mock_post_curl):
    """Confirma que as URLs das constantes da classe são usadas."""
    mock_post_curl.return_value = "<html></html>"

    web_tool.search_web(ToolCall(
        name="search_web",
        arguments={"query": "python"},
    ))

    # Deve chamar POST com a URL do DuckDuckGo Lite
    called_url = mock_post_curl.call_args_list[0][0][0]
    called_payload = mock_post_curl.call_args_list[0][0][1]
    assert "lite.duckduckgo.com/lite/" in called_url
    assert "q=python" in called_payload


def test_search_web_fallback_json(web_tool, mock_curl, mock_post_curl):
    """Quando o HTML não retorna links, tenta fallback JSON da API."""
    mock_post_curl.return_value = "<html></html>"  # Primeira chamada (lite) – vazio
    mock_curl.return_value = json.dumps({          # Segunda chamada (API JSON)
        "AbstractText": "Linguagem de programação Python",
        "AbstractSource": "Wikipedia",
        "AbstractURL": "https://pt.wikipedia.org/wiki/Python",
    })

    result = web_tool.search_web(ToolCall(
        name="search_web",
        arguments={"query": "python"},
    ))

    assert result.ok is True
    assert result.data["total"] >= 1
    assert "Python" in result.data["results"][0]["snippet"]


def test_search_web_curl_error(web_tool, mock_post_curl):
    """Falha no curl retorna ToolResult com ok=False."""
    mock_post_curl.side_effect = TimeoutError("curl timeout")

    result = web_tool.search_web(ToolCall(
        name="search_web",
        arguments={"query": "teste"},
    ))

    assert result.ok is False
    assert "timeout" in result.error.lower()


def test_search_web_supports_num_results_alias(web_tool, mock_post_curl):
    """`num_results` no schema também limita a quantidade de resultados."""
    mock_post_curl.return_value = DUCK_HTML_SAMPLE

    result = web_tool.search_web(ToolCall(
        name="search_web",
        arguments={"query": "teste", "num_results": 1},
    ))

    assert result.ok is True
    assert result.data["total"] == 1


def test_search_web_parses_duckduckgo_redirect_links(web_tool, mock_post_curl):
    """Links internos /l/?uddg são convertidos para URL final."""
    mock_post_curl.return_value = (
        "<td class='result-snippet'>Resumo</td>"
        "<a class='result-link' href='//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fpage'>Titulo</a>"
    )

    result = web_tool.search_web(ToolCall(
        name="search_web",
        arguments={"query": "teste"},
    ))

    assert result.ok is True
    assert result.data["total"] == 1
    assert result.data["results"][0]["url"] == "https://example.com/page"


# ---------------------------------------------------------------------------
# fetch_webpage – download de URLs
# ---------------------------------------------------------------------------

HTML_SAMPLE = """\
<html><body>
<h1>Título</h1>
<p>Parágrafo de <b>exemplo</b>.</p>
</body></html>
"""


def test_fetch_webpage_strips_html(web_tool, mock_curl, mock_public_dns):
    """fetch_webpage retorna texto limpo (sem tags HTML)."""
    mock_curl.return_value = HTML_SAMPLE

    result = web_tool.fetch_webpage(ToolCall(
        name="fetch_webpage",
        arguments={"url": "https://exemplo.com"},
    ))

    assert result.ok is True
    assert result.data["total"] == 1
    content = result.data["results"][0]["content"]
    assert "<h1>" not in content
    assert "<b>" not in content
    assert "Título" in content
    assert "exemplo" in content


def test_fetch_webpage_raw_mode(web_tool, mock_curl, mock_public_dns):
    """Com raw=True, retorna HTML puro."""
    mock_curl.return_value = HTML_SAMPLE

    result = web_tool.fetch_webpage(ToolCall(
        name="fetch_webpage",
        arguments={"url": "https://exemplo.com", "raw": True},
    ))

    assert result.ok is True
    content = result.data["results"][0]["content"]
    assert "<h1>Título</h1>" in content


def test_fetch_webpage_empty_url(web_tool, mock_curl):
    """URL vazia retorna erro."""
    result = web_tool.fetch_webpage(ToolCall(
        name="fetch_webpage",
        arguments={"url": ""},
    ))

    assert result.ok is False
    assert "nenhuma" in result.error.lower() or "fornecida" in result.error.lower()
    mock_curl.assert_not_called()


def test_fetch_webpage_resolves_url(web_tool, mock_curl, mock_public_dns):
    """URL sem esquema recebe https:// prefixo."""
    mock_curl.return_value = "conteudo"

    result = web_tool.fetch_webpage(ToolCall(
        name="fetch_webpage",
        arguments={"url": "exemplo.com"},
    ))

    assert result.ok is True
    called_url = mock_curl.call_args[0][0]
    assert called_url.startswith("https://")


def test_fetch_webpage_curl_error(web_tool, mock_curl, mock_public_dns):
    """Falha no curl retorna ToolResult com ok=False."""
    mock_curl.side_effect = TimeoutError("curl timeout")

    result = web_tool.fetch_webpage(ToolCall(
        name="fetch_webpage",
        arguments={"url": "https://exemplo.com"},
    ))

    assert result.ok is False
    assert "timeout" in result.error.lower()


def test_fetch_webpage_timeout_parameter(web_tool, mock_curl, mock_public_dns):
    """Parâmetro timeout é repassado ao curl."""
    mock_curl.return_value = "conteudo"

    result = web_tool.fetch_webpage(ToolCall(
        name="fetch_webpage",
        arguments={"url": "https://exemplo.com", "timeout": 15},
    ))

    assert result.ok is True
    called_timeout = mock_curl.call_args[1].get("timeout", 30)
    assert called_timeout == 15


def test_fetch_webpage_rejects_non_global_resolved_address(web_tool, mock_curl):
    """IP resolvido não global (privado/CGNAT/loopback) bloqueia o fetch."""
    with patch(
        "quimera.runtime.tools.web.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("100.64.0.1", 443))],
    ):
        result = web_tool.fetch_webpage(ToolCall(
            name="fetch_webpage",
            arguments={"url": "https://exemplo.com"},
        ))

    assert result.ok is False
    assert "não público" in result.error
    mock_curl.assert_not_called()


def test_fetch_webpage_fails_closed_on_dns_error(web_tool, mock_curl):
    """Falha de resolução DNS bloqueia o fetch em vez de prosseguir (fail-closed)."""
    with patch(
        "quimera.runtime.tools.web.socket.getaddrinfo",
        side_effect=OSError("dns down"),
    ):
        result = web_tool.fetch_webpage(ToolCall(
            name="fetch_webpage",
            arguments={"url": "https://exemplo.com"},
        ))

    assert result.ok is False
    assert "resolver" in result.error.lower()
    mock_curl.assert_not_called()


def test_fetch_webpage_pins_validated_address(web_tool, mock_curl, mock_public_dns):
    """fetch_webpage fixa o IP validado no curl via --resolve (anti DNS rebinding)."""
    mock_curl.return_value = "conteudo"

    result = web_tool.fetch_webpage(ToolCall(
        name="fetch_webpage",
        arguments={"url": "https://exemplo.com"},
    ))

    assert result.ok is True
    assert mock_curl.call_args[1]["resolve"] == "exemplo.com:443:93.184.216.34"


def test_send_http_request_rejects_url_without_host(web_tool):
    validator = WebToolValidator(web_tool.config)
    with pytest.raises(ToolPolicyError, match="URL http/https válida com host"):
        validator.validate(ToolCall(name="send_http_request", arguments={"url": "https://"}))


def test_send_http_request_rejects_non_global_resolved_address(web_tool):
    with patch(
        "quimera.runtime.tools.web.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("100.64.0.1", 443))],
    ), patch("quimera.runtime.tools.web.subprocess.run") as run:
        result = web_tool.send_http_request(
            ToolCall(name="send_http_request", arguments={"url": "https://example.com"})
        )

    assert result.ok is False
    assert "não público" in (result.error or "")
    run.assert_not_called()


def test_send_http_request_pins_validated_address_with_curl_resolve(web_tool):
    completed = MagicMock(
        stdout="HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nok",
        stderr="",
        returncode=0,
    )
    with patch(
        "quimera.runtime.tools.web.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
    ), patch("quimera.runtime.tools.web.subprocess.run", return_value=completed) as run:
        result = web_tool.send_http_request(
            ToolCall(name="send_http_request", arguments={"url": "https://example.com/api"})
        )

    assert result.ok is True
    args = run.call_args.args[0]
    resolve_index = args.index("--resolve")
    assert args[resolve_index + 1] == "example.com:443:93.184.216.34"
    assert result.exit_code == 200
    assert result.content == "ok"


# ---------------------------------------------------------------------------
# _resolve_url
# ---------------------------------------------------------------------------

def test_resolve_url_adds_https(web_tool):
    """URL sem esquema ganha https:// prefixo."""
    assert web_tool._resolve_url("exemplo.com") == "https://exemplo.com"


def test_resolve_url_preserves_scheme(web_tool):
    """URL com http:// é mantida."""
    assert web_tool._resolve_url("http://exemplo.com") == "http://exemplo.com"


def test_resolve_url_preserves_https(web_tool):
    """URL com https:// é mantida."""
    assert web_tool._resolve_url("https://exemplo.com") == "https://exemplo.com"


def test_resolve_url_rejects_empty(web_tool):
    """URL vazia levanta ValueError."""
    with pytest.raises(ValueError, match="vazia"):
        web_tool._resolve_url("")
    with pytest.raises(ValueError):
        web_tool._resolve_url("   ")


# ---------------------------------------------------------------------------
# _strip_html
# ---------------------------------------------------------------------------

def test_strip_html_removes_scripts(web_tool):
    """Tags <script> são removidas."""
    html = "<script>alert('xss')</script><p>texto</p>"
    assert "alert" not in web_tool._strip_html(html)
    assert "texto" in web_tool._strip_html(html)


def test_strip_html_removes_styles(web_tool):
    """Tags <style> são removidas."""
    html = "<style>body{color:red}</style><p>texto</p>"
    assert "color" not in web_tool._strip_html(html)
    assert "texto" in web_tool._strip_html(html)


def test_strip_html_preserves_text(web_tool):
    """Texto entre tags é preservado."""
    html = "<div><p>Hello <b>World</b></p></div>"
    result = web_tool._strip_html(html)
    assert "Hello World" in result
