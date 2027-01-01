"""Watchdog de subprocess unificado para modos silencioso e ao vivo."""
import itertools
import logging
import queue
import threading
import time

from quimera.agents.signal_guard import terminate_process_group
from quimera.agents.text_filters import _RATE_LIMIT_YIELD_SECONDS, _is_rate_limit_signal
from quimera.config import DEFAULT_MAX_AGENT_EXECUTION_SECONDS

_logger = logging.getLogger(__name__)

MAX_WALL_CLOCK_SECONDS = DEFAULT_MAX_AGENT_EXECUTION_SECONDS


class ProcessRunner:
    """Gerencia o loop de watchdog de um subprocess já iniciado.

    Suporta dois modos via parâmetro ``log_queue``:
    - **Silencioso** (``log_queue=None``): detecta rate limit acumulando stderr;
      não renderiza output ao vivo.
    - **Ao vivo** (``log_queue`` fornecido): drena a fila em cada iteração,
      chamando ``on_item(stream_type, line)`` para cada entrada.
    """

    COMPLETED = "completed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    RATE_LIMIT = "rate_limit"
    WALL_TIMEOUT = "wall_timeout"

    def __init__(
        self,
        proc,
        stdout_thread: threading.Thread,
        stderr_thread: threading.Thread,
        result_holder: dict,
        cancel_event: threading.Event,
        idle_timeout,
        max_wall_clock: float | None = MAX_WALL_CLOCK_SECONDS,
        pause_idle_if=None,
        watch_stderr_rate_limit: bool = True,
    ):
        """``watch_stderr_rate_limit=False`` para CLIs que relatam o rate limit no
        stream de eventos: uma linha de stderr não aborta a run."""
        self.proc = proc
        self.stdout_thread = stdout_thread
        self.stderr_thread = stderr_thread
        self.result_holder = result_holder
        self._cancel_event = cancel_event
        self._idle_timeout = idle_timeout
        self._max_wall_clock = max_wall_clock
        self._pause_idle_if = pause_idle_if
        self.watch_stderr_rate_limit = watch_stderr_rate_limit
        self.rate_limit_detected = False
        self.rate_limit_detected_at: float | None = None
        self._rate_limit_detected_monotonic_at: float | None = None
        self._rate_checked = 0
        self._last_stdout_time = time.monotonic()
        # Inicializa coerente com o holder para não tratar estado pré-existente
        # como atividade nova (ex.: holder reaproveitado ou pré-populado).
        # Usa stdout_activity (contador monotônico) quando presente no holder;
        # holders legados sem a chave usam stdout_total como fallback. Não
        # injetamos a chave aqui para preservar o fallback em holders legados.
        self._last_stdout_total = int(result_holder.get("stdout_total", 0) or 0)
        self._last_stdout_activity = int(result_holder.get("stdout_activity", 0) or 0)

    def notify_rate_limit(self) -> None:
        """Registra detecção de rate limit (pode ser chamado externamente em modo ao vivo)."""
        self.rate_limit_detected = True
        if self.rate_limit_detected_at is None:
            self.rate_limit_detected_at = time.time()
        if self._rate_limit_detected_monotonic_at is None:
            self._rate_limit_detected_monotonic_at = time.monotonic()

    def _check_rate_limit_silent(self) -> None:
        """Verifica novos itens de stderr por sinais de rate limit (modo silencioso)."""
        if not self.watch_stderr_rate_limit:
            return
        current_stderr = self.result_holder["stderr"]
        for line in itertools.islice(current_stderr, self._rate_checked, None):
            if _is_rate_limit_signal(line):
                self.notify_rate_limit()
        self._rate_checked = len(current_stderr)

    def _check_timeout(self, elapsed: int, now: float):
        """Retorna a razão de término por timeout, ou None se ainda dentro do limite.

        O timeout é baseado em **silêncio** (sem stdout), não em tempo de parede:
        dispara se o agente ficar sem produzir stdout além do limite configurado.
        """
        if self._idle_timeout is None or self._idle_timeout <= 0:
            return None
        if callable(self._pause_idle_if):
            try:
                if self._pause_idle_if():
                    # Enquanto houver trabalho externo pendente, o agente pode ficar
                    # silencioso legitimamente; reseta o relógio de idle.
                    self._last_stdout_time = now
                    return None
            except Exception:
                _logger.exception("pause_idle_if callback failed")
        if self.rate_limit_detected and self._rate_limit_detected_monotonic_at is not None:
            if now - self._rate_limit_detected_monotonic_at > _RATE_LIMIT_YIELD_SECONDS:
                return self.RATE_LIMIT
        else:
            silent_duration = now - self._last_stdout_time
            if silent_duration > self._idle_timeout:
                return self.TIMEOUT
        return None

    def watch(self, log_queue=None, on_item=None, on_tick=None) -> str:
        """Loop de watchdog unificado.

        Parâmetros
        ----------
        log_queue:
            Fila de saída ao vivo (``queue.Queue``). Se ``None``, modo silencioso.
        on_item:
            Callback ``(stream_type: str, line: str) -> None`` para cada item da fila
            (somente relevante quando ``log_queue`` é fornecido).
        on_tick:
            Callback ``(elapsed: int) -> None`` chamado a cada iteração do loop.

        Retorna
        -------
        Uma das constantes: ``COMPLETED``, ``CANCELLED``, ``TIMEOUT``, ``RATE_LIMIT``.

        Uma exceção vinda dos callbacks propaga para o chamador, mas nunca
        deixa o subprocesso órfão: o grupo de processos é terminado antes.
        """
        try:
            return self._watch_loop(log_queue=log_queue, on_item=on_item, on_tick=on_tick)
        except BaseException:
            terminate_process_group(self.proc)
            self.stdout_thread.join(2)
            self.stderr_thread.join(2)
            raise

    def _watch_loop(self, log_queue=None, on_item=None, on_tick=None) -> str:
        start_time = time.monotonic()
        elapsed = 0
        last_tick_elapsed = None
        self._rate_checked = 0

        def _threads_active() -> bool:
            active = self.stdout_thread.is_alive() or self.stderr_thread.is_alive()
            if log_queue is not None:
                active = active or not log_queue.empty()
            return active

        while _threads_active():
            # Drena fila em modo ao vivo
            if log_queue is not None and on_item is not None:
                while not log_queue.empty():
                    try:
                        stream_type, line = log_queue.get_nowait()
                        on_item(stream_type, line)
                    except queue.Empty:
                        break

            # Verifica cancelamento pelo usuário
            if self._cancel_event.is_set():
                terminate_process_group(self.proc)
                self.stdout_thread.join(2)
                self.stderr_thread.join(2)
                return self.CANCELLED

            # Detecta nova atividade de stdout para resetar o timer de idle.
            # Prefere o contador monotônico stdout_activity quando a chave
            # existe (nunca diminui, mesmo com eviction do buffer limitado).
            # Fallback legado: stdout_total, para result_holders antigos.
            if (
                "stdout_activity" in self.result_holder
                and self.result_holder["stdout_activity"] is not None
            ):
                current_activity = self.result_holder["stdout_activity"]
                if current_activity != self._last_stdout_activity:
                    self._last_stdout_time = time.monotonic()
                    self._last_stdout_activity = current_activity
            else:
                current_total = self.result_holder.get("stdout_total", 0)
                if current_total != self._last_stdout_total:
                    self._last_stdout_time = time.monotonic()
                    self._last_stdout_total = current_total

            # Em modo silencioso, detecta rate limit no stderr acumulado
            if log_queue is None:
                self._check_rate_limit_silent()

            time.sleep(0.2)
            now = time.monotonic()
            elapsed = int(now - start_time)

            if on_tick is not None and elapsed != last_tick_elapsed:
                on_tick(elapsed)
                last_tick_elapsed = elapsed

            if self._max_wall_clock is not None and elapsed > self._max_wall_clock:
                _logger.warning(
                    "wall-clock timeout after %ds (limit %ss)", elapsed, self._max_wall_clock,
                )
                terminate_process_group(self.proc)
                self.stdout_thread.join(2)
                self.stderr_thread.join(2)
                return self.WALL_TIMEOUT

            reason = self._check_timeout(elapsed, now)
            if reason is not None:
                terminate_process_group(self.proc)
                self.stdout_thread.join(2)
                self.stderr_thread.join(2)
                return reason

        self.stdout_thread.join()
        self.stderr_thread.join()

        # Drena itens restantes da fila após threads encerrarem
        if log_queue is not None and on_item is not None:
            while not log_queue.empty():
                try:
                    stream_type, line = log_queue.get_nowait()
                    on_item(stream_type, line)
                except queue.Empty:
                    break

        return self.COMPLETED
