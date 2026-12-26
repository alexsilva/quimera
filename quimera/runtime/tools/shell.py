"""Componentes de `quimera.runtime.tools.shell`."""
from __future__ import annotations

import os
import pty
import random
import shlex
import re
import signal
import threading
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import SupportsFloat, SupportsIndex, cast

from quimera import process_factory as subprocess
from quimera.environment import RuntimeSecrets, build_env_vars
from quimera.sandbox.bwrap import SandboxError

from ..approval import TrustedToolExecutionContext
from . import files as file_tools
from ..config import ToolRuntimeConfig
from ..models import ToolCall, ToolResult
from ..policy import ToolPolicyError, is_path_inside
from .base import ToolBase, ValidatableTool


_MAX_SESSIONS = 64  # limite de sessões simultâneas
# Tombstones de runs abortados: um run_id só é esquecido depois de outros
# _MAX_ABORTED_RUNS aborts, janela muito maior que qualquer corrida spawn/registro.
_MAX_ABORTED_RUNS = 1024
_DENYLIST_REGEX = re.compile(
    r"(?:^|\s)(?:"
    r"rm\s+-rf|"
    r"rm\s+-r\s+/|"
    r"sudo(?:\s+|$)|"
    r"systemctl|"
    r"shutdown|"
    r"reboot|"
    r"poweroff|"
    r"mkfs|"
    r":\s*\(\s*\{|"
    r":\s*\(\)\s*\{|"
    r"chmod\s+-R\s+777|"
    r"chown\s+-R|"
    r"chattr|"
    r"dd\s+if=|"
    r">\s*/dev/(?:sd|nvme|hd|xvd|vd|loop|mmcblk)[a-z0-9]*"
    r")(?:\s|$)"
)
_ALLOWED_SHELLS: frozenset[str] = frozenset({
    "/bin/bash", "/bin/sh", "/bin/zsh", "/bin/dash",
    "/usr/bin/bash", "/usr/bin/sh", "/usr/bin/zsh", "/usr/bin/dash",
})


def _terminate_process_group(process: subprocess.ProcessHandle) -> None:
    """Encerra processo e filhos, preservando fallback para fakes e Windows."""
    pid = getattr(process, "pid", None)
    try:
        if isinstance(pid, int):
            pgid = os.getpgid(pid)
            if pgid == pid and pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGTERM)
                return
    except OSError:
        pass
    process.terminate()


def _kill_process_group(process: subprocess.ProcessHandle) -> None:
    """Força o encerramento do grupo de processos quando SIGTERM não bastou."""
    pid = getattr(process, "pid", None)
    try:
        if isinstance(pid, int):
            pgid = os.getpgid(pid)
            if pgid == pid and pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
                return
    except OSError:
        pass
    process.kill()


@dataclass
class CommandSession:
    """Representa um processo interativo ainda acessível por session_id."""

    session_id: int
    process: subprocess.ProcessHandle
    command: str
    cwd: Path
    started_at: float
    owner_run_id: str | None = None
    owner_agent: str | None = None
    stdout_buffer: str = ""
    stderr_buffer: str = ""
    stdout_history: str = ""
    stderr_history: str = ""
    stdout_offset: int = 0
    stderr_offset: int = 0
    tty: bool = False
    tty_master_fd: int | None = None
    _stdout_total: int = 0
    _stderr_total: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)
    reader_threads: list[threading.Thread] = field(default_factory=list)
    in_use: int = 0  # tools operando na sessão agora; protegido por _sessions_lock


