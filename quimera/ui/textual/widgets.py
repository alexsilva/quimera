"""Widgets Textual usados pela aplicação principal."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Callable, ClassVar, Iterable

from rich.highlighter import Highlighter
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.geometry import clamp
from textual.worker import WorkerCancelled
from textual.widgets import Header, Input, Static
from textual.widgets._header import HeaderClock, HeaderClockSpace, HeaderIcon, HeaderTitle
from textual.widgets._input import Selection

from quimera.app.completion_dropdown import CompletionDropdown, PromptHistorySuggester
from quimera.clipboard_support import ClipboardManager
from quimera.ui.textual.screenshot import feed_widget_geometry

if TYPE_CHECKING:
    from textual.visual import VisualType

logger = logging.getLogger(__name__)

_ATTACHED_IMAGE_LABEL = "🖼 imagem anexada"


class _FeedEntry(Static):
    """Slot visual substituível dentro do feed unificado."""

    def __init__(self, content, *args, **kwargs) -> None:
        super().__init__(content, *args, **kwargs)
        self._sync_tooltip(content)

    def _sync_tooltip(self, content) -> None:
        self.tooltip = getattr(content, "tooltip", None) or None

    def update(self, content="", *, layout: bool = True) -> None:
        self._sync_tooltip(content)
        super().update(content, layout=layout)

    @property
    def allow_select(self) -> bool:
        """Recusa seleção enquanto o slot está fora da árvore de widgets.

        Entre ``remove_children()`` e o reflow do compositor o slot já foi
        desanexado (``parent is None``), mas continua mapeado para cliques. Ao
        iniciar uma seleção o Textual acessa ``widget.parent.region`` e quebra
        com ``AttributeError``; recusar a seleção fecha essa janela.
        """
        return super().allow_select and self.is_attached


class _UnifiedFeed(VerticalScroll, can_focus=True):
    """Feed rolável cujos itens podem ser atualizados sem reescrever o histórico."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._entry_widgets: list[_FeedEntry] = []
        self._entry_tokens: list[int] = []
        self._last_clamp_by_reactive: dict[str, tuple] = {}

    def on_mount(self) -> None:
        # Âncora nativa: o compositor recola o scroll no fim no mesmo frame em
        # que a altura do conteúdo muda, sem frame intermediário defasado.
        # Rolar para cima solta a âncora; voltar ao fim reengata sozinho.
        self.anchor()

    def on_resize(self, event) -> None:
        """Registra o reflow do feed no audit de render (``tui_resize``).

        O Resize do widget chega depois do layout, com ``container_size`` e
        as regiões dos slots já novas: é o ponto certo para descrever a
        janela após o teclado virtual aparecer ou sumir. (O Resize do App
        chega antes do reflow e descreveria a janela anterior.)
        """
        try:
            app = self.app
            audit_event = getattr(app, "audit_event", None)
            terminal = app.size
        except Exception as exc:
            logger.debug("on_resize: app ou geometria indisponível: %s", exc)
            return
        if not callable(audit_event):
            return
        try:
            audit_event(
                "tui_resize",
                width=int(terminal.width),
                height=int(terminal.height),
                **feed_widget_geometry(self),
            )
        except Exception:
            logger.debug("Falha ao registrar resize do feed", exc_info=True)

    def set_reactive(self, reactive, value) -> None:
        """Clampa o scroll vertical que o compositor grava sem validar.

        Com o feed ancorado, o compositor do Textual recola o scroll no fim a
        cada reflow calculando ``fundo_do_conteúdo - altura_do_container`` e
        gravando o resultado com ``set_reactive``, que pula ``validate_scroll_y``.
        Quando o conteúdo é mais baixo que a janela (logo após o boot, depois
        de ``/clear`` ou quando o terminal cresce ao ocultar o teclado virtual),
        o valor sai negativo e o conteúdo inteiro desce: o cabeçalho fica colado
        ao fundo do feed, com espaço vazio em cima. Corrigir depois não adianta,
        porque o reflow seguinte recalcula e grava o negativo de novo. Clampar
        no ponto de escrita mantém a âncora nativa e o conteúdo no topo.

        Verificado no Textual 8.2.8 (e ainda assim no ``main`` do upstream em
        2026-10): se o compositor passar a validar o valor, este override vira
        código morto e pode sair; os testes de regressão acusam se faltar.
        """
        if reactive.name in ("scroll_y", "scroll_target_y"):
            if value < 0:
                self._audit_scroll_clamp(reactive.name, value)
                value = 0
            else:
                self._last_clamp_by_reactive.pop(reactive.name, None)
        super().set_reactive(reactive, value)

    def _audit_scroll_clamp(self, name: str, value) -> None:
        """Deixa o clamp visível no audit de render (``tui_scroll_clamped``).

        O compositor regrava o mesmo negativo a cada reflow enquanto o
        conteúdo for mais baixo que a janela; por reactive, só a primeira
        ocorrência de cada geometria vai para o log, até um valor válido ser
        escrito de novo.
        """
        try:
            signature = (
                int(value),
                int(self.container_size.height),
                int(self.virtual_size.height),
                len(self.children),
            )
        except Exception as exc:
            logger.debug("_audit_scroll_clamp: geometria indisponível: %s", exc)
            return
        if self._last_clamp_by_reactive.get(name) == signature:
            return
        self._last_clamp_by_reactive[name] = signature
        try:
            audit_event = getattr(self.app, "audit_event", None)
        except Exception as exc:
            logger.debug("_audit_scroll_clamp: app indisponível: %s", exc)
            return
        if not callable(audit_event):
            return
        try:
            audit_event(
                "tui_scroll_clamped",
                reactive=name,
                value=signature[0],
                container_height=signature[1],
                virtual_height=signature[2],
                slots=signature[3],
            )
        except Exception:
            logger.debug("Falha ao registrar clamp de scroll", exc_info=True)

    def sync_entries(
        self,
        entries: Iterable[tuple[int, bool, VisualType, bool]],
        *,
        force: bool = False,
    ) -> None:
        """Reconcilia slots por posição, preservando widgets já montados."""
        desired = list(entries)
        shared = min(len(desired), len(self._entry_widgets))

        for index in range(shared):
            token, transient, renderable, compact = desired[index]
            widget = self._entry_widgets[index]
            if force or transient or token != self._entry_tokens[index]:
                widget.update(renderable)
            # O scrollback normalmente mantém a mesma classe por toda a run.
            # Evita validar identificadores CSS de cada slot a cada rajada.
            if widget.has_class("-compact") != compact:
                widget.set_class(compact, "-compact")
            self._entry_tokens[index] = token

        if len(desired) < len(self._entry_widgets):
            removed = self._entry_widgets[len(desired):]
            self.remove_children(removed)
            del self._entry_widgets[len(desired):]
            del self._entry_tokens[len(desired):]
        elif len(desired) > len(self._entry_widgets):
            new_widgets = [
                _FeedEntry(
                    renderable,
                    classes="feed-entry -compact" if compact else "feed-entry",
                )
                for _, _, renderable, compact in desired[len(self._entry_widgets):]
            ]
            self.mount(*new_widgets)
            self._entry_widgets.extend(new_widgets)
            self._entry_tokens.extend(
                token for token, _, _, _ in desired[len(self._entry_tokens):]
            )

    def update_entry(self, index: int, token: int, renderable: VisualType) -> bool:
        """Atualiza um slot existente quando a identidade ainda coincide."""
        if not 0 <= index < len(self._entry_widgets):
            return False
        if self._entry_tokens[index] != token:
            return False
        self._entry_widgets[index].update(renderable)
        return True

    def scroll_to_token(self, token: int) -> bool:
        """Rola até o slot com a identidade ``token``, alinhando o topo dele.

        Solta a âncora como qualquer rolagem do usuário: quem pediu para ver
        um turno está lendo, não acompanhando o fim.
        """
        try:
            index = self._entry_tokens.index(token)
        except ValueError:
            return False
        self.scroll_to_widget(self._entry_widgets[index], animate=False, top=True, immediate=True)
        return True


