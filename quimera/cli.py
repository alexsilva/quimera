"""Componentes de `quimera.cli`."""
import argparse
import contextlib
import functools
import importlib.util
import json
import locale
import logging
import math
import os
import sys
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from .connection_configurator import ConnectionConfigurator
from .domain.task_states import Visibility
from . import profiles as _profiles
from .profiles.base import (
    CliConnection,
    OpenAIConnection,
    _connection_from_dict,
    format_connection_label,
    is_valid_agent_name,
    load_connections,
    register_connection_profile,
    set_connection,
)
from . import themes as _themes
from .app.core import QuimeraApp
from .ui.textual import TextualUiBridge, run_textual_quimera_app
from .app.headless import HeadlessResult, run_headless_prompt
from .app.simple_input_gate import SimpleInputGate
from .app.unattended_input_gate import UnattendedInputGate
from .runtime.mcp import start_embedded_mcp
from .runtime.mcp.client import (
    connect_mcp_clients_in_background,
    start_mcp_clients,
)
from .runtime.mcp.settings import (
    MCPConnectionStore,
    MCPHttpSettingsStore,
    validate_http_settings,
)
from .config import (
    ConfigManager,
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_MAX_AGENT_EXECUTION_HOURS,
    parse_max_agent_execution_hours,
)
from .storage import HEADLESS_SESSION
from .workspace import Workspace
from .prompt_templates import PromptText
from .version import __version__

from .ui import PlainTextRenderer
from .agents import AgentClient

DriverRepl = None


_REQUIRED_RUNTIME_DEPENDENCIES = {
    "openai": "openai",
    "rich": "rich",
    "textual": "textual",
}

_logger = logging.getLogger(__name__)


def _ensure_required_runtime_dependencies() -> None:
    """Falha cedo quando dependências obrigatórias da instalação base estão ausentes."""
    missing = [
        package
        for package, module_name in _REQUIRED_RUNTIME_DEPENDENCIES.items()
        if importlib.util.find_spec(module_name) is None
    ]
    if missing:
        names = ", ".join(f"'{name}'" for name in missing)
        plural = "s" if len(missing) > 1 else ""
        raise SystemExit(
            f"Instalação incompleta: dependência{plural} obrigatória{plural} {names} não encontrada{plural}. "
            "Reinstale o projeto com: pip install -e ."
        )


def _test_profile_names() -> tuple[str, ...]:
    return tuple(getattr(_profiles, "TEST_PROFILE_NAMES", ()))


def _available_agent_names(test_mode: bool = False) -> list[str]:
    if test_mode and hasattr(_profiles, "enable_test_profiles"):
        _profiles.enable_test_profiles()
    test_names = set(_test_profile_names())
    if test_mode:
        names = _profiles.all_names()
        return [name for name in names if name in test_names]
    return [name for name in load_connections().keys() if name not in test_names]


def _test_mode_uses_fake_openai(agents: list[str] | tuple[str, ...] | None) -> bool:
    selected = {str(agent).strip().lower() for agent in (agents or [])}
    return bool(selected & {"fake-openai", "fake-cli-delegate", "fake-openai-mcp-cli"})


def _start_test_fake_openai_backend() -> object:
    """Sobe backend OpenAI-compatible fake local e aplica override não persistente."""
    import threading
    from http.server import ThreadingHTTPServer

    from .devtools.fake_agents import DEFAULT_HOST, DEFAULT_MODEL, FakeOpenAIHandler

    httpd = ThreadingHTTPServer((DEFAULT_HOST, 0), FakeOpenAIHandler)
    httpd.model = DEFAULT_MODEL  # type: ignore[attr-defined]
    httpd.quiet = True  # type: ignore[attr-defined]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="quimera-fake-openai")
    thread.start()
    try:
        host, port = httpd.server_address[:2]
        host_text = host.decode() if isinstance(host, bytes) else str(host)
        base_url = f"http://{host_text}:{port}/v1"
        set_connection(
            "fake-openai",
            OpenAIConnection(
                model=DEFAULT_MODEL,
                base_url=base_url,
                api_key_env="QUIMERA_FAKE_API_KEY",
                provider="openai_compat",
                supports_native_tools=True,
            ),
            persist=False,
        )
    except Exception:
        _stop_test_fake_openai_backend(httpd)
        raise
    return httpd


def _stop_test_fake_openai_backend(httpd: object | None) -> None:
    if httpd is None:
        return
    shutdown = getattr(httpd, "shutdown", None)
    if callable(shutdown):
        shutdown()
    server_close = getattr(httpd, "server_close", None)
    if callable(server_close):
        server_close()


def _is_tty() -> bool:
    """Retorna True quando stdin é um terminal interativo."""
    isatty_callable = getattr(sys.stdin, "isatty", None)
    return bool(callable(isatty_callable) and isatty_callable())