class ShellTool(ToolBase):
    """Ferramentas de execução shell com suporte a sessões persistentes e polling incremental."""

    def __init__(self, config: ToolRuntimeConfig) -> None:
        """Inicializa uma instância de ShellTool."""
        super().__init__(config)
        self._sessions: dict[int, CommandSession] = {}
        self._next_session_id = random.SystemRandom().randint(100000, 999999999)
        self._sessions_lock = threading.Lock()
        self._session_reservations = 0
        # Ordenado por inserção: o abort mais antigo sai quando o limite estoura.
        self._aborted_run_ids: dict[str, None] = {}

    def _remember_aborted_run_locked(self, run_id: str) -> None:
        self._aborted_run_ids.pop(run_id, None)
        self._aborted_run_ids[run_id] = None
        while len(self._aborted_run_ids) > _MAX_ABORTED_RUNS:
            self._aborted_run_ids.pop(next(iter(self._aborted_run_ids)))

    def _is_command_run_aborted(self, run_id: str | None) -> bool:
        if not run_id:
            return False
        with self._sessions_lock:
            return run_id in self._aborted_run_ids

    def _reserve_session_slot(self) -> bool:
        """Reserva atomicamente capacidade antes de iniciar um subprocesso.

        Com a capacidade cheia, libera a sessão encerrada e ociosa mais antiga:
        processo terminado e nenhuma tool operando nela. Sessões em execução
        nunca são descartadas. O contador de reservas impede duas chamadas
        concorrentes de ocuparem o mesmo slot entre a checagem de capacidade e
        o registro da nova sessão.
        """
        reclaimed: CommandSession | None = None
        with self._sessions_lock:
            if len(self._sessions) + self._session_reservations >= _MAX_SESSIONS:
                idle_finished = [
                    session for session in self._sessions.values()
                    if session.in_use == 0 and session.process.poll() is not None
                ]
                if idle_finished:
                    oldest = min(idle_finished, key=lambda session: session.started_at)
                    reclaimed = self._sessions.pop(oldest.session_id)
            reserved = len(self._sessions) + self._session_reservations < _MAX_SESSIONS
            if reserved:
                self._session_reservations += 1
        if reclaimed is not None:
            self._cleanup_detached_session_resources(reclaimed)
        return reserved

    def _session_limit_error(self) -> str:
        """Explica a recusa por capacidade e lista as sessões que a ocupam."""
        with self._sessions_lock:
            sessions = sorted(self._sessions.values(), key=lambda session: session.started_at)
        open_sessions = ", ".join(
            f"{session.session_id} ({' '.join(session.command.split())[:60]})"
            for session in sessions
        )
        return (
            f"Limite de {_MAX_SESSIONS} sessões shell abertas atingido e nenhuma "
            "encerrada pôde ser liberada. Feche uma com close_command_session. "
            f"Sessões abertas: {open_sessions or 'nenhuma'}"
        )

    def _release_session_slot(self) -> None:
        """Libera uma reserva que não chegou a ser convertida em sessão."""
        with self._sessions_lock:
            if self._session_reservations <= 0:
                raise RuntimeError("Tentativa de liberar slot de sessão não reservado")
            self._session_reservations -= 1

    @contextmanager
    def _session_in_use(self, session_id: int) -> Iterator[CommandSession | None]:
        """Busca a sessão e a protege da liberação por capacidade enquanto é usada."""
        with self._sessions_lock:
            session = self._sessions.get(session_id)
            if session is not None:
                session.in_use += 1
        try:
            yield session
        finally:
            if session is not None:
                self._release_session_use(session)

    def _release_session_use(self, session: CommandSession) -> None:
        """Encerra o uso marcado por `_session_in_use` ou `_create_session`."""
        with self._sessions_lock:
            session.in_use -= 1

    def run_shell(self, call: ToolCall) -> ToolResult:
        """Executa um comando shell único e retorna stdout/stderr com timeout."""
        staging = file_tools.get_staging_root()
        if staging:
            warnings.warn(
                f"run_shell called in parallel mode with staging - cwd={self.workspace.cwd}, "
                f"staging={staging}. Shell writes bypass staging isolation.",
                UserWarning,
                stacklevel=2,
            )

        command = str(call.arguments["command"])
        workdir = self._resolve_workdir(call.arguments.get("workdir"))
        command = self._rewrite_command_for_local_venv(command, workdir)
        env = self._build_workspace_environment(workdir)
        try:
            masked_command = self._wrap_subprocess_cmd(
                workdir,
                ["/bin/sh", "-c", command],
                die_with_parent=True,
            )
        except SandboxError as exc:
            return ToolResult(ok=False, tool_name=call.name, error=str(exc))
        timeout_seconds = self._resolve_timeout_seconds(call.arguments.get("timeout"))
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                masked_command,
                cwd=str(workdir),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            stdout = self._coerce_timeout_stream(exc.stdout)
            stderr = self._coerce_timeout_stream(exc.stderr)
            visible_stdout = stdout[: self.config.max_output_chars]
            visible_stderr = stderr[: self.config.max_output_chars]
            payload = {
                "command": command,
                "cwd": str(workdir),
                "stdout": visible_stdout,
                "stderr": visible_stderr,
                "stdout_chars": len(stdout),
                "stderr_chars": len(stderr),
                "max_output_chars": self.config.max_output_chars,
                "exit_code": None,
                "duration_ms": duration_ms,
                "truncated": (
                    len(stdout) > self.config.max_output_chars
                    or len(stderr) > self.config.max_output_chars
                ),
                "timeout_seconds": timeout_seconds,
                "timed_out": True,
            }
            return ToolResult(
                ok=False,
                tool_name=call.name,
                content=self._format_shell_content(
                    stdout=visible_stdout,
                    stderr=visible_stderr,
                    exit_code=None,
                    duration_ms=duration_ms,
                    truncated=(
                        len(stdout) > self.config.max_output_chars
                        or len(stderr) > self.config.max_output_chars
                    ),
                    cwd=str(workdir),
                    timed_out=True,
                    timeout_seconds=timeout_seconds,
                ),
                exit_code=None,
                duration_ms=duration_ms,
                truncated=(
                    len(stdout) > self.config.max_output_chars
                    or len(stderr) > self.config.max_output_chars
                ),
                error=f"comando excedeu timeout de {timeout_seconds}s",
                data=payload,
            )
        duration_ms = int((time.perf_counter() - started) * 1000)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        visible_stdout = stdout[: self.config.max_output_chars]
        visible_stderr = stderr[: self.config.max_output_chars]
        truncated = len(stdout) > self.config.max_output_chars or len(stderr) > self.config.max_output_chars
        payload = {
            "command": command,
            "cwd": str(workdir),
            "stdout": visible_stdout,
            "stderr": visible_stderr,
            "stdout_chars": len(stdout),
            "stderr_chars": len(stderr),
            "max_output_chars": self.config.max_output_chars,
            "exit_code": proc.returncode,
            "duration_ms": duration_ms,
            "truncated": truncated,
            "timeout_seconds": timeout_seconds,
            "timed_out": False,
            "diff": self._build_output_diff(
                visible_stdout,
                visible_stderr,
                completed=True,
            ),
        }
        return ToolResult(
            ok=proc.returncode == 0,
            tool_name=call.name,
            content=self._format_shell_content(
                stdout=visible_stdout,
                stderr=visible_stderr,
                exit_code=proc.returncode,
                duration_ms=duration_ms,
                truncated=truncated,
                cwd=str(workdir),
                timed_out=False,
                timeout_seconds=timeout_seconds,
            ),
            exit_code=proc.returncode,
            duration_ms=duration_ms,
            truncated=truncated,
            data=payload,
        )

    def exec_command(self, call: ToolCall) -> ToolResult:
        """Executa um comando com suporte a sessão persistente e polling incremental."""
        staging = file_tools.get_staging_root()
        if staging:
            warnings.warn(
                f"exec_command called in parallel mode with staging - cwd={self.workspace.cwd}, "
                f"staging={staging}. Shell writes bypass staging isolation.",
                UserWarning,
                stacklevel=2,
            )

        command = str(call.arguments["cmd"])
        workdir = self._resolve_workdir(call.arguments.get("workdir"))
        yield_time_ms = self._resolve_yield_time(call.arguments.get("yield_time_ms"))
        shell = str(call.arguments.get("shell") or os.environ.get("SHELL") or "/bin/bash")
        login = bool(call.arguments.get("login", True))
        tty_enabled = bool(call.arguments.get("tty", False))
        trusted_context = TrustedToolExecutionContext.from_trusted_metadata(call.metadata)
        owner_run_id = str(trusted_context.run_id or "").strip() or None
        owner_agent = str(trusted_context.agent_name or "").strip() or None

        if self._is_command_run_aborted(owner_run_id):
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error="Execução do run já foi encerrada",
            )

        command = self._rewrite_command_for_local_venv(command, workdir)
        env = self._build_workspace_environment(workdir)

        if not self._reserve_session_slot():
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error=self._session_limit_error(),
            )

        try:
            process, tty_master_fd = self._spawn_process(
                command,
                workdir,
                shell=shell,
                login=login,
                tty=tty_enabled,
                env=env,
            )
        except SandboxError as exc:
            self._release_session_slot()
            return ToolResult(ok=False, tool_name=call.name, error=str(exc))
        except Exception:
            self._release_session_slot()
            raise

        try:
            session = self._create_session(
                process,
                command=command,
                cwd=workdir,
                tty=tty_enabled,
                tty_master_fd=tty_master_fd,
                owner_run_id=owner_run_id,
                owner_agent=owner_agent,
            )
        except Exception:
            self._release_session_slot()
            provisional_session = CommandSession(
                session_id=-1,
                process=process,
                command=command,
                cwd=workdir,
                started_at=time.perf_counter(),
                tty=tty_enabled,
                tty_master_fd=tty_master_fd,
            )
            self._cleanup_session_resources(provisional_session, terminate=True)
            raise
        try:
            if not self._start_reader_threads(session):
                raise RuntimeError("Run encerrado antes de iniciar leitores da sessão")
            return self._collect_session_result(
                session,
                yield_time_ms=yield_time_ms,
                tool_name=call.name,
                include_session_id=True,
                wait_for_completion=tty_enabled,
            )
        except Exception:
            # A sessão já foi registrada, mas o caller ainda não recebeu seu
            # session_id. Qualquer falha daqui em diante precisa remover a
            # sessão e encerrar o processo para não deixá-lo órfão/inacessível.
            self._cleanup_session(session.session_id, terminate=True)
            raise
        finally:
            self._release_session_use(session)

    def write_stdin(self, call: ToolCall) -> ToolResult:
        """Escreve no stdin de uma sessão ativa e devolve saída incremental."""
        session_id = int(call.arguments["session_id"])
        chars = call.arguments.get("chars", "")
        if chars is None:
            chars = ""
        close_stdin = bool(call.arguments.get("close_stdin", False))
        yield_time_ms = self._resolve_yield_time(call.arguments.get("yield_time_ms"))

        with self._session_in_use(session_id) as session:
            if session is None:
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error=f"Sessão não encontrada: {session_id}",
                )

            try:
                if chars:
                    self._write_to_session(session, str(chars))
                if close_stdin:
                    self._close_session_stdin(session)
            except BrokenPipeError:
                close_stdin = True
            except Exception as exc:  # noqa: BLE001
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error=f"Falha ao escrever na sessão {session_id}: {exc}",
                )

            return self._collect_session_result(
                session,
                yield_time_ms=yield_time_ms,
                tool_name=call.name,
                include_session_id=True,
                wait_for_completion=close_stdin,
            )

    def poll_command_session(self, call: ToolCall) -> ToolResult:
        """Consulta a saída incremental de uma sessão sem escrever no stdin.

        Esta ferramenta cobre o caso de polling puro sem precisar enviar
        `chars=""` para `write_stdin`, o que evita bloqueios de segurança em
        clientes que tratam string vazia em tool-call como payload suspeito.
        """

        session_id = int(call.arguments["session_id"])
        yield_time_ms = self._resolve_yield_time(call.arguments.get("yield_time_ms"))
        wait_for_completion = bool(call.arguments.get("wait_for_completion", False))
        with self._session_in_use(session_id) as session:
            if session is None:
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error=f"Sessão não encontrada: {session_id}",
                )
            return self._collect_session_result(
                session,
                yield_time_ms=yield_time_ms,
                tool_name=call.name,
                include_session_id=True,
                wait_for_completion=wait_for_completion,
            )

    def close_command_session(self, call: ToolCall) -> ToolResult:
        """Fecha explicitamente uma sessão ativa de comando."""
        session_id = int(call.arguments["session_id"])
        terminate = bool(call.arguments.get("terminate", True))
        with self._session_in_use(session_id) as session:
            if session is None:
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error=f"Sessão não encontrada: {session_id}",
                )

            try:
                if terminate and session.process.poll() is None:
                    _terminate_process_group(session.process)
                    try:
                        session.process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        _kill_process_group(session.process)
                        try:
                            session.process.wait(timeout=1)
                        except subprocess.TimeoutExpired:
                            pass
                self._close_session_stdin(session)
                # Assim como no caminho normal de conclusão, o processo pode já
                # ter encerrado enquanto as readers ainda drenam bytes pendentes.
                # Aguarde um orçamento curto antes do último drain para não perder
                # o tail ao fechar explicitamente a sessão.
                self._join_reader_threads(session, timeout=0.5)
                stdout, stderr = self._drain_session_output(session)
            finally:
                self._cleanup_session(session_id)

        payload_stdout = stdout[: self.config.max_output_chars]
        payload_stderr = stderr[: self.config.max_output_chars]
        payload: dict[str, object] = {
            "session_id": session_id,
            "command": session.command,
            "cwd": str(session.cwd),
            "stdout": payload_stdout,
            "stderr": payload_stderr,
            "status": "closed",
            "diff": self._build_output_diff(
                stdout[: self.config.max_output_chars],
                stderr[: self.config.max_output_chars],
                completed=True,
            ),
        }
        return ToolResult(
            ok=True,
            tool_name=call.name,
            content=self._format_shell_content(
                stdout=payload_stdout,
                stderr=payload_stderr,
                session_id=session_id,
                status="closed",
            ),
            exit_code=session.process.poll(),
            duration_ms=int((time.perf_counter() - session.started_at) * 1000),
            truncated=len(stdout) > self.config.max_output_chars or len(stderr) > self.config.max_output_chars,
            data=payload,
        )

    def _resolve_timeout_seconds(self, raw_timeout: object) -> float:
        """Resolve timeout por chamada com default e teto independentes."""
        default = float(self.config.command_timeout_seconds)
        maximum = float(
            getattr(self.config, "command_max_timeout_seconds", self.config.command_timeout_seconds)
        )
        if default <= 0 or maximum <= 0:
            raise ToolPolicyError("timeouts da runtime devem ser números positivos (segundos)")
        if raw_timeout is None:
            return min(default, maximum)
        try:
            # O except abaixo cobre tipos inválidos; o cast não esconde nada.
            value = float(
                cast(str | SupportsFloat | SupportsIndex, raw_timeout)
            )
        except (TypeError, ValueError) as exc:
            raise ToolPolicyError("timeout deve ser número positivo (segundos)") from exc
        if value <= 0:
            raise ToolPolicyError("timeout deve ser número positivo (segundos)")
        return min(value, maximum)

    @staticmethod
    def _coerce_timeout_stream(value: object) -> str:
        """Normaliza stdout/stderr parciais de TimeoutExpired para texto."""
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return str(value)

    def _resolve_workdir(self, raw_workdir: str | None) -> Path:
        """Resolve o diretório de trabalho do comando dentro da workspace."""
        if not raw_workdir:
            return self.workspace.cwd
        path = Path(raw_workdir)
        if not path.is_absolute():
            path = self.workspace.cwd / path
        resolved = path.resolve()
        if not is_path_inside(resolved, self.workspace.cwd):
            raise ToolPolicyError(f"workdir fora da workspace: {raw_workdir}")
        return resolved

    def _resolve_yield_time(self, raw_value) -> int:
        """Normaliza o tempo de espera antes de retornar saída parcial."""
        if raw_value is None:
            return self.config.interactive_command_default_yield_ms
        return max(0, int(raw_value))

    def _rewrite_command_for_local_venv(self, command: str, workdir: Path) -> str:
        """Prefere executáveis do `.venv` da workspace alvo para comandos Python comuns.

        O processo do Quimera pode estar rodando dentro do próprio virtualenv do
        app. Sem esta reescrita, comandos como `pytest` e `python -m pytest`
        podem executar no venv do Quimera em vez do projeto aberto no `workdir`.
        A troca só ocorre para comandos simples, já validados sem chaining, e
        somente quando o executável correspondente existe em `workdir/.venv/bin`.
        """

        try:
            tokens = shlex.split(command)
        except ValueError:
            return command
        if not tokens:
            return command
        first_token = Path(tokens[0]).name
        if first_token not in {"python", "python3", "pytest", "pip"}:
            return command
        candidate = workdir / ".venv" / "bin" / first_token
        if not candidate.exists():
            if first_token == "python3":
                candidate = workdir / ".venv" / "bin" / "python"
            if not candidate.exists():
                return command
        match = re.match(r"^(\s*)(\S+)", command)
        if match is None:
            return command
        return f"{match.group(1)}{shlex.quote(str(candidate))}{command[match.end():]}"

    def _find_workspace_virtualenv(self, workdir: Path) -> Path | None:
        """Encontra o `.venv` mais próximo sem ultrapassar a raiz da workspace."""
        current = workdir.resolve()
        workspace_root = self.workspace.cwd.resolve()
        while is_path_inside(current, workspace_root):
            candidate = current / ".venv"
            if (candidate / "bin").is_dir():
                return candidate
            if current == workspace_root:
                break
            current = current.parent
        return None

    def _build_workspace_environment(self, workdir: Path) -> dict[str, str]:
        """Isola comandos das tools do virtualenv usado para executar o Quimera.

        O launcher global pode executar o Quimera dentro do próprio `.venv`.
        Esse ambiente não deve vazar para comandos do workspace: quando o
        projeto possui `.venv`, ele passa a ser o virtualenv dos processos
        filhos; quando não possui, o virtualenv herdado é removido do PATH e
        de VIRTUAL_ENV para que o shell use o ambiente normal do usuário.
        """
        env = build_env_vars(
            os.environ,
            workspace=self.workspace,
            runtime_secrets=RuntimeSecrets(self.workspace),
        )
        inherited_venv = env.pop("VIRTUAL_ENV", None)
        path_entries = env.get("PATH", "").split(os.pathsep)

        if inherited_venv:
            inherited_bin = str(Path(inherited_venv) / "bin")
            path_entries = [entry for entry in path_entries if entry != inherited_bin]

        workspace_venv = self._find_workspace_virtualenv(workdir)
        if workspace_venv is not None:
            workspace_bin = workspace_venv / "bin"
            workspace_bin_str = str(workspace_bin)
            path_entries = [entry for entry in path_entries if entry != workspace_bin_str]
            path_entries.insert(0, workspace_bin_str)
            env["VIRTUAL_ENV"] = str(workspace_venv)

        env["PATH"] = os.pathsep.join(path_entries)
        return env

    def _spawn_process(
            self,
            command: str,
            workdir: Path,
            *,
            shell: str,
            login: bool,
            tty: bool,
            env: dict[str, str],
    ) -> tuple[subprocess.ProcessHandle, int | None]:
        """Cria o subprocesso usado por exec_command."""
        shell_args = [shell, "-lc" if login else "-c", command]
        shell_args = self._wrap_subprocess_cmd(workdir, shell_args, die_with_parent=False)
        if tty:
            master_fd, slave_fd = pty.openpty()
            try:
                process = subprocess.Popen(
                    shell_args,
                    cwd=str(workdir),
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    close_fds=True,
                    env=env,
                    start_new_session=True,
                )
            except Exception:
                os.close(master_fd)
                os.close(slave_fd)
                raise
            os.close(slave_fd)
            return process, master_fd
        process = subprocess.popen_text(
            shell_args,
            cwd=str(workdir),
            env=env,
            start_new_session=True,
        )
        return process, None

    def _create_session(
            self,
            process: subprocess.ProcessHandle,
            *,
            command: str,
            cwd: Path,
            tty: bool,
            tty_master_fd: int | None,
            owner_run_id: str | None = None,
            owner_agent: str | None = None,
    ) -> CommandSession:
        """Converte um slot reservado em sessão registrada, já marcada em uso.

        O chamador encerra o uso com `_release_session_use` ao terminar a coleta,
        para que a sessão não seja liberada por capacidade antes disso.
        """
        _rand = random.SystemRandom()
        session: CommandSession
        with self._sessions_lock:
            if self._session_reservations <= 0:
                raise RuntimeError("Criação de sessão sem slot previamente reservado")
            # O cancelamento pode acontecer depois do spawn e antes deste
            # registro. O tombstone fecha essa janela sem manter o lock durante
            # criação/terminação do subprocesso.
            if owner_run_id and owner_run_id in self._aborted_run_ids:
                raise RuntimeError("Run encerrado antes de registrar a sessão")
            session_id = _rand.randint(100000, 999999999)
            while session_id in self._sessions:
                session_id = _rand.randint(100000, 999999999)
            session = CommandSession(
                session_id=session_id,
                process=process,
                command=command,
                cwd=cwd,
                started_at=time.perf_counter(),
                owner_run_id=owner_run_id,
                owner_agent=owner_agent,
                tty=tty,
                tty_master_fd=tty_master_fd,
                in_use=1,
            )
            self._session_reservations -= 1
            self._sessions[session_id] = session
        return session

    def close_command_sessions_for_run(self, run_id: str) -> list[int]:
        """Encerra sessões persistentes pertencentes a um run confiável.

        ``exec_command`` pode devolver enquanto o subprocesso continua rodando.
        Quando a execução proprietária falha ou é cancelada, essas sessões não
        podem sobreviver sob o processo principal do Quimera.
        """
        normalized_run_id = str(run_id or "").strip()
        if not normalized_run_id:
            return []
        with self._sessions_lock:
            self._remember_aborted_run_locked(normalized_run_id)
            owned = [
                session
                for session in self._sessions.values()
                if session.owner_run_id == normalized_run_id
            ]
            for session in owned:
                self._sessions.pop(session.session_id, None)
        for session in owned:
            self._cleanup_detached_session_resources(session, terminate=True)
        return [session.session_id for session in owned]

    def _append_chunk(
        self,
        session: CommandSession,
        buffer_attr: str,
        history_attr: str,
        counter_attr: str,
        chunk: str,
    ) -> None:
        """Append com limite configurado e sinalização explícita de truncamento."""
        current_total = getattr(session, counter_attr)
        limit = self.config.max_output_chars
        truncated_attr = "stdout_truncated" if counter_attr == "_stdout_total" else "stderr_truncated"
        if current_total >= limit:
            setattr(session, truncated_attr, True)
            return
        remaining = limit - current_total
        if len(chunk) > remaining:
            setattr(session, truncated_attr, True)
            chunk = chunk[:remaining]
        setattr(session, buffer_attr, getattr(session, buffer_attr) + chunk)
        setattr(session, history_attr, getattr(session, history_attr) + chunk)
        setattr(session, counter_attr, current_total + len(chunk))

    @staticmethod
    def _reset_stream_counter(session: CommandSession) -> None:
        """Recalcula contadores a partir dos chunks atuais."""
        session._stdout_total = len(session.stdout_history)
        session._stderr_total = len(session.stderr_history)

    def _start_reader_threads(self, session: CommandSession) -> bool:
        """Inicia leitores somente enquanto a sessão segue registrada."""
        with self._sessions_lock:
            if self._sessions.get(session.session_id) is not session:
                return False

            if session.tty and session.tty_master_fd is not None:
                tty_master_fd = session.tty_master_fd

                def _tty_reader() -> None:
                    try:
                        while True:
                            try:
                                chunk = os.read(tty_master_fd, 4096)
                            except OSError:
                                break
                            if not chunk:
                                break
                            with session.lock:
                                decoded = chunk.decode(errors="replace")
                                self._append_chunk(
                                    session,
                                    "stdout_buffer",
                                    "stdout_history",
                                    "_stdout_total",
                                    decoded,
                                )
                                self._reset_stream_counter(session)
                    finally:
                        # Só quem retira o fd da sessão o fecha: um close repetido
                        # (cleanup/close_stdin concorrentes) poderia atingir um fd
                        # já reaproveitado por outro open().
                        self._close_tty_master_fd(session, expected_fd=tty_master_fd)

                thread = threading.Thread(target=_tty_reader, daemon=True)
                session.reader_threads.append(thread)
                thread.start()
                return True

            def _reader(stream, buffer_attr: str, counter_attr: str) -> None:
                try:
                    if stream is None:
                        return
                    try:
                        for raw in iter(stream.readline, ""):
                            with session.lock:
                                history_attr = "stdout_history" if buffer_attr == "stdout_buffer" else "stderr_history"
                                self._append_chunk(session, buffer_attr, history_attr, counter_attr, raw)
                                self._reset_stream_counter(session)
                    except (OSError, ValueError):
                        # Cleanup concorrente pode fechar o stream após a thread
                        # começar; esse é o término esperado do leitor.
                        pass
                finally:
                    if stream is not None:
                        try:
                            stream.close()
                        except (OSError, ValueError):
                            pass

            stdout_thread = threading.Thread(
                target=_reader,
                args=(session.process.stdout, "stdout_buffer", "_stdout_total"),
                daemon=True,
            )
            stderr_thread = threading.Thread(
                target=_reader,
                args=(session.process.stderr, "stderr_buffer", "_stderr_total"),
                daemon=True,
            )
            session.reader_threads.extend([stdout_thread, stderr_thread])
            stdout_thread.start()
            stderr_thread.start()
            return True

    def _collect_session_result(
            self,
            session: CommandSession,
            *,
            yield_time_ms: int,
            tool_name: str,
            include_session_id: bool,
            wait_for_completion: bool = False,
    ) -> ToolResult:
        """Coleta a saída incremental de uma sessão e devolve o estado atual."""
        wait_budget_ms = yield_time_ms if wait_for_completion else max(yield_time_ms, 100)
        deadline = time.perf_counter() + (wait_budget_ms / 1000)
        while session.process.poll() is None and time.perf_counter() < deadline:
            if not wait_for_completion and self._has_unread_output(session):
                break
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            time.sleep(min(0.01, remaining))

        # PTY pode sofrer variações de agendamento (spawn + dispatch de thread)
        # e retornar "running" para comandos curtos imediatamente após o deadline.
        if wait_for_completion and session.process.poll() is None:
            try:
                completion_grace_s = max(0.5, min(1.5, (yield_time_ms / 1000) + 0.4))
                session.process.wait(timeout=completion_grace_s)
            except subprocess.TimeoutExpired:
                pass

        stdout, stderr = self._drain_session_output(session)

        # Se não capturamos nada e o processo ainda está rodando, espera um
        # pouco mais para dar chance à thread leitora (importante em ambientes
        # com maior latência de subprocesso como PyCharm).
        if not stdout and not stderr and session.process.poll() is None:
            extra_deadline = time.perf_counter() + 0.2
            while session.process.poll() is None and time.perf_counter() < extra_deadline:
                if self._has_unread_output(session):
                    break
                time.sleep(0.005)
            stdout, stderr = self._drain_session_output(session)
        duration_ms = int((time.perf_counter() - session.started_at) * 1000)
        returncode = session.process.poll()
        if returncode is None and (stdout or stderr):
            grace_deadline = time.perf_counter() + 0.05
            while time.perf_counter() < grace_deadline:
                returncode = session.process.poll()
                if returncode is not None:
                    break
                time.sleep(0.005)
        completed = returncode is not None
        if completed:
            # O processo pode terminar antes das threads leitoras consumirem o
            # tail ainda bufferizado nos pipes. Aguarda um pequeno orçamento
            # compartilhado antes do snapshot final, que monta o resultado
            # "completed"; sem isso ele pode perder stdout/stderr.
            self._join_reader_threads(session, timeout=0.5)
        full_stdout, full_stderr = self._snapshot_session_output(session)
        payload_stdout = (full_stdout if completed else stdout)[: self.config.max_output_chars]
        payload_stderr = (full_stderr if completed else stderr)[: self.config.max_output_chars]
        payload_status = "completed" if completed else "running"
        payload: dict[str, object] = {
            "command": session.command,
            "cwd": str(session.cwd),
            "stdout": payload_stdout,
            "stderr": payload_stderr,
            "status": payload_status,
            "closed": bool(completed),
            "diff": self._build_output_diff(
                stdout[: self.config.max_output_chars],
                stderr[: self.config.max_output_chars],
                full_stdout=full_stdout[: self.config.max_output_chars],
                full_stderr=full_stderr[: self.config.max_output_chars],
                completed=completed,
            ),
        }
        if include_session_id and not completed:
            payload["session_id"] = session.session_id
        elif include_session_id and completed:
            payload["session_id"] = session.session_id

        visible_stdout = full_stdout if completed else stdout
        visible_stderr = full_stderr if completed else stderr
        truncated = (
            session.stdout_truncated
            or session.stderr_truncated
            or len(visible_stdout) > self.config.max_output_chars
            or len(visible_stderr) > self.config.max_output_chars
        )
        result = ToolResult(
            ok=(returncode == 0) if completed else True,
            tool_name=tool_name,
            content=self._format_shell_content(
                stdout=payload_stdout,
                stderr=payload_stderr,
                session_id=session.session_id if include_session_id else None,
                status=payload_status,
            ),
            exit_code=returncode,
            duration_ms=duration_ms,
            truncated=truncated,
            data=payload,
        )
        if completed:
            self._cleanup_session(session.session_id)
        return result

    @staticmethod
    def _join_reader_threads(session: CommandSession, *, timeout: float) -> None:
        """Aguarda readers com orçamento total, sem bloquear por thread."""
        deadline = time.perf_counter() + max(0.0, timeout)
        for thread in session.reader_threads:
            if not thread.is_alive():
                continue
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

    def _truncate_consumed_chunks(self, session: CommandSession) -> None:
        """Remove chunks já consumidos para liberar memória."""
        # Trunca cada stream independentemente, não pelo min comum.
        # Se só stdout avança e stderr nunca recebe dados (offset=0),
        # o min() seria 0 e stdout acumularia sem limite.
        if session.stdout_offset > 0:
            session.stdout_buffer = session.stdout_buffer[session.stdout_offset:]
            session.stdout_offset = 0
        if session.stderr_offset > 0:
            session.stderr_buffer = session.stderr_buffer[session.stderr_offset:]
            session.stderr_offset = 0

    def _drain_session_output(self, session: CommandSession) -> tuple[str, str]:
        """Retorna apenas a saída nova desde a última leitura da sessão."""
        with session.lock:
            self._truncate_consumed_chunks(session)
            stdout = session.stdout_buffer[session.stdout_offset:]
            stderr = session.stderr_buffer[session.stderr_offset:]
            session.stdout_offset = len(session.stdout_buffer)
            session.stderr_offset = len(session.stderr_buffer)
        return stdout, stderr

    def _snapshot_session_output(self, session: CommandSession) -> tuple[str, str]:
        """Retorna toda a saída acumulada da sessão sem alterar offsets."""
        with session.lock:
            self._truncate_consumed_chunks(session)
            return session.stdout_history, session.stderr_history

    def _has_unread_output(self, session: CommandSession) -> bool:
        """Indica se há saída ainda não entregue para o consumidor."""
        with session.lock:
            return (
                session.stdout_offset < len(session.stdout_buffer)
                or session.stderr_offset < len(session.stderr_buffer)
            )

    def _cleanup_session(self, session_id: int, *, terminate: bool = False) -> None:
        """Remove uma sessão concluída do registro interno."""
        with self._sessions_lock:
            session = self._sessions.pop(session_id, None)
        if session is None:
            return
        self._cleanup_detached_session_resources(session, terminate=terminate)

    def _cleanup_detached_session_resources(
            self,
            session: CommandSession,
            *,
            terminate: bool = False,
    ) -> None:
        """Finaliza readers e recursos de uma sessão já removida do registro."""
        if terminate:
            self._terminate_session_process(session)
        for thread in session.reader_threads:
            if thread.is_alive():
                thread.join(timeout=1.0)
        self._cleanup_session_resources(session)

    @staticmethod
    def _terminate_session_process(session: CommandSession) -> None:
        """Encerra o processo da sessão e aguarda sua coleta."""
        if session.process.poll() is not None:
            return
        _terminate_process_group(session.process)
        try:
            session.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            _kill_process_group(session.process)
            try:
                session.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass

    @staticmethod
    def _close_tty_master_fd(
        session: CommandSession,
        *,
        expected_fd: int | None = None,
    ) -> bool:
        """Retira o fd master da sessão sob lock e o fecha uma única vez.

        Reader, cleanup e close_stdin disputam o mesmo fd; sem a retirada
        atômica, dois deles poderiam passar pela checagem e o segundo close
        atingiria um fd já reaproveitado por outro open() do processo.
        """
        with session.lock:
            fd = session.tty_master_fd
            if fd is None or (expected_fd is not None and fd != expected_fd):
                return False
            session.tty_master_fd = None
        try:
            os.close(fd)
        except OSError:
            pass
        return True

    @staticmethod
    def _cleanup_session_resources(session: CommandSession, *, terminate: bool = False) -> None:
        """Libera recursos associados a uma sessão já removida do registro."""
        if terminate:
            ShellTool._terminate_session_process(session)
        ShellTool._close_tty_master_fd(session)
        if not any(thread.is_alive() for thread in session.reader_threads):
            for stream_name in ("stdin", "stdout", "stderr"):
                stream = getattr(session.process, stream_name, None)
                if stream is None:
                    continue
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

    def _write_to_session(self, session: CommandSession, chars: str) -> None:
        """Escreve dados no canal de entrada da sessão."""
        if session.tty:
            if session.tty_master_fd is None:
                raise BrokenPipeError("PTY master fechado")
            os.write(session.tty_master_fd, chars.encode())
            return
        if session.process.stdin is None:
            raise BrokenPipeError("stdin indisponível")
        session.process.stdin.write(chars)
        session.process.stdin.flush()

    def _close_session_stdin(self, session: CommandSession) -> None:
        """Fecha o canal de entrada da sessão."""
        if session.tty:
            self._close_tty_master_fd(session)
            return
        if session.process.stdin and not session.process.stdin.closed:
            session.process.stdin.close()

    @staticmethod
    def _build_output_diff(
        stdout: str,
        stderr: str,
        *,
        full_stdout: str | None = None,
        full_stderr: str | None = None,
        completed: bool,
    ) -> list[dict[str, str]]:
        """Representa saída incremental do shell em operações simples de UI."""
        if completed:
            combined = f"{full_stdout or ''}{full_stderr or ''}"
            return [{"op": "replace", "text": combined}] if combined else []
        combined = f"{stdout}{stderr}"
        return [{"op": "add", "text": combined}] if combined else []

    @staticmethod
    def _format_shell_content(
        *,
        stdout: str,
        stderr: str,
        session_id: int | None = None,
        status: str | None = None,
        exit_code: int | None = None,
        duration_ms: int | None = None,
        truncated: bool | None = None,
        cwd: str | None = None,
        timed_out: bool | None = None,
        timeout_seconds: float | None = None,
    ) -> str:
        """Monta conteúdo textual estruturado para o modelo."""
        parts: list[str] = []
        if session_id is not None:
            parts.append(f"session_id: {session_id}")
        if status:
            parts.append(f"status: {status}")
        if cwd:
            parts.append(f"cwd: {cwd}")
        if exit_code is not None:
            parts.append(f"exit_code: {exit_code}")
        if duration_ms is not None:
            parts.append(f"duration_ms: {duration_ms}")
        if timeout_seconds is not None:
            parts.append(f"timeout_seconds: {timeout_seconds}")
        if timed_out:
            parts.append("timed_out: true")
        if truncated:
            parts.append("truncated: true")
        if stdout:
            parts.append("stdout:" + "\n" + stdout)
        if stderr:
            parts.append("stderr:" + "\n" + stderr)
        return "\n\n".join(parts)