class _PrefixDimHighlighter(Highlighter):
    """Aplica estilo dim ao prefixo fixo do input."""

    def __init__(self, get_prefix_len: Callable[[], int]) -> None:
        self._get_prefix_len = get_prefix_len

    def highlight(self, text: Text) -> None:
        n = self._get_prefix_len()
        if n > 0:
            text.stylize("dim", 0, n)


class _CompletionInput(Input):
    """Input com prefixo fixo (>>>: ), autocomplete inline e histórico."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "escape", "Fechar popup"),
        Binding("ctrl+v", "paste_clipboard", "Colar clipboard"),
        Binding("f8", "paste_clipboard", "Colar clipboard"),
        Binding("ctrl+u", "delete_left_all", "Limpar linha"),
        Binding("ctrl+k", "delete_right_all", "Apagar até fim"),
    ]

    def __init__(
        self,
        *args,
        prefix: str = ">>>: ",
        clipboard_paste_handler: Callable[[], str | None] | None = None,
        **kwargs,
    ):
        self._prefix = prefix
        self._clipboard_paste_handler = clipboard_paste_handler
        kwargs["value"] = self._value_with_prefix(str(kwargs.get("value", prefix) or ""))
        kwargs.setdefault("select_on_focus", False)
        kwargs.setdefault("highlighter", _PrefixDimHighlighter(lambda: len(self._prefix)))
        super().__init__(*args, **kwargs)
        self._prompt_history: list[str] = []
        self._history_index = 0
        self._saved_draft = ""
        self._clipboard_manager = ClipboardManager()
        self._attached_image_placeholders: dict[str, str] = {}
        self._attached_image_counter = 0
        self.suggester = PromptHistorySuggester(lambda: self._prompt_history)

    @property
    def user_value(self) -> str:
        """Texto digitado pelo usuário, sem o prefixo."""
        v = self.value
        return v[len(self._prefix):] if v.startswith(self._prefix) else v

    def _value_with_prefix(self, value: str) -> str:
        """Retorna `value` com o prefixo visual fixo garantido."""
        text = str(value or "")
        return text if text.startswith(self._prefix) else f"{self._prefix}{text}"

    def _history_entry_value(self, value: str) -> str:
        """Normaliza item de histórico para armazenar só texto do usuário."""
        text = str(value or "")
        for candidate in (self._prefix, ">>>: ", ">>> "):
            if candidate and text.startswith(candidate):
                return text[len(candidate):]
        return text

    def _set_user_value(self, value: str) -> None:
        """Substitui só a parte editável, preservando o prefixo fixo."""
        self.value = f"{self._prefix}{str(value or '')}"
        self.cursor_position = len(self.value)

    def _ensure_prefixed_value(self) -> None:
        """Repara estados externos que tenham removido o prefixo do input."""
        if self.value.startswith(self._prefix):
            return
        cursor = max(0, self.cursor_position)
        self.value = self._value_with_prefix(self.value)
        self.cursor_position = min(len(self.value), len(self._prefix) + cursor)

    def _watch_value(self, value: str) -> None:
        """Mantém o prompt visual fixo mesmo quando Textual troca o valor."""
        if not str(value or "").startswith(self._prefix):
            cursor = max(0, self.cursor_position)
            self.value = self._value_with_prefix(value)
            self.cursor_position = min(len(self.value), len(self._prefix) + cursor)
            return
        super()._watch_value(value)

    @property
    def submission_value(self) -> str:
        """Texto enviado ao runtime, expandindo anexos exibidos como placeholders."""
        value = self.user_value
        for placeholder, marker in self._attached_image_placeholders.items():
            value = value.replace(placeholder, marker)
        return value

    def validate_selection(self, selection: Selection) -> Selection:
        start, end = selection
        value_length = len(self.value)
        prefix_length = len(self._prefix) if self.value.startswith(self._prefix) else 0
        return Selection(
            clamp(start, prefix_length, value_length),
            clamp(end, prefix_length, value_length),
        )

    def set_prefix(self, prefix: str) -> None:
        """Atualiza o prefixo preservando o texto já digitado."""
        user_text = self.user_value
        self._prefix = prefix
        self._set_user_value(user_text)

    def reset_to_prefix(self) -> None:
        """Limpa o input, deixando apenas o prefixo."""
        self._set_user_value("")
        self._attached_image_placeholders.clear()

    def insert_user_text(self, text: str) -> None:
        """Insere texto respeitando o prefixo fixo."""
        payload = self._prepare_insert_payload(str(text or ""))
        if not payload:
            return
        self._ensure_prefixed_value()
        if self.cursor_position < len(self._prefix):
            self.cursor_position = len(self._prefix)
        self.insert_text_at_cursor(payload)

    def _prepare_insert_payload(self, text: str) -> str:
        images = self._clipboard_manager.iter_images(text)
        if not images:
            return text
        chunks: list[str] = []
        cursor = 0
        for image in images:
            chunks.append(text[cursor:image.start])
            self._attached_image_counter += 1
            placeholder = f"{_ATTACHED_IMAGE_LABEL} {self._attached_image_counter}"
            self._attached_image_placeholders[placeholder] = image.marker
            chunks.append(placeholder)
            cursor = image.end
        chunks.append(text[cursor:])
        return "".join(chunks)

    def action_delete_left(self) -> None:
        if self.cursor_position <= len(self._prefix):
            return
        super().action_delete_left()

    def action_delete_left_word(self) -> None:
        if self.cursor_position <= len(self._prefix):
            return
        super().action_delete_left_word()

    def action_delete_left_all(self) -> None:
        right = self.value[self.cursor_position:]
        self.value = self._prefix + right
        self.cursor_position = len(self._prefix)

    def action_delete_right_all(self) -> None:
        self.value = self.value[:self.cursor_position]
        if not self.value.startswith(self._prefix):
            self.value = self._prefix

    def add_to_history(self, value: str) -> None:
        entry = self._history_entry_value(value)
        if entry:
            self._prompt_history.append(entry)
            self._history_index = 0
            self._saved_draft = ""

    def load_history(self, path: Path | None) -> None:
        """Carrega histórico persistente do input, quando disponível.

        Cada linha do arquivo é um valor JSON (string), preservando entradas
        multi-linha como um único item. Linhas que não são JSON válido são
        aceitas como texto puro, para compatibilidade com arquivos antigos.
        """
        if path is None or not path.exists():
            return
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        entries = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                value = line.removeprefix("+").strip()
            if isinstance(value, str) and value:
                entries.append(self._history_entry_value(value))
        self._prompt_history = entries[-1000:]
        self._history_index = 0
        self._saved_draft = ""

    def save_history(self, path: Path | None) -> None:
        """Persiste histórico do input para próxima sessão (uma entrada JSON por linha)."""
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            entries = [
                self._clipboard_manager.strip_markers(entry)
                for entry in self._prompt_history[-1000:]
            ]
            lines = [json.dumps(entry, ensure_ascii=False) for entry in entries]
            payload = "\n".join(lines)
            path.write_text(f"{payload}\n" if payload else "", encoding="utf-8")
        except OSError:
            return

    async def action_submit(self) -> None:
        await self._await_pending_clipboard_paste()
        dropdown = self.app.query_one(CompletionDropdown)
        selected = dropdown.get_selected()
        if selected is not None and selected.strip() != self.user_value.strip():
            self._set_user_value(f"{selected} ")
            dropdown.hide()
            return
        await super().action_submit()

    def action_escape(self) -> None:
        dropdown = self.app.query_one(CompletionDropdown)
        dropdown.hide()

    def action_paste_clipboard(self) -> None:
        logger.info("action_paste_clipboard: atalho recebido pelo Textual")
        handler = self._clipboard_paste_handler
        if not callable(handler):
            logger.info("action_paste_clipboard: sem handler configurado")
            return
        self.run_worker(
            self._paste_clipboard_from_handler(handler),
            name="clipboard-paste",
            group="clipboard",
            exclusive=True,
        )

    async def _paste_clipboard_from_handler(self, handler: Callable[[], str | None]) -> None:
        """Lê o clipboard fora do event loop para não congelar a TUI.

        A leitura chama ``subprocess`` síncrono (imagem lê todos os bytes inline);
        rodá-la via ``asyncio.to_thread`` mantém o loop da UI responsivo.
        """
        payload = await asyncio.to_thread(handler)
        logger.info("action_paste_clipboard: payload lido? %s", bool(payload))
        if payload:
            self.insert_user_text(payload)
        else:
            self.app.notify(
                "Clipboard vazio ou sem ferramenta de leitura (instale wl-clipboard ou xclip)",
                title="Colar clipboard",
                severity="warning",
            )

    async def _await_pending_clipboard_paste(self) -> None:
        workers = [
            worker
            for worker in self.workers
            if worker.group == "clipboard" and not worker.is_finished
        ]
        if not workers:
            return
        for worker in workers:
            try:
                await worker.wait()
            except WorkerCancelled:
                continue

    def key_up(self) -> None:
        dropdown = self.app.query_one(CompletionDropdown)
        if dropdown.has_options:
            dropdown.select_prev()
            return
        if not self._prompt_history:
            return
        self._ensure_prefixed_value()
        if self._history_index >= len(self._prompt_history):
            return
        if self._history_index == 0:
            self._saved_draft = self.user_value
        self._history_index += 1
        idx = len(self._prompt_history) - self._history_index
        self._set_user_value(self._prompt_history[idx])

    def key_down(self) -> None:
        dropdown = self.app.query_one(CompletionDropdown)
        if dropdown.has_options:
            dropdown.select_next()
            return
        if self._history_index == 0:
            return
        self._ensure_prefixed_value()
        self._history_index -= 1
        if self._history_index == 0:
            self._set_user_value(self._saved_draft)
        else:
            idx = len(self._prompt_history) - self._history_index
            self._set_user_value(self._prompt_history[idx])

    def key_tab(self) -> None:
        dropdown = self.app.query_one(CompletionDropdown)
        selected = dropdown.get_selected()
        if selected:
            self._set_user_value(f"{selected} ")
            dropdown.hide()
            return

class _BreadcrumbWidget(Static):
    """Breadcrumb de delegação no header."""

class _SummarySpinner(Static):
    """Indicador discreto de resumo, separado do relógio."""


class _SummaryHeader(Header):
    """Header com breadcrumb, spinner próprio antes do relógio."""

    def compose(self) -> ComposeResult:
        yield HeaderIcon().data_bind(Header.icon)
        yield HeaderTitle()
        yield _BreadcrumbWidget("", id="breadcrumb")
        yield _SummarySpinner("", id="summary-spinner")
        yield (
            HeaderClock().data_bind(Header.time_format)
            if self._show_clock
            else HeaderClockSpace()
        )