def _run_app_ui(app, bridge: TextualUiBridge | None) -> None:
    """Executa a UI principal do Quimera.

    Com TTY, a TUI Textual é dona do terminal e drena o renderer pela
    ``bridge``. Sem TTY (stdin em pipe) não há app Textual para drenar nada:
    o app roda o loop de chat direto, com o :class:`PlainTextRenderer`
    escrevendo em stdout.
    """
    if bridge is None:
        app.run()
        return
    run_textual_quimera_app(app, bridge)


def _expand_patterns(agents: list[str], available: list[str]) -> list[str]:
    """Executa expand patterns."""
    result = []
    seen = set()
    for raw_a in agents:
        a = raw_a.strip().lower()
        if "*" in a:
            prefix = a.replace("*", "")
            matches = [n for n in available if n.startswith(prefix)]
            for n in matches:
                if n not in seen:
                    seen.add(n)
                    result.append(n)
        else:
            if a not in seen:
                seen.add(a)
                result.append(a)
    return result


def _read_input(prompt_text: str) -> str:
    """Lê entrada interativa usando input() padrão."""
    return input(prompt_text).strip()


def _prompt_text(label: str, default: str | None = None) -> str:
    """Lê um valor interativo com default opcional."""
    suffix = f" [{default}]" if default not in {None, ""} else ""
    value = _read_input(f"{label}{suffix}: ")
    if value:
        return value
    return default or ""


def _prompt_bool(label: str, default: bool = False) -> bool:
    """Lê um booleano interativo."""
    default_label = "s" if default else "n"
    while True:
        raw = _read_input(f"{label} [s/n] [{default_label}]: ").lower()
        if not raw:
            return default
        if raw in {"s", "sim", "y", "yes"}:
            return True
        if raw in {"n", "nao", "não", "no"}:
            return False
        print("Valor inválido. Use 's' ou 'n'.")


def _configure_connection_interactively(profile, driver_hint: str | None = None):
    """Coleta configuração de conexão de forma interativa."""
    configurator = ConnectionConfigurator(_prompt_text, _prompt_bool, print)
    try:
        return configurator.configure(profile, driver_hint=driver_hint)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


def _parse_extra_body_arg(raw: str | None) -> dict | None:
    """Converte --extra-body de string JSON para dict, com mensagem de erro."""
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"--extra-body: JSON inválido: {exc}") from exc