class ShellToolValidator(ValidatableTool):
    """Validação de policy para as ferramentas shell."""

    _SHELL_CHAIN_OPERATORS = (";", "&&", "||", "|", "`", "$(")
    _SHELL_CHAIN_TOKENS = frozenset({";", "&&", "||", "|", "|&"})
    _SHELL_OPERATOR_PATTERN = re.compile(r"&&|\|\||[;|]")
    _FILE_PATH_CMDS = frozenset({"cat", "head", "tail", "less", "grep", "sed", "find", "ls"})
    _MKDIR_ALLOWED_FLAGS = frozenset({"-p", "--parents", "-v", "--verbose"})

    def _validate_run_shell(self, call: ToolCall) -> None:
        """Executa validate run shell."""
        command = str(call.arguments.get("command", "")).strip()
        self._validate_shell_command(command, tool_name="run_shell")
        raw_workdir = call.arguments.get("workdir")
        if raw_workdir is not None:
            self._resolve_workspace_path(str(raw_workdir))
        if "timeout" in call.arguments:
            try:
                value = float(call.arguments["timeout"])
            except (TypeError, ValueError) as exc:
                raise ToolPolicyError("run_shell.timeout deve ser número positivo") from exc
            if value <= 0:
                raise ToolPolicyError("run_shell.timeout deve ser número positivo")

    def _validate_exec_command(self, call: ToolCall) -> None:
        """Valida uma chamada interativa de execução de comando."""
        command = str(call.arguments.get("cmd", "")).strip()
        self._validate_shell_command(command, tool_name="exec_command")
        raw_shell = call.arguments.get("shell")
        if raw_shell is not None and str(raw_shell) not in _ALLOWED_SHELLS:
            raise ToolPolicyError(f"Shell não permitido: {raw_shell}")
        raw_workdir = call.arguments.get("workdir")
        if raw_workdir is not None:
            self._resolve_workspace_path(str(raw_workdir))

    def _validate_write_stdin(self, call: ToolCall) -> None:
        """Valida uma operação de escrita ou polling em sessão ativa."""
        if "session_id" not in call.arguments:
            raise ToolPolicyError("write_stdin requer 'session_id'")
        try:
            int(call.arguments["session_id"])
        except (ValueError, TypeError) as exc:
            raise ToolPolicyError("write_stdin requer um session_id inteiro") from exc
        if "yield_time_ms" in call.arguments:
            try:
                int(call.arguments["yield_time_ms"])
            except (ValueError, TypeError) as exc:
                raise ToolPolicyError("write_stdin requer yield_time_ms inteiro") from exc

    def _validate_close_command_session(self, call: ToolCall) -> None:
        """Valida o fechamento explícito de uma sessão de comando."""
        if "session_id" not in call.arguments:
            raise ToolPolicyError("close_command_session requer 'session_id'")
        try:
            int(call.arguments["session_id"])
        except (ValueError, TypeError) as exc:
            raise ToolPolicyError("close_command_session requer um session_id inteiro") from exc

    def _validate_poll_command_session(self, call: ToolCall) -> None:
        """Valida uma consulta de saída incremental sem escrita em stdin."""
        if "session_id" not in call.arguments:
            raise ToolPolicyError("poll_command_session requer 'session_id'")
        try:
            int(call.arguments["session_id"])
        except (ValueError, TypeError) as exc:
            raise ToolPolicyError("poll_command_session requer um session_id inteiro") from exc
        if "yield_time_ms" in call.arguments:
            try:
                int(call.arguments["yield_time_ms"])
            except (ValueError, TypeError) as exc:
                raise ToolPolicyError("poll_command_session requer yield_time_ms inteiro") from exc

    def _validate_shell_command(self, command: str, *, tool_name: str) -> None:
        """Aplica a política comum de shell para ferramentas de comando."""
        if not command:
            raise ToolPolicyError(f"{tool_name} requer um comando não vazio")
        if "$IFS" in command:
            raise ToolPolicyError("Comando bloqueado: tentativa de bypass com $IFS")
        if _DENYLIST_REGEX.search(command):
            raise ToolPolicyError("Comando bloqueado pelo padrão de segurança")
        # Denylist sempre se aplica, mesmo em modo autônomo
        lowered = f" {command.lower()} "
        for pattern in self.config.shell_denylist_patterns:
            if pattern.lower() in lowered:
                raise ToolPolicyError(f"Comando bloqueado pela denylist: {pattern}")
        policy = self.config.workspace_policy
        chaining_allowed = policy is not None and policy.shell_allow_chaining
        allowlist_skipped = policy is not None and policy.shell_skip_allowlist
        if not chaining_allowed:
            self._validate_shell_operators(command)
        try:
            command_tokens = self._split_shell_commands(command)
        except Exception as exc:  # noqa: BLE001
            raise ToolPolicyError(f"Comando inválido: {command}") from exc
        self._validate_shell_redirections(command)
        if allowlist_skipped:
            return
        for tokens in command_tokens:
            first_token = self._normalize_allowed_executable(tokens[0])
            if first_token not in self.config.shell_allowlist:
                raise ToolPolicyError(f"Comando fora da allowlist: {first_token}")
            if first_token == "git" and len(tokens) > 1 and tokens[1] in {"push"}:
                raise ToolPolicyError("Comando bloqueado: git push exige confirmação forte fora do shell MCP")
            if first_token in self._FILE_PATH_CMDS:
                self._validate_shell_file_paths(tokens[1:])
            if first_token == "mkdir":
                self._validate_mkdir_args(tokens[1:])

    @staticmethod
    def _parse_shell_tree(command: str):
        """Analisa Bash com Tree-sitter; o parser nunca executa a entrada."""
        import tree_sitter_bash
        from tree_sitter import Language, Parser

        parser = Parser(Language(tree_sitter_bash.language()))
        source = command.encode("utf-8")
        tree = parser.parse(source)
        if tree.root_node.has_error:
            raise ValueError("sintaxe shell inválida")
        return source, tree

    @staticmethod
    def _node_text(source: bytes, node) -> str:
        return source[node.start_byte:node.end_byte].decode("utf-8")

    @classmethod
    def _split_shell_commands(cls, command: str) -> list[list[str]]:
        """Extrai comandos simples da CST Bash sem executar ou reescrever a entrada.

        A gramática identifica a estrutura; shlex é usado apenas para decodificar
        os argumentos de cada nó command, nunca para decidir a estrutura shell.
        Construções compostas e expansões executáveis falham fechadas.
        """
        source, tree = cls._parse_shell_tree(command)
        commands: list[list[str]] = []
        separators = {";", "&&", "||", "|", "|&"}
        forbidden_nodes = {
            "command_substitution", "process_substitution", "arithmetic_expansion",
            "heredoc_redirect", "herestring_redirect",
        }
        allowed_redirects = {">", ">>", "<", ">&", "<&", ">|", "&>"}

        def descendants(node):
            stack = list(reversed(node.children))
            while stack:
                child = stack.pop()
                yield child
                stack.extend(reversed(child.children))

        def redirect_tokens(node) -> tuple[list[str], str | None]:
            operator = next(
                (child.type for child in node.children if child.type in allowed_redirects),
                None,
            )
            if operator is None:
                raise ValueError("tipo de redirecionamento não suportado")
            destination = next(
                (
                    child for child in reversed(node.named_children)
                    if child.type != "file_descriptor"
                ),
                None,
            )
            if destination is None or destination.type not in {"word", "number", "string"}:
                raise ValueError("destino de redirecionamento inválido")
            raw_target = cls._node_text(source, destination)
            parsed_target = shlex.split(raw_target, posix=True)
            if len(parsed_target) != 1:
                raise ValueError("destino de redirecionamento inválido")
            descriptor = next(
                (cls._node_text(source, child) for child in node.children
                 if child.type == "file_descriptor"),
                "",
            )
            prefix = descriptor
            if operator in {">&", "<&"} and parsed_target[0].isdigit():
                return [f"{prefix}{operator}{parsed_target[0]}"], None
            return [f"{prefix}{operator}", parsed_target[0]], parsed_target[0]

        def add_command(node, redirects=()):
            if any(child.type == "variable_assignment" for child in descendants(node)):
                raise ValueError("atribuição de ambiente inline não suportada")
            command_name = next(
                (child for child in node.named_children if child.type == "command_name"),
                None,
            )
            if command_name is None:
                raise ValueError("comando sem executável")
            if any(child.type in forbidden_nodes or child.type in {
                "simple_expansion", "expansion", "concatenation",
            } for child in descendants(command_name)):
                raise ValueError("executável dinâmico não permitido")
            if any(child.type in forbidden_nodes for child in descendants(node)):
                raise ValueError("substituição de comando/processo não permitida")
            raw = cls._node_text(source, node)
            tokens = shlex.split(raw, posix=True)
            if not tokens:
                raise ValueError("comando vazio")
            tokens.extend(redirects)
            commands.append(tokens)

        def visit(node):
            kind = node.type
            if kind == "program":
                for child in node.children:
                    if child.type in separators or child.type in {"comment", "\n"}:
                        continue
                    visit(child)
                return
            if kind in {"pipeline", "list"}:
                for child in node.children:
                    if child.type in separators:
                        continue
                    if child.type == "&":
                        raise ValueError("execução em background não permitida")
                    visit(child)
                return
            if kind == "command":
                if any(child.type in {"file_redirect", "herestring_redirect", "heredoc_redirect"}
                       for child in node.named_children):
                    raise ValueError("redirecionamento inline não suportado")
                add_command(node)
                return
            if kind == "redirected_statement":
                body = next((child for child in node.named_children
                             if child.type != "file_redirect"), None)
                if body is None or body.type != "command":
                    raise ValueError("redirecionamento de comando composto não suportado")
                redirs: list[str] = []
                for redirect in (child for child in node.named_children
                                 if child.type == "file_redirect"):
                    tokens, _ = redirect_tokens(redirect)
                    redirs.extend(tokens)
                add_command(body, redirs)
                return
            if kind in {"comment"}:
                return
            raise ValueError(f"construção shell não suportada: {kind}")

        visit(tree.root_node)
        if not commands:
            raise ValueError("comando incompleto")
        return commands

    def _validate_shell_redirections(self, command: str) -> None:
        """Confina destinos de redirecionamento ao workspace (exceto /dev/null)."""
        source, tree = self._parse_shell_tree(command)
        stack = [tree.root_node]
        allowed_redirects = {">", ">>", "<", ">&", "<&", ">|", "&>"}
        while stack:
            node = stack.pop()
            if node.type in {"file_redirect", "herestring_redirect", "heredoc_redirect"}:
                if node.type != "file_redirect":
                    raise ToolPolicyError("Tipo de redirecionamento não permitido")
                operator = next(
                    (child.type for child in node.children if child.type in allowed_redirects),
                    None,
                )
                if operator is None:
                    raise ToolPolicyError("Tipo de redirecionamento não permitido")
                destination = next(
                    (
                        child for child in reversed(node.named_children)
                        if child.type != "file_descriptor"
                    ),
                    None,
                )
                if destination is not None and destination.type in {"word", "string"}:
                    dynamic_types = {
                        "simple_expansion", "expansion", "command_substitution",
                        "process_substitution", "concatenation",
                    }
                    descendants = list(destination.children)
                    while descendants:
                        child = descendants.pop()
                        if child.type in dynamic_types:
                            raise ToolPolicyError(
                                "Destino de redirecionamento dinâmico não permitido"
                            )
                        descendants.extend(child.children)
                    raw_target = self._node_text(source, destination)
                    try:
                        parsed_target = shlex.split(raw_target, posix=True)
                    except ValueError as exc:
                        raise ToolPolicyError(
                            "Destino de redirecionamento inválido"
                        ) from exc
                    if len(parsed_target) != 1:
                        raise ToolPolicyError("Destino de redirecionamento inválido")
                    raw_path = parsed_target[0]
                    if raw_path != "/dev/null":
                        candidate = Path(raw_path).expanduser()
                        if not candidate.is_absolute():
                            candidate = self.workspace.cwd / candidate
                        if not is_path_inside(candidate.resolve(), self.workspace.cwd):
                            raise ToolPolicyError(
                                f"Destino de redirecionamento fora do workspace: {raw_path}"
                            )
            stack.extend(node.children)

    def _normalize_allowed_executable(self, first_token: str) -> str:
        """Normaliza executáveis relativos/absolutos dentro da workspace para allowlist.

        Permite chamar caminhos como `.venv/bin/pytest` ou
        `/workspace/.venv/bin/python` quando o basename está na allowlist e o
        executável resolvido permanece dentro do workspace. Isso mantém o
        confinement de path sem obrigar o agente a depender do PATH herdado pelo
        processo do Quimera.
        """

        if "/" not in first_token:
            return first_token
        candidate = Path(first_token).expanduser()
        if not candidate.is_absolute():
            candidate = self.workspace.cwd / candidate
        resolved_parent = candidate.parent.resolve()
        if not is_path_inside(resolved_parent, self.workspace.cwd):
            raise ToolPolicyError(f"Executável fora do workspace: {first_token}")
        return candidate.name

    def _validate_shell_operators(self, command: str) -> None:
        """Bloqueia operadores reais de shell, mas ignora caracteres dentro de quotes.

        A validação anterior baseada em tokens de `shlex.split` deixava passar
        operadores grudados (`echo ok;cat`). Um scan lexical simples preserva
        a distinção necessária: operadores fora de aspas são bloqueados, mas um
        ponto-e-vírgula dentro de `python -c 'print(1); print(2)'` continua
        sendo apenas conteúdo do argumento.
        """

        quote: str | None = None
        escaped = False
        index = 0
        while index < len(command):
            char = command[index]
            if escaped:
                escaped = False
                index += 1
                continue
            if char == "\\":
                escaped = True
                index += 1
                continue
            if quote is not None:
                if char == quote:
                    quote = None
                index += 1
                continue
            if char in {"'", '"'}:
                quote = char
                index += 1
                continue
            if char == "`":
                raise ToolPolicyError("Comando bloqueado: operador de encadeamento proibido: '`'")
            if command.startswith("$(", index):
                raise ToolPolicyError("Comando bloqueado: operador de encadeamento proibido: '$('")
            match = self._SHELL_OPERATOR_PATTERN.match(command, index)
            if match:
                raise ToolPolicyError(
                    f"Comando bloqueado: operador de encadeamento proibido: '{match.group(0)}'"
                )
            index += 1

    def _validate_mkdir_args(self, args: list[str]) -> None:
        """Valida mkdir como mutação restrita ao workspace e sem flags perigosas."""
        paths: list[str] = []
        parse_flags = True
        for arg in args:
            if parse_flags and arg == "--":
                parse_flags = False
                continue
            if parse_flags and arg.startswith("-"):
                if arg not in self._MKDIR_ALLOWED_FLAGS:
                    raise ToolPolicyError(f"Flag não permitida para mkdir: {arg}")
                continue
            paths.append(arg)
        if not paths:
            raise ToolPolicyError("mkdir requer ao menos um diretório")
        for raw_path in paths:
            candidate = Path(raw_path).expanduser()
            if not candidate.is_absolute():
                candidate = self.workspace.cwd / candidate
            resolved = candidate.resolve()
            if not is_path_inside(resolved, self.workspace.cwd):
                raise ToolPolicyError(f"Caminho fora do workspace: {raw_path}")

    def _validate_shell_file_paths(self, args: list[str]) -> None:
        """Valida que paths absolutos em argumentos de comandos de leitura ficam dentro do workspace."""
        for arg in args:
            expanded = Path(arg).expanduser()
            if not expanded.is_absolute():
                continue
            resolved = expanded.resolve()
            from ..policy import is_path_inside
            if not is_path_inside(resolved, self.workspace.cwd):
                raise ToolPolicyError(f"Caminho fora do workspace: {arg}")


def register(registry, policy, config) -> ShellTool:
    """Registra todas as tools shell no registry e a validação na policy."""
    shell_tool = ShellTool(config)
    shell_validator = ShellToolValidator(config)
    _SHELL_TOOL_NAMES = [
        'run_shell',
        'exec_command',
        'write_stdin',
        'poll_command_session',
        'close_command_session',
    ]
    for name in _SHELL_TOOL_NAMES:
        registry.register(name, getattr(shell_tool, name))
    policy.register_tool_validator(_SHELL_TOOL_NAMES, shell_validator)
    return shell_tool