def _parse_max_execution_hours_arg(raw: str) -> int | float:
    """argparse type para --max-execution-hours/--set-max-execution-hours."""
    try:
        return parse_max_agent_execution_hours(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _build_connection_from_args(profile, args):
    """Monta conexão a partir das flags; se estiver incompleta, cai no modo interativo."""
    profile_name = getattr(args, "profile", None)
    if profile_name and args.model:
        profile = _profiles.get(profile_name.strip().lower())
        if profile is None:
            raise SystemExit(f"Perfil de execução '{profile_name}' não encontrado.")
        try:
            return profile.configure_with_model(args.model)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    if args.driver is None:
        return _configure_connection_interactively(profile)
    if args.driver == "cli":
        if args.cmd:
            output_resolver = getattr(profile, "effective_output_format", None)
            output_format = output_resolver() if callable(output_resolver) else getattr(profile, "output_format", None)
            return CliConnection(
                cmd=list(args.cmd),
                prompt_as_arg=False,
                output_format=output_format,
            )
        return _configure_connection_interactively(profile, driver_hint="cli")
    if args.model:
        extra_body = _parse_extra_body_arg(getattr(args, "extra_body", None))
        return OpenAIConnection(
            model=args.model,
            base_url=args.base_url or profile.effective_base_url() or "https://api.openai.com/v1",
            api_key_env=args.api_key_env or profile.effective_api_key_env() or "OPENAI_API_KEY",
            provider=profile.effective_driver() if profile.effective_driver() != "cli" else "openai_compat",
            supports_native_tools=profile.supports_tools,
            extra_body=extra_body,
        )
    return _configure_connection_interactively(profile, driver_hint="openai")


def _reconfigure_stdin_encoding() -> None:
    """Alinha a codificação do stdin ao dispositivo, substituindo bytes inválidos."""
    if hasattr(sys.stdin, "reconfigure"):
        try:
            stdin_encoding = None
            if hasattr(sys.stdin, "fileno"):
                stdin_encoding = os.device_encoding(sys.stdin.fileno())
            stdin_encoding = stdin_encoding or sys.stdin.encoding or locale.getpreferredencoding(False) or "utf-8"
            sys.stdin.reconfigure(encoding=stdin_encoding, errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _build_parser() -> argparse.ArgumentParser:
    """Monta o parser de argumentos do comando ``quimera``."""
    parser = argparse.ArgumentParser(prog="quimera", allow_abbrev=False)
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument("--name", metavar="NOME", nargs="+", default=None)
    parser.add_argument("--whoami", action="store_true")
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Ativa métricas e auditoria de renderização em data/logs/render/",
    )
    parser.add_argument("--history-window", type=int, default=None)
    parser.add_argument("--visibility", choices=[v.value for v in Visibility], default=None,
                        help="Nível de visibilidade da execução do agente: quiet (tools e erros), "
                             "summary (início+fim), full (stdout+stderr completos). "
                             "Padrão: valor salvo na config (summary).")
    parser.add_argument(
        "--agents",
        metavar="AGENTE",
        nargs="+",
        default=None,
        help="Lista de agentes (ex: --agents claude gemini). O primeiro é o agente padrão. "
             "Padrão: seleção salva na config, ou todos.",
    )
    parser.add_argument("--threads", type=int, default=None,
                        help="Máximo de agentes processados em paralelo por rodada. "
                             "Padrão: valor salvo na config (1).")
    parser.add_argument(
        "--idle-timeout",
        dest="idle_timeout",
        type=int,
        default=None,
        help=(
            "Idle timeout em segundos (sem stdout do agente). "
            f"Padrão: valor salvo via --set-idle-timeout ou {DEFAULT_IDLE_TIMEOUT_SECONDS}."
        ),
    )
    parser.add_argument(
        "--set-idle-timeout",
        dest="set_idle_timeout",
        type=int,
        metavar="SEGUNDOS",
        default=None,
        help="Persiste o idle timeout padrão (em segundos) na config e encerra.",
    )
    parser.add_argument(
        "--max-execution-hours",
        dest="max_execution_hours",
        type=_parse_max_execution_hours_arg,
        default=None,
        metavar="HORAS",
        help=(
            "Tempo máximo de execução do agente nesta sessão, em horas (aceita vírgula ou ponto). "
            f"Padrão: valor salvo via --set-max-execution-hours ou {DEFAULT_MAX_AGENT_EXECUTION_HOURS}."
        ),
    )
    parser.add_argument(
        "--set-max-execution-hours",
        dest="set_max_execution_hours",
        type=_parse_max_execution_hours_arg,
        default=None,
        metavar="HORAS",
        help=(
            "Persiste o tempo máximo de execução do agente em horas (aceita vírgula ou ponto) "
            "na config e encerra."
        ),
    )
    parser.add_argument("--test", action="store_true",
                        help="Ativa modo de teste: somente profiles fake entram na rodada")
    parser.add_argument("--interactive-test", action="store_true",
                        help="Modo de teste interativo para testes automatizados")
    parser.add_argument("test_agent", nargs="?", default=None,
                        help="Agente para modo de teste (usado com --interactive-test)")
    parser.add_argument("--test-prompt", dest="test_prompt", nargs=argparse.REMAINDER, default=None,
                        help="Prompt para modo de teste")
    parser.add_argument(
        "--theme",
        metavar="TEMA",
        default=None,
        choices=_themes.names(),
        help=f"Tema de exibição para esta sessão. Disponíveis: {', '.join(_themes.names())}",
    )
    parser.add_argument(
        "--set-theme",
        dest="set_theme",
        metavar="TEMA",
        default=None,
        choices=_themes.names(),
        help="Define o tema padrão persistente e encerra.",
    )
    parser.add_argument(
        "--set-history-window",
        type=int,
        metavar="N",
        default=None,
        help="Persiste o history_window na config e encerra.",
    )
    parser.add_argument("--driver-repl", dest="driver_repl", metavar="PERFIL",
                        default=None,
                        help="Inicia REPL interativo para testar um profile openai_compat (ex: ollama-qwen)")
    parser.add_argument("--working-dir", dest="working_dir", metavar="DIR", default=None,
                        help="Diretório de trabalho para o REPL (padrão: cwd)")
    parser.add_argument(
        "--prompt",
        dest="repl_prompt",
        metavar="TEXTO",
        default=None,
        help=(
            "Execução única, sem interface: envia TEXTO aos agentes de --agents (ou à seleção "
            "salva), em ordem de fallback, e imprime só a resposta final. '-' lê o prompt da "
            "entrada padrão. Com --driver-repl, é o prompt one-shot do REPL."
        ),
    )
    parser.add_argument(
        "--output",
        dest="output",
        choices=["text", "json"],
        default=None,
        help=(
            "Formato da saída de --prompt: text (padrão, só a resposta) ou json "
            "({ok, agent, response, attempts, session_id, error, exit_code})."
        ),
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=float,
        metavar="SEGUNDOS",
        default=None,
        help=(
            "Tempo máximo do turno de --prompt, somando todas as tentativas (código de saída "
            "124); não conta a inicialização nem o encerramento."
        ),
    )
    parser.add_argument(
        "--approve",
        dest="approve",
        choices=["deny", "auto"],
        default=None,
        help=(
            "Aprovações de tools em --prompt, sem humano para responder: deny (padrão) nega, "
            "auto aprova tudo o que pedir aprovação (shell, escrita, remoção, rede), dentro "
            "da política do workspace. ask_user sempre falha na hora."
        ),
    )
    parser.add_argument("--connect", dest="connect", metavar="AGENTE", default=None,
                        help="Configura interativamente a conexão de um agente e persiste no base_dir")
    parser.add_argument("--profile", dest="profile", metavar="PERFIL", default=None,
                        help="Perfil de execução para herdar cmd/output_format (ex: opencode)")
    parser.add_argument("--driver", dest="driver", choices=["cli", "openai"], default=None,
                        help="Driver de conexão (cli ou openai)")
    parser.add_argument("--cmd", dest="cmd", metavar="CMD", nargs=argparse.REMAINDER, default=None,
                        help="Comando CLI (para driver=cli)")
    parser.add_argument("--model", dest="model", metavar="MODELO", default=None,
                        help="Modelo (para driver=openai ou profile CLI com suporte a modelo)")
    parser.add_argument("--base-url", dest="base_url", metavar="URL", default=None,
                        help="Base URL (para driver=openai)")
    parser.add_argument("--api-key-env", dest="api_key_env", metavar="VAR", default=None,
                        help="Variável de ambiente com API key (para driver=openai)")
    parser.add_argument("--extra-body", dest="extra_body", metavar="JSON", default=None,
                        help="JSON com parâmetros extras para o corpo da requisição (ex: '{\"thinking\":{\"type\":\"disabled\"}}')")
    parser.add_argument("--list-connections", dest="list_connections", action="store_true",
                        help="Lista conexões persistidas")
    parser.add_argument(
        "--no-mcp",
        dest="no_mcp",
        action="store_true",
        default=False,
        help="Desativa o servidor MCP (por padrão ele é iniciado automaticamente).",
    )
    parser.add_argument(
        "--mcp-socket",
        dest="mcp_socket",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Ativa MCP via socket Unix (padrão) e opcionalmente define o path do socket.",
    )
    parser.add_argument(
        "--mcp",
        dest="mcp_socket",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--mcp-http",
        dest="mcp_http",
        action="store_true",
        default=False,
        help=(
            "Habilita MCP HTTP externo adicional em /mcp só nesta sessão; agentes locais continuam "
            "usando o socket Unix interno. Para subir sempre com o workspace, ative no MCP Hub (F9)."
        ),
    )
    parser.add_argument(
        "--mcp-port",
        dest="mcp_port",
        type=int,
        default=None,
        help=(
            "Porta do servidor MCP HTTP externo nesta sessão (padrão: 9090, ou o valor "
            "configurado no MCP Hub)."
        ),
    )
    parser.add_argument(
        "--mcp-host",
        dest="mcp_host",
        default=None,
        help="Host do servidor MCP HTTP externo (padrão: 127.0.0.1).",
    )
    parser.add_argument(
        "--mcp-http-allow-tools",
        dest="mcp_http_allow_tools",
        default=None,
        metavar="read-local|read|agent|all|CSV",
        help="Allowlist de tools para MCP HTTP externo: read-local (sem rede), read (padrão), agent, all ou lista CSV de nomes.",
    )
    parser.add_argument(
        "--mcp-oauth-issuer",
        dest="mcp_oauth_issuer",
        default=None,
        metavar="URL",
        help="URL pública do issuer OAuth; obrigatória atrás de proxy/túnel (ex: https://x.ngrok.app).",
    )
    parser.add_argument(
        "--mcp-oauth-client",
        dest="mcp_oauth_clients",
        action="append",
        default=None,
        metavar="ID[:SECRET]",
        help=(
            "Registra um client OAuth estático. Com SECRET o client também aceita "
            "client_credentials (token rotativo máquina-a-máquina). Pode ser repetido."
        ),
    )
    parser.add_argument(
        "--mcp-oauth-redirect-uri",
        dest="mcp_oauth_redirect_uris",
        action="append",
        default=None,
        metavar="URI",
        help="Redirect URI permitido aos clients estáticos de --mcp-oauth-client. Pode ser repetido.",
    )
    parser.add_argument(
        "--mcp-oauth-passcode-env",
        dest="mcp_oauth_passcode_env",
        default="QUIMERA_MCP_OAUTH_PASSCODE",
        metavar="VAR",
        help=(
            "Variável de ambiente com o código exigido na tela de consentimento "
            "(padrão: QUIMERA_MCP_OAUTH_PASSCODE). Ausente ⇒ consentimento sem código."
        ),
    )
    parser.add_argument(
        "--mcp-oauth-auto-approve",
        dest="mcp_oauth_auto_approve",
        action="store_true",
        default=False,
        help="Dispensa a tela de consentimento OAuth (apenas para desenvolvimento local).",
    )
    parser.add_argument(
        "--mcp-oauth-no-register",
        dest="mcp_oauth_allow_register",
        action="store_false",
        default=True,
        help="Desabilita o registro dinâmico de clients (RFC 7591); exige --mcp-oauth-client.",
    )
    parser.add_argument(
        "--mcp-oauth-store",
        dest="mcp_oauth_store",
        default=None,
        metavar="PATH",
        help="Arquivo JSON de estado OAuth (padrão: <base_dir>/state/mcp-server.json — global do app).",
    )
    parser.add_argument(
        "--mcp-client",
        dest="mcp_clients",
        action="append",
        default=None,
        metavar="nome=transporte:endpoint",
        help=(
            "Conecta a servidor MCP externo e expõe suas tools como ferramentas "
            "internas com prefixo <nome>_. Para servidores OAuth remotos use o "
            "atalho remote: 'atlassian=remote:https://mcp.atlassian.com/v1/sse' "
            "(expande para npx -y mcp-remote). Também aceita "
            "wiki=http://localhost:3100/mcp. Pode ser repetido."
        ),
    )
    parser.add_argument(
        "--mcp-client-env",
        dest="mcp_client_env",
        action="append",
        default=None,
        metavar="nome=KEY=val,KEY2=val2",
        help=(
            "Variáveis de ambiente para uma conexão MCP client. "
            "Ex: jira=JIRA_HOST=https://x.atlassian.net,JIRA_EMAIL=user@x.com,"
            "JIRA_API_TOKEN=abc123. Pode ser repetido por conexão."
        ),
    )
    return parser


def _parse_args(parser: argparse.ArgumentParser) -> argparse.Namespace:
    """Faz o parse dos argumentos e as validações que dependem de mais de um deles."""
    args, unknown = parser.parse_known_args()

    if "--spy" in unknown:
        parser.error("--spy foi removido; use --visibility quiet|summary|full")
    if unknown:
        parser.error(f"argumentos não reconhecidos: {' '.join(unknown)}")
    if args.test_agent is not None and not args.interactive_test:
        parser.error(f"argumento não reconhecido: {args.test_agent}")

    if args.history_window is not None and args.history_window <= 0:
        parser.error("--history-window deve ser maior que zero")
    _validate_headless_args(parser, args)
    return args


_SETTING_COMMAND_FLAGS = (
    ("name", "--name"),
    ("whoami", "--whoami"),
    ("set_theme", "--set-theme"),
    ("set_history_window", "--set-history-window"),
    ("set_idle_timeout", "--set-idle-timeout"),
    ("set_max_execution_hours", "--set-max-execution-hours"),
    ("connect", "--connect"),
    ("list_connections", "--list-connections"),
)


def _validate_headless_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Rejeita combinações em que ``--prompt`` e companhia seriam ignorados."""
    headless_only = [
        flag
        for flag, value in (
            ("--output", args.output),
            ("--timeout", args.timeout),
            ("--approve", args.approve),
        )
        if value is not None
    ]
    if args.repl_prompt is None:
        if headless_only:
            parser.error(f"{', '.join(headless_only)} exige --prompt")
        return
    if args.driver_repl:
        if headless_only:
            parser.error(f"{', '.join(headless_only)} não vale com --driver-repl")
        return
    if args.interactive_test:
        parser.error("--prompt não combina com --interactive-test; use --test-prompt")
    for attr, flag in _SETTING_COMMAND_FLAGS:
        value = getattr(args, attr, None)
        if value not in (None, False):
            parser.error(f"--prompt não combina com {flag}")
    if args.timeout is not None and not (
        math.isfinite(args.timeout) and 0 < args.timeout <= threading.TIMEOUT_MAX
    ):
        parser.error("--timeout deve ser um número de segundos maior que zero")


def _list_connections() -> None:
    """Imprime as conexões persistidas (``--list-connections``)."""
    conns = load_connections()
    if not conns:
        print("Nenhuma conexão persistida.")
    else:
        for name, data in conns.items():
            print(f"{name}: {format_connection_label(_connection_from_dict(data))}")


def _connect_agent(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Registra e configura a conexão de um agente (``--connect``)."""
    agent_name = args.connect.strip().lower()
    if agent_name in _test_profile_names():
        parser.error(f"Profile de teste '{agent_name}' não aceita --connect persistente; use --test com configuração local do processo")
    profile = _profiles.get(agent_name)
    if profile is not None and not getattr(profile, "dynamic", False):
        parser.error(
            f"'{agent_name}' é um perfil de execução; escolha um nome de conexão e use --profile {agent_name}."
        )
    if profile is None:
        if not is_valid_agent_name(agent_name):
            parser.error(f"Nome de agente inválido em --connect: {agent_name}")
        profile_name = getattr(args, "profile", None)
        profile_metadata = None
        if profile_name:
            profile = _profiles.get(profile_name.strip().lower())
            if profile is None:
                parser.error(f"Perfil de execução '{profile_name}' não encontrado em --profile.")
            profile_metadata = {"profile": profile.name}
        profile = register_connection_profile(agent_name, metadata=profile_metadata)
        print(f"Conexão registrada: {agent_name}")
    else:
        # Profile já existe — atualiza referência de base se --profile foi fornecido
        profile_name = getattr(args, "profile", None)
        if profile_name:
            execution_profile = _profiles.get(profile_name.strip().lower())
            if execution_profile is None:
                parser.error(f"Perfil de execução '{profile_name}' não encontrado em --profile.")
            profile = register_connection_profile(agent_name, metadata={"profile": execution_profile.name})

    print(f"Configurando conexão para {agent_name}")
    print(f"Built-in atual: {format_connection_label(profile.effective_connection())}")
    connection = _build_connection_from_args(profile, args)
    set_connection(agent_name, connection, persist=True)
    print(f"Conexão salva em base_dir para {agent_name}: {format_connection_label(connection)}")


def _run_driver_repl(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Sobe o REPL de um profile openai_compat (``--driver-repl``)."""
    _ensure_required_runtime_dependencies()
    global DriverRepl  # noqa: PLW0603 - import tardio no nome do módulo, que os testes substituem
    if DriverRepl is None:
        from .runtime.drivers.repl import DriverRepl as _DriverRepl

        DriverRepl = _DriverRepl

    if args.driver_repl in _test_profile_names() and not args.test:
        parser.error(f"Profile de teste '{args.driver_repl}' exige --test")
    fake_openai_backend = None
    if args.test and args.driver_repl == "fake-openai":
        fake_openai_backend = _start_test_fake_openai_backend()
    working_dir = Path(args.working_dir).resolve() if args.working_dir else None
    try:
        repl = DriverRepl(
            args.driver_repl,
            working_dir=working_dir,
            get_profile=_profiles.get,
            all_profiles=_profiles.all_profiles,
            input_gate=SimpleInputGate(),
        )
        repl.run(one_shot_prompt=args.repl_prompt)
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from exc
    finally:
        _stop_test_fake_openai_backend(fake_openai_backend)


def _select_agents(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    config: ConfigManager,
    agents_available: list[str],
) -> list[str]:
    """Resolve a lista de agentes da sessão: ``--agents`` ou a seleção persistida.

    Sem nenhum dos dois, a sessão interativa abre com todos os agentes; a
    execução única (``--prompt``) exige uma escolha explícita.
    """
    if args.agents is not None:
        agents = _expand_patterns(args.agents, agents_available)
        agents_unknown = [a for a in agents if a not in agents_available]
        if agents_unknown:
            parser.error(
                f"Agente(s) desconhecido(s): {', '.join(agents_unknown)}. Disponíveis: {', '.join(agents_available)}")
    else:
        # Sem --agents explícito, restaura a seleção persistida; nomes que
        # deixaram de existir são ignorados em vez de derrubar a sessão.
        saved_agents = config.selected_agents
        agents = [a for a in (saved_agents or []) if a in agents_available]
        if not agents:
            if args.repl_prompt is not None:
                parser.error("--prompt exige --agents (ou uma seleção de agentes salva)")
            agents = _expand_patterns(["*"], agents_available)
    if not agents and args.repl_prompt is not None:
        parser.error("--prompt exige ao menos um agente em --agents")
    return agents


def _apply_setting_command(
    parser: argparse.ArgumentParser, args: argparse.Namespace, config: ConfigManager
) -> bool:
    """Executa ``--name``, ``--whoami`` e os ``--set-*`` persistentes.

    Retorna True quando um deles foi executado: persiste, imprime a
    confirmação e encerra, sem iniciar a sessão (nem modo headless).
    """
    if args.name is not None:
        config.set_user_name(" ".join(args.name).strip())
        print(f"Nome configurado: {config.user_name}")
        return True

    if args.whoami:
        print(config.user_name)
        return True

    if args.set_theme is not None:
        config.set_theme(args.set_theme)
        t = _themes.get(args.set_theme)
        print(f"Tema padrão definido: {t.name} — {t.description}")
        return True

    if args.set_history_window is not None:
        if args.set_history_window <= 0:
            parser.error("--set-history-window deve ser maior que zero")
        config.set_history_window(args.set_history_window)
        print(f"History window definida: {args.set_history_window}")
        return True

    if args.set_idle_timeout is not None:
        if args.set_idle_timeout <= 0:
            parser.error("--set-idle-timeout deve ser maior que zero")
        config.set_idle_timeout_seconds(args.set_idle_timeout)
        print(f"Idle timeout padrão definido: {args.set_idle_timeout}s")
        return True

    if args.set_max_execution_hours is not None:
        # Validação já foi feita pelo argparse type, mas mantemos defesa.
        try:
            hours = parse_max_agent_execution_hours(args.set_max_execution_hours)
        except ValueError as exc:
            parser.error(str(exc))
        config.set_max_agent_execution_hours(hours)
        print(f"Tempo máximo de execução definido: {hours:g}h")
        return True
    return False


def _run_interactive_test(renderer, workspace: Workspace, args: argparse.Namespace, agents: list[str]) -> None:
    """Executa uma chamada única ao agente e imprime o resultado (``--interactive-test``)."""
    default_agent = agents[0] if args.agents is not None and agents else "claude"
    default_prompt = "Use uma ferramenta de shell para executar o comando `pwd` e me diga o diretório atual. Se a ferramenta pedir aprovação, mostre o prompt normalmente."

    if args.test_agent:
        agent_name = args.test_agent
    else:
        agent_name = default_agent

    if args.test_prompt:
        prompt = PromptText(" ".join(args.test_prompt), strict=False)
    else:
        prompt = PromptText(default_prompt, strict=False)

    client = AgentClient(renderer, workspace=workspace)
    try:
        result = client.call(agent_name, prompt)
    finally:
        client.close()

    renderer.show_system(prompt)
    renderer.show_plain("\n--- RESULTADO LIMPO ---\n")
    renderer.show_plain(result)


def _resolve_mcp_http_settings(
    parser: argparse.ArgumentParser, args: argparse.Namespace, workspace: Workspace
):
    """Configuração do MCP HTTP externo: persistida, com as flags da sessão por cima."""
    # Flags explícitas do HTTP valem só para esta sessão, por cima do que
    # está persistido (global ← workspace). Persistir é papel do MCP Hub:
    # uma flag gravada reapareceria em partidas sem flag e disputaria a
    # porta com outro workspace que também a tivesse herdado.
    explicit_http = {
        "enabled": True if args.mcp_http else None,
        "host": args.mcp_host,
        "port": args.mcp_port,
        "allow_tools": args.mcp_http_allow_tools,
    }
    explicit_http = {key: value for key, value in explicit_http.items() if value is not None}
    try:
        explicit_http = validate_http_settings(**explicit_http)
    except ValueError as exc:
        parser.error(str(exc))
    return replace(MCPHttpSettingsStore.from_workspace(workspace).load(), **explicit_http)


def _start_session_mcp(app, workspace: Workspace, args: argparse.Namespace, mcp_http_settings) -> None:
    """Sobe o servidor MCP embutido da sessão (socket e, se ativo, HTTP externo)."""
    start_embedded_mcp(
        app,
        workspace,
        app.session_paths,
        enabled=not args.no_mcp,
        transport="socket",
        socket_path=args.mcp_socket,
        http_host=mcp_http_settings.host,
        http_port=mcp_http_settings.port,
        http_allowed_tools=mcp_http_settings.allow_tools,
        external_http_enabled=mcp_http_settings.enabled,
        oauth_options=dict(
            issuer=args.mcp_oauth_issuer,
            client_specs=args.mcp_oauth_clients,
            redirect_uris=args.mcp_oauth_redirect_uris,
            passcode_env=args.mcp_oauth_passcode_env,
            auto_approve=args.mcp_oauth_auto_approve or None,
            allow_dynamic_registration=None if args.mcp_oauth_allow_register else False,
            store_path=args.mcp_oauth_store,
        ),
    )


def _read_headless_prompt(parser: argparse.ArgumentParser, raw: str) -> str:
    """Texto de ``--prompt``; ``-`` lê a entrada padrão inteira."""
    text = sys.stdin.read() if raw == "-" else raw
    if not text.strip():
        parser.error("--prompt vazio")
    return text.strip()


def _write_headless_result(result: HeadlessResult, output: str, stdout, stderr) -> None:
    """Só a resposta (ou o JSON) vai para ``stdout``; falhas em texto vão para ``stderr``."""
    if output == "json":
        stdout.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")
        stdout.flush()
        return
    if result.ok and result.response is not None:
        stdout.write(result.response if result.response.endswith("\n") else result.response + "\n")
        stdout.flush()
        return
    lines = [f"quimera: {result.error or 'falha'}"]
    lines.extend(
        f"  {attempt.agent}: {attempt.error}" for attempt in result.attempts if not attempt.ok
    )
    stderr.write("\n".join(lines) + "\n")
    stderr.flush()


def _run_headless(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    cwd: Path,
    workspace: Workspace,
    config: ConfigManager,
    agents: list[str],
) -> int:
    """Executa ``--prompt`` sem interface e devolve o código de saída.

    stdout recebe só a resposta final ou o JSON. O renderer é mudo
    (``quiet``: progresso e avisos só no audit de ``--debug``) e prints de
    terceiros vão para stderr; as falhas dos candidatos chegam pelo resultado
    (``attempts``) e, sem resposta, pelo resumo de erro em stderr.
    """
    _ensure_required_runtime_dependencies()
    prompt = _read_headless_prompt(parser, args.repl_prompt)
    real_stdout = sys.stdout
    visibility = Visibility(args.visibility) if args.visibility else Visibility(config.visibility)
    fake_openai_backend = None
    if args.test and _test_mode_uses_fake_openai(agents):
        fake_openai_backend = _start_test_fake_openai_backend()
    try:
        with contextlib.redirect_stdout(sys.stderr):
            mcp_client_runtime = start_mcp_clients(
                cli_specs=args.mcp_clients,
                cli_env_specs=args.mcp_client_env,
                store=MCPConnectionStore.from_workspace(workspace),
                workspace=workspace,
            )
            # Só o socket interno é da execução; o HTTP externo persistido é
            # da sessão interativa do workspace e disputaria a porta com ela.
            mcp_http_settings = replace(
                _resolve_mcp_http_settings(parser, args, workspace),
                enabled=bool(args.mcp_http),
            )
            app = QuimeraApp(
                cwd,
                debug=args.debug,
                history_window=args.history_window,
                agents=agents,
                threads=args.threads if args.threads is not None else config.threads,
                idle_timeout_seconds=args.idle_timeout,
                max_execution_hours=args.max_execution_hours,
                workspace=workspace,
                visibility=visibility,
                theme=args.theme,
                renderer_override=PlainTextRenderer(stream=sys.stderr, quiet=True),
                input_gate_factory=functools.partial(
                    UnattendedInputGate, approval=args.approve or "deny"
                ),
                session_mode=HEADLESS_SESSION,
            )
            connect_mcp_clients_in_background(
                mcp_client_runtime,
                executor=app.tool_executor,
                workspace=workspace,
            )
            try:
                _start_session_mcp(app, workspace, args, mcp_http_settings)
            except BaseException:
                app.close(interrupted=True, summarize_session=False)
                raise
            result = run_headless_prompt(app, prompt, agents, timeout=args.timeout)
    finally:
        _stop_test_fake_openai_backend(fake_openai_backend)
    _write_headless_result(result, args.output or "text", real_stdout, sys.stderr)
    return result.exit_code


def _run_session(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    cwd: Path,
    workspace: Workspace,
    config: ConfigManager,
    agents: list[str],
) -> None:
    """Sobe a sessão: MCP clients, app, servidor MCP embutido e a interface."""
    _ensure_required_runtime_dependencies()

    visibility = Visibility(args.visibility) if args.visibility else Visibility(config.visibility)
    fake_openai_backend = None
    if args.test and _test_mode_uses_fake_openai(agents):
        fake_openai_backend = _start_test_fake_openai_backend()
    try:
        # Só prepara o bridge (estado "pending" por conexão); os handshakes
        # rodam em background depois que o app existe, sem travar o boot.
        mcp_client_runtime = start_mcp_clients(
            cli_specs=args.mcp_clients,
            cli_env_specs=args.mcp_client_env,
            store=MCPConnectionStore.from_workspace(workspace),
            workspace=workspace,
        )
        mcp_http_settings = _resolve_mcp_http_settings(parser, args, workspace)

        # Sem TTY o renderer Textual só enfileiraria eventos que ninguém
        # drena (não há app Textual de pé): o modo pipe usa o renderer de
        # texto puro e lê o prompt por input(). O --interactive-test é
        # automação: mesmo renderer, sem TUI.
        use_textual = _is_tty() and not args.interactive_test
        textual_bridge = TextualUiBridge() if use_textual else None
        input_gate_factory: Callable[..., Any]
        if textual_bridge is not None:
            renderer = textual_bridge.create_renderer()
            input_gate_factory = textual_bridge.create_input_gate
        else:
            renderer = PlainTextRenderer()
            input_gate_factory = SimpleInputGate
        app = QuimeraApp(cwd,
                         debug=args.debug,
                         history_window=args.history_window,
                         agents=agents,
                         threads=args.threads if args.threads is not None else config.threads,
                         idle_timeout_seconds=args.idle_timeout,
                         max_execution_hours=args.max_execution_hours,
                         workspace=workspace,
                         visibility=visibility,
                         theme=args.theme,
                         renderer_override=renderer,
                         input_gate_factory=input_gate_factory)
        connect_mcp_clients_in_background(
            mcp_client_runtime,
            executor=app.tool_executor,
            workspace=workspace,
        )
        if args.interactive_test:
            _run_interactive_test(renderer, workspace, args, agents)
            return

        _start_session_mcp(app, workspace, args, mcp_http_settings)

        _run_app_ui(app, textual_bridge)
    finally:
        _stop_test_fake_openai_backend(fake_openai_backend)


def main():
    """Executa main."""
    _reconfigure_stdin_encoding()
    parser = _build_parser()
    args = _parse_args(parser)

    agents_available = _available_agent_names(test_mode=args.test)

    if args.list_connections:
        _list_connections()
        return

    if args.connect:
        _connect_agent(parser, args)
        return

    if args.driver_repl:
        _run_driver_repl(parser, args)
        return

    cwd = Path.cwd()
    workspace = Workspace(cwd)
    config = ConfigManager(workspace.config_file)
    agents = _select_agents(parser, args, config, agents_available)

    if _apply_setting_command(parser, args, config):
        return

    if args.repl_prompt is not None:
        raise SystemExit(_run_headless(parser, args, cwd, workspace, config, agents))

    _run_session(parser, args, cwd, workspace, config, agents)


if __name__ == "__main__":
    main()
