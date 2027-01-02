"""Componentes de `quimera.runtime.tools.files`."""
from __future__ import annotations

import logging
import ast
import fnmatch
import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from ..config import ToolRuntimeConfig
from ..models import ToolCall, ToolResult
from ..policy import ToolPolicyError, is_path_inside
from ..read_ledger import (
    FileFingerprint,
    evaluate_read_guard,
    get_read_ledger,
    ledger_scope_from_call,
)
from .base import ToolBase, ValidatableTool

sh: Any
try:
    import sh as _sh_module
except ImportError:  # sh is optional on platforms where it is unavailable.
    sh = None
else:
    sh = _sh_module

_logger = logging.getLogger("quimera.staging")
_thread_local = threading.local()
_WRITE_FILE_MODES = frozenset({"overwrite", "append", "create"})
_FILE_TOOL_NAMES = [
    "list_files",
    "read_file",
    "write_file",
    "replace_text",
    "remove_file",
    "grep_search",
    "inspect_symbols",
]
_DEFAULT_GREP_EXCLUDED_DIRS = frozenset({
    ".git",
    ".hg",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".svn",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "venv",
})


def get_staging_root() -> Path | None:
    """Retorna o diretório staging ativo da thread atual, ou None."""
    return getattr(_thread_local, "staging_root", None)


def set_staging_root(path: Path | None) -> None:
    """Define o diretório staging para isolar operações de arquivo na thread atual."""
    _thread_local.staging_root = path
    if path:
        _logger.debug("staging initialized: %s (thread=%s)", path, threading.current_thread().name)
    else:
        _logger.debug("staging cleared (thread=%s)", threading.current_thread().name)


_SYMBOL_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _symbol_kind(node: ast.AST) -> str:
    """Rótulo do símbolo AST ('class', 'def' ou 'async def')."""
    if isinstance(node, ast.ClassDef):
        return "class"
    if isinstance(node, ast.AsyncFunctionDef):
        return "async def"
    return "def"


def _iter_scope_symbols(node: ast.AST):
    """Itera defs/classes do escopo imediato, atravessando blocos como if/try/with."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _SYMBOL_DEF_NODES):
            yield child
        elif isinstance(child, ast.stmt):
            yield from _iter_scope_symbols(child)


def _collect_scope_symbols(node: ast.AST, *, depth: int, rendered: list[str]) -> list[dict]:
    """Coleta símbolos recursivamente, renderizando com indentação por nível."""
    symbols: list[dict] = []
    for child in _iter_scope_symbols(node):
        kind = _symbol_kind(child)
        symbol = {"kind": kind, "name": child.name, "line": child.lineno}
        rendered.append(f"{'  ' * depth}{kind} {child.name}:{child.lineno}")
        children = _collect_scope_symbols(child, depth=depth + 1, rendered=rendered)
        if children:
            symbol["children"] = children
        if kind == "class":
            symbol["methods"] = [c for c in children if c["kind"] != "class"]
        symbols.append(symbol)
    return symbols


class FileTools(ToolBase):
    """Ferramentas de manipulação de arquivos com confinamento ao workspace e staging."""

    def __init__(self, config: ToolRuntimeConfig) -> None:
        """Inicializa uma instância de FileTools."""
        super().__init__(config)
        self._read_ledger = get_read_ledger()

    def _require_prior_read(
        self,
        call: ToolCall,
        path: Path,
        display_path: str,
    ) -> tuple[ToolResult | None, str]:
        """Aplica enforce/warn/off e devolve erro ou aviso para o sucesso."""
        mode = self.config.read_before_edit
        if mode == "off":
            return None, ""

        decision = evaluate_read_guard(call, path, display_path=display_path)
        if decision.allowed:
            return None, ""
        if mode == "warn":
            return None, f"[aviso read-before-edit] {decision.message}"
        return ToolResult(
            ok=False,
            tool_name=call.name,
            error=decision.message,
            data=decision.data,
        ), ""

    @staticmethod
    def _content_with_warning(content: str, warning: str) -> str:
        return f"{warning}\n{content}" if warning else content

    def _record_current_file(self, call: ToolCall, path: Path) -> None:
        self._read_ledger.record(ledger_scope_from_call(call), path)

    def _is_allowed_path(self, path: Path) -> bool:
        """Retorna True quando o path está em staging ou em algum root permitido."""
        staging = get_staging_root()
        if staging and path.is_relative_to(staging):
            return True
        return any(path.is_relative_to(allowed) for allowed in self.config.read_roots())

    def _resolve(self, raw_path: str) -> Path:
        """Resolve resolve."""
        normalized = raw_path.lstrip("/") or "."
        staging = get_staging_root()
        base = staging if staging else self.workspace.cwd
        path = (base / normalized).resolve()

        if self._is_allowed_path(path):
            return path

        raise ValueError(f"Path fora da workspace: {raw_path}")

    def _resolve_mutable_path(self, raw_path: str) -> Path:
        """Resolve path para operações que alteram arquivos.

        Leituras podem usar allowed_read_roots, mas escrita e remoção ficam
        restritas à workspace ou ao staging ativo. Isso mantém autonomia total
        no projeto sem transformar roots somente-leitura em superfície mutável.
        """
        normalized = raw_path.lstrip("/") or "."
        staging = get_staging_root()
        base = staging if staging else self.workspace.cwd
        path = (base / normalized).resolve()

        if staging and is_path_inside(path, staging):
            return path
        if is_path_inside(path, self.workspace.cwd):
            return path

        raise ValueError(f"Path fora da workspace: {raw_path}")

    def list_files(self, call: ToolCall) -> ToolResult:
        """Lista arquivos e diretórios em um caminho dentro do workspace."""
        staging = get_staging_root()
        workspace = self.workspace.cwd
        raw_path = call.arguments.get("path", ".")

        path = self._resolve(raw_path)

        base = path

        staging_check: Path | None = None
        if staging and base != staging and path.is_relative_to(workspace):
            staging_check = staging / (raw_path.lstrip("/") or ".")

        if not base.exists() and not (staging_check is not None and staging_check.exists()):
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error=f"Diretório não encontrado: {raw_path}",
            )
        if base.exists() and not base.is_dir():
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error=f"Não é um diretório: {raw_path}",
            )

        all_names: dict[str, tuple[Path, bool]] = {}

        if base.exists():
            for item in base.iterdir():
                all_names[item.name] = (item, item.is_dir())

        if staging_check is not None and staging_check.is_dir():
            for item in staging_check.iterdir():
                all_names[item.name] = (item, item.is_dir())

        entries = []
        for name, (item, is_dir) in sorted(all_names.items(), key=lambda x: (not x[1][1], x[0].lower())):
            suffix = "/" if is_dir else ""
            entries.append(f"{name}{suffix}")

        return ToolResult(ok=True, tool_name=call.name, content="\n".join(entries))

    def read_file(self, call: ToolCall) -> ToolResult:
        """Lê arquivo, com suporte a range de linhas."""
        staging = get_staging_root()
        raw_path = call.arguments["path"]
        start_line = call.arguments.get("start_line")
        end_line = call.arguments.get("end_line")

        if staging:
            staging_path = (staging / raw_path.lstrip("/")).resolve()
            if staging_path.is_relative_to(staging) and staging_path.exists():
                path = staging_path
            else:
                # Fall back to the real workspace when staging is active but does
                # not contain the requested file.
                workspace_path = (self.workspace.cwd / (raw_path.lstrip("/") or ".")).resolve()
                if not workspace_path.is_relative_to(self.workspace.cwd):
                    raise ValueError(f"Path fora da workspace: {raw_path}")
                path = workspace_path
        else:
            path = self._resolve(raw_path)

        with path.open("rb") as fh:
            before = FileFingerprint.from_stat(os.fstat(fh.fileno()))
            data = fh.read()
            after = FileFingerprint.from_stat(os.fstat(fh.fileno()))
        if before != after:
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error=(
                    f"read_file: '{raw_path}' mudou durante a leitura. "
                    "Releia o arquivo antes de editar."
                ),
                data={"path": str(path), "reason": "changed_during_read"},
            )
        binary = b"\x00" in data
        text = ""
        if not binary:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                binary = True
        if binary:
            self._read_ledger.record(
                ledger_scope_from_call(call),
                path,
                fingerprint=after,
            )
            return ToolResult(
                ok=True,
                tool_name=call.name,
                content=(
                    f"[arquivo binário: {len(data)} bytes; conteúdo não exibido como texto]"
                ),
                data={
                    "path": str(path),
                    "binary": True,
                    "size": len(data),
                    "start_line": 0,
                    "end_line": 0,
                    "total_lines": 0,
                    "truncated": False,
                },
            )
        all_lines = text.splitlines(keepends=True)
        total_lines = len(all_lines)
        selected_start_line = 1 if total_lines else 0
        selected_end_line = total_lines

        if start_line is not None or end_line is not None:
            lines = all_lines
            total = total_lines
            start = (int(start_line) - 1) if start_line is not None else 0
            end = int(end_line) if end_line is not None else total
            if start < 0:
                start = 0
            if end > total:
                end = total
            if start >= end:
                return ToolResult(
                    ok=False,
                    tool_name=call.name,
                    error=f"Intervalo inválido: start_line={start_line}, end_line={end_line}. "
                          f"Arquivo tem {total} linhas.",
                )
            text = "".join(lines[start:end])
            selected_start_line = start + 1
            selected_end_line = end

        truncated = len(text) > self.config.max_file_read_chars
        text = text[: self.config.max_file_read_chars]
        self._read_ledger.record(
            ledger_scope_from_call(call),
            path,
            fingerprint=after,
        )
        return ToolResult(
            ok=True,
            tool_name=call.name,
            content=text,
            truncated=truncated,
            data={
                "path": str(path),
                "start_line": selected_start_line,
                "end_line": selected_end_line,
                "total_lines": total_lines,
                "truncated": truncated,
            },
        )

    def write_file(self, call: ToolCall) -> ToolResult:
        """Escreve conteúdo em um arquivo com modos overwrite, append ou create."""
        path = self._resolve_mutable_path(call.arguments["path"])
        mode = str(call.arguments.get("mode", "overwrite"))
        if mode not in _WRITE_FILE_MODES:
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error=f"write_file: mode inválido: {mode!r} (use overwrite, append ou create)",
            )
        content = str(call.arguments["content"])
        replace_existing = bool(call.arguments.get("replace_existing", False))
        if mode == "create" and path.exists():
            return ToolResult(ok=False, tool_name=call.name, error=f"Arquivo já existe: {path}")
        if mode == "overwrite" and path.exists() and not replace_existing:
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error=(
                    "write_file não pode sobrescrever arquivo existente sem replace_existing=true; "
                    "para edições parciais use apply_patch"
                ),
            )
        warning = ""
        if mode in ("overwrite", "append") and path.exists():
            blocked, warning = self._require_prior_read(
                call, path, str(call.arguments["path"]),
            )
            if blocked is not None:
                return blocked
        path.parent.mkdir(parents=True, exist_ok=True)
        if mode == "append":
            with path.open("a", encoding="utf-8") as fh:
                fh.write(content)
        else:
            path.write_text(content, encoding="utf-8")
        self._record_current_file(call, path)
        return ToolResult(
            ok=True,
            tool_name=call.name,
            content=self._content_with_warning(f"Arquivo salvo: {path}", warning),
        )

    def replace_text(self, call: ToolCall) -> ToolResult:
        """Substitui texto literal em um arquivo com contagem exata de ocorrências."""
        raw_path = call.arguments["path"]
        path = self._resolve_mutable_path(raw_path)
        if not path.is_file():
            return ToolResult(ok=False, tool_name=call.name, error=f"Arquivo inválido: {raw_path}")

        old = str(call.arguments.get("old", ""))
        new = str(call.arguments.get("new", ""))
        expected_count = self._resolve_replace_count(call.arguments.get("count"))
        if not old:
            return ToolResult(ok=False, tool_name=call.name, error="replace_text requer 'old' não vazio")

        blocked, warning = self._require_prior_read(call, path, raw_path)
        if blocked is not None:
            return blocked

        text = path.read_text(encoding="utf-8")
        actual_count = text.count(old)
        if actual_count != expected_count:
            return ToolResult(
                ok=False,
                tool_name=call.name,
                error=(
                    f"replace_text encontrou {actual_count} ocorrências, "
                    f"mas esperava {expected_count}. Nenhuma alteração aplicada."
                ),
                data={"path": str(path), "occurrences": actual_count, "expected_count": expected_count},
            )

        updated = text.replace(old, new, expected_count)
        path.write_text(updated, encoding="utf-8")
        self._record_current_file(call, path)
        return ToolResult(
            ok=True,
            tool_name=call.name,
            content=self._content_with_warning(
                f"Texto substituído em: {path}", warning,
            ),
            data={"path": str(path), "occurrences": actual_count},
        )

    def remove_file(self, call: ToolCall) -> ToolResult:
        """Remove um arquivo dentro do workspace.

        Por segurança, apenas remove arquivos (não diretórios) e exige
        confirmação explícita via dry_run=False.
        """
        raw_path = call.arguments["path"]
        path = self._resolve_mutable_path(raw_path)

        dry_run = bool(call.arguments.get("dry_run", True))

        if not path.exists():
            return ToolResult(ok=False, tool_name=call.name,
                              error=f"Arquivo não encontrado: {raw_path}")

        if path.is_dir():
            return ToolResult(ok=False, tool_name=call.name,
                              error=f"remove_file não remove diretórios: {raw_path}")

        if not path.is_file():
            return ToolResult(ok=False, tool_name=call.name,
                              error=f"Caminho não é um arquivo regular: {raw_path}")

        if dry_run:
            read_hint = (
                " Leia o arquivo com read_file antes de confirmar."
                if self.config.read_before_edit != "off"
                else ""
            )
            return ToolResult(ok=True, tool_name=call.name,
                              content=f"[dry-run] Removeria: {path}.{read_hint}")

        blocked, warning = self._require_prior_read(call, path, raw_path)
        if blocked is not None:
            return blocked

        try:
            path.unlink()
            self._read_ledger.forget(ledger_scope_from_call(call), path)
            return ToolResult(ok=True, tool_name=call.name,
                              content=self._content_with_warning(
                                  f"Arquivo removido: {path}", warning,
                              ))
        except OSError as exc:
            return ToolResult(ok=False, tool_name=call.name, error=str(exc))

    def grep_search(self, call: ToolCall) -> ToolResult:
        """Busca texto com ripgrep quando disponível e usa Python como fallback."""
        if sh is not None and sh.which("rg"):
            try:
                return self._grep_search_rg(call)
            except Exception as exc:  # noqa: BLE001 - preserva o fallback original
                _logger.debug("grep_search: ripgrep indisponível; usando fallback Python: %s", exc)
        return self._grep_search_python(call)

    def _grep_search_rg(self, call: ToolCall) -> ToolResult:
        """Executa ripgrep via sh e preserva o formato de saída da ferramenta."""
        staging = get_staging_root()
        workspace = self.workspace.cwd
        base = self._resolve(call.arguments.get("path", "."))
        pattern = str(call.arguments["pattern"])
        include_glob = call.arguments.get("include_glob") or call.arguments.get("glob")
        max_results = self._resolve_search_limit(call.arguments.get("max_results"))
        context_lines = self._resolve_context_lines(call.arguments.get("context_lines"))
        excluded_dirs = self._resolve_excluded_search_dirs(call.arguments.get("exclude_dirs"))
        use_regex = bool(call.arguments.get("regex", False))
        ignore_case = bool(call.arguments.get("ignore_case", False))

        search_paths = [base]
        if staging and base.is_relative_to(staging):
            workspace_base = (workspace / base.relative_to(staging)).resolve()
            if workspace_base.exists() and workspace_base != base:
                search_paths.append(workspace_base)

        results: list[str] = []
        seen_results: set[tuple[str, int, str]] = set()
        file_lines: dict[Path, list[str]] = {}
        match_count = 0
        for search_path in search_paths:
            if not search_path.exists():
                continue
            args = ["--json", "--hidden", "--no-ignore", "--color", "never"]
            for dirname in sorted(excluded_dirs):
                args.extend(["--glob", f"!**/{dirname}/**", "--glob", f"!{dirname}/**"])
            args.append("--regexp" if use_regex else "--fixed-strings")
            if ignore_case:
                args.append("--ignore-case")
            args.extend(["--", pattern, str(search_path)])
            output = sh.rg(*args, _ok_code=[0, 1])

            for raw_event in str(output).splitlines():
                event = json.loads(raw_event)
                if event.get("type") != "match":
                    continue
                data = event["data"]
                raw_file = data["path"].get("text")
                line_no = int(data["line_number"])
                line = data["lines"].get("text", "").rstrip("\r\n")
                if raw_file is None:
                    continue
                file_path = Path(raw_file)
                try:
                    resolved_file = file_path.resolve()
                except OSError:
                    continue
                if not self._is_allowed_path(resolved_file):
                    continue
                display_path = self._display_path(file_path, workspace=workspace, staging=staging)
                if include_glob and not self._matches_search_glob(display_path, include_glob):
                    continue

                match_key = (str(display_path), line_no, line)
                if match_key in seen_results:
                    continue
                match_count += 1
                if file_path not in file_lines:
                    try:
                        file_lines[file_path] = file_path.read_text(encoding="utf-8").splitlines()
                    except (OSError, UnicodeError):
                        file_lines[file_path] = [line]
                lines = file_lines[file_path]
                start = max(1, line_no - context_lines)
                end = min(len(lines), line_no + context_lines)
                for context_no in range(start, end + 1):
                    context_line = lines[context_no - 1]
                    result_key = (str(display_path), context_no, context_line)
                    if result_key in seen_results:
                        continue
                    seen_results.add(result_key)
                    results.append(f"{display_path}:{context_no}:{context_line}")
                if match_count >= max_results:
                    return ToolResult(ok=True, tool_name=call.name, content="\n".join(results), truncated=True)
        return ToolResult(ok=True, tool_name=call.name, content="\n".join(results))

    def _grep_search_python(self, call: ToolCall) -> ToolResult:
        """Implementação Python original, usada como fallback."""
        staging = get_staging_root()
        workspace = self.workspace.cwd
        raw_path = call.arguments.get("path", ".")
        base = self._resolve(raw_path)
        pattern = str(call.arguments["pattern"])
        include_glob = call.arguments.get("include_glob") or call.arguments.get("glob")
        max_results = self._resolve_search_limit(call.arguments.get("max_results"))
        context_lines = self._resolve_context_lines(call.arguments.get("context_lines"))
        excluded_dirs = self._resolve_excluded_search_dirs(call.arguments.get("exclude_dirs"))
        use_regex = bool(call.arguments.get("regex", False))
        ignore_case = bool(call.arguments.get("ignore_case", False))
        if use_regex:
            try:
                compiled = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
            except re.error as exc:
                return ToolResult(ok=False, tool_name=call.name, error=f"Regex inválida: {exc}")

            def matches(line: str) -> bool:
                return compiled.search(line) is not None
        elif ignore_case:
            needle = pattern.lower()

            def matches(line: str) -> bool:
                return needle in line.lower()
        else:
            def matches(line: str) -> bool:
                return pattern in line
        results: list[str] = []
        match_count = 0

        # We always want to search the resolved path (which might be in staging)
        search_paths = [base]

        # If we are in staging, we ALSO want to search the corresponding path in the real workspace
        if staging and base.is_relative_to(staging):
            rel = base.relative_to(staging)
            workspace_base = (workspace / rel).resolve()
            if workspace_base.exists() and workspace_base != base:
                search_paths.append(workspace_base)

        seen_results = set()
        for search_path in search_paths:
            if not search_path.exists():
                continue
            for file_path in self._iter_search_files(search_path, excluded_dirs=excluded_dirs):
                try:
                    resolved_file = file_path.resolve()
                except OSError:
                    continue
                if not self._is_allowed_path(resolved_file):
                    continue

                display_path = self._display_path(file_path, workspace=workspace, staging=staging)
                if include_glob and not self._matches_search_glob(display_path, include_glob):
                    continue

                try:
                    text = file_path.read_text(encoding="utf-8")
                except Exception as exc:  # noqa: BLE001 - arquivo ilegível fica fora da busca
                    _logger.debug("grep_search: leitura de %s falhou: %s", display_path, exc)
                    continue

                lines = text.splitlines()
                for line_no, line in enumerate(lines, start=1):
                    if matches(line):
                        match_key = (str(display_path), line_no, line)
                        if match_key in seen_results:
                            continue
                        match_count += 1
                        start = max(1, line_no - context_lines)
                        end = min(len(lines), line_no + context_lines)
                        for context_no in range(start, end + 1):
                            context_line = lines[context_no - 1]
                            res_key = (str(display_path), context_no, context_line)
                            if res_key in seen_results:
                                continue
                            seen_results.add(res_key)
                            results.append(f"{display_path}:{context_no}:{context_line}")
                        if match_count >= max_results:
                            return ToolResult(
                                ok=True,
                                tool_name=call.name,
                                content="\n".join(results),
                                truncated=True,
                            )
        return ToolResult(ok=True, tool_name=call.name, content="\n".join(results))

    def inspect_symbols(self, call: ToolCall) -> ToolResult:
        """Lista símbolos Python (incluindo aninhados) usando AST, sem executar o arquivo."""
        raw_path = call.arguments["path"]
        path = self._resolve(raw_path)
        if path.suffix != ".py" or not path.is_file():
            return ToolResult(ok=False, tool_name=call.name, error=f"Arquivo Python inválido: {raw_path}")

        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            return ToolResult(ok=False, tool_name=call.name, error=f"SyntaxError: {exc}")
        except OSError as exc:
            return ToolResult(ok=False, tool_name=call.name, error=str(exc))

        rendered: list[str] = []
        symbols = _collect_scope_symbols(tree, depth=0, rendered=rendered)

        return ToolResult(
            ok=True,
            tool_name=call.name,
            content="\n".join(rendered),
            data={"path": str(path), "symbols": symbols},
        )

    def _iter_search_files(self, search_path: Path, *, excluded_dirs: set[str]):
        """Itera arquivos pesquisáveis podando diretórios ruidosos cedo."""
        if search_path.is_file():
            yield search_path
            return
        for root, dirs, files in os.walk(search_path):
            dirs[:] = [name for name in dirs if name not in excluded_dirs]
            for name in files:
                yield Path(root) / name

    @staticmethod
    def _display_path(file_path: Path, *, workspace: Path, staging: Path | None) -> Path:
        """Normaliza o path exibido nos resultados de grep_search."""
        try:
            return file_path.relative_to(workspace)
        except ValueError:
            if staging and file_path.is_relative_to(staging):
                return file_path.relative_to(staging)
            return file_path

    @staticmethod
    def _matches_search_glob(display_path: Path, include_glob) -> bool:
        """Aplica filtro glob opcional ao path exibido."""
        patterns = include_glob if isinstance(include_glob, list) else [include_glob]
        path_text = display_path.as_posix()
        return any(fnmatch.fnmatch(path_text, str(pattern)) for pattern in patterns)

    def _resolve_search_limit(self, raw_limit) -> int:
        """Normaliza limite de resultados sem exceder a configuração global."""
        if raw_limit is None:
            return self.config.max_search_results
        try:
            requested = int(raw_limit)
        except (TypeError, ValueError):
            return self.config.max_search_results
        if requested <= 0:
            return self.config.max_search_results
        return min(requested, self.config.max_search_results)

    @staticmethod
    def _resolve_replace_count(raw_count) -> int:
        """Normaliza contagem esperada para replace_text."""
        if raw_count is None:
            return 1
        try:
            count = int(raw_count)
        except (TypeError, ValueError):
            return 1
        return max(1, count)

    @staticmethod
    def _resolve_context_lines(raw_context_lines) -> int:
        """Normaliza contexto de grep com limite conservador de segurança."""
        if raw_context_lines is None:
            return 0
        try:
            requested = int(raw_context_lines)
        except (TypeError, ValueError):
            return 0
        if requested <= 0:
            return 0
        return min(requested, 10)

    @staticmethod
    def _resolve_excluded_search_dirs(raw_exclude_dirs) -> set[str]:
        """Combina exclusões padrão com exclusões adicionais do chamador."""
        excluded = set(_DEFAULT_GREP_EXCLUDED_DIRS)
        if raw_exclude_dirs is None:
            return excluded
        if isinstance(raw_exclude_dirs, str):
            raw_items = [raw_exclude_dirs]
        else:
            raw_items = raw_exclude_dirs
        for item in raw_items:
            name = str(item).strip()
            if name:
                excluded.add(name)
        return excluded


class FileToolsValidator(ValidatableTool):
    """Validação de policy para as ferramentas de arquivo."""

    def _resolve_workspace_or_staging_path(self, raw_path: str) -> Path:
        """Resolve path no workspace e aceita também o staging root quando ativo."""
        path = self._resolve_workspace_path(raw_path)
        staging = get_staging_root()
        if staging is None:
            return path
        normalized = raw_path.lstrip("/") or "."
        staging_path = (staging / normalized).resolve()
        if is_path_inside(staging_path, staging):
            return staging_path
        return path

    def _validate_list_files(self, call: ToolCall) -> None:
        """Valida list_files."""
        self._resolve_workspace_or_staging_path(str(call.arguments.get("path", ".")))

    def _validate_read_file(self, call: ToolCall) -> None:
        """Valida read_file."""
        raw_path = call.arguments.get("path")
        if not raw_path:
            raise ToolPolicyError("read_file requer 'path'")
        workspace_path = self._resolve_workspace_path(str(raw_path))
        staging_path = self._resolve_workspace_or_staging_path(str(raw_path))
        if not workspace_path.is_file() and not staging_path.is_file():
            raise ToolPolicyError(f"Arquivo inválido para leitura: {workspace_path}")

    def _validate_write_file(self, call: ToolCall) -> None:
        """Valida write_file."""
        raw_path = call.arguments.get("path")
        if not raw_path:
            raise ToolPolicyError("write_file requer 'path'")
        path = self._resolve_workspace_or_staging_path(str(raw_path))
        if "content" not in call.arguments:
            raise ToolPolicyError("write_file requer 'content'")
        mode = str(call.arguments.get("mode", "overwrite"))
        if mode not in _WRITE_FILE_MODES:
            raise ToolPolicyError(
                f"write_file: mode inválido: {mode!r} (use overwrite, append ou create)"
            )
        replace_existing = bool(call.arguments.get("replace_existing", False))
        if mode == "overwrite" and path.exists() and not replace_existing:
            raise ToolPolicyError(
                "write_file não pode sobrescrever arquivo existente sem replace_existing=true; "
                "para edições parciais use apply_patch"
            )

    def _validate_replace_text(self, call: ToolCall) -> None:
        """Valida replace_text."""
        raw_path = call.arguments.get("path")
        if not raw_path:
            raise ToolPolicyError("replace_text requer 'path'")
        self._resolve_workspace_or_staging_path(str(raw_path))
        if not str(call.arguments.get("old", "")):
            raise ToolPolicyError("replace_text requer 'old' não vazio")
        if "new" not in call.arguments:
            raise ToolPolicyError("replace_text requer 'new'")

    def _validate_grep_search(self, call: ToolCall) -> None:
        """Valida grep_search."""
        self._resolve_workspace_or_staging_path(str(call.arguments.get("path", ".")))
        pattern = str(call.arguments.get("pattern", "")).strip()
        if not pattern:
            raise ToolPolicyError("grep_search requer um padrão não vazio")

    def _validate_inspect_symbols(self, call: ToolCall) -> None:
        """Valida inspect_symbols."""
        raw_path = call.arguments.get("path")
        if not raw_path:
            raise ToolPolicyError("inspect_symbols requer 'path'")
        self._resolve_workspace_or_staging_path(str(raw_path))

    def _validate_remove_file(self, call: ToolCall) -> None:
        """Valida remove_file."""
        raw_path = call.arguments.get("path")
        if not raw_path:
            raise ToolPolicyError("remove_file requer 'path'")
        self._resolve_workspace_or_staging_path(str(raw_path))
        dry_run = call.arguments.get("dry_run", True)
        if dry_run is not False:
            raise ToolPolicyError(
                "remove_file requer dry_run=False explícito para confirmar a remoção"
            )


def register(registry, policy, config) -> None:
    """Registra todas as ferramentas de arquivo e sua validação na policy."""
    file_tools = FileTools(config)
    file_validator = FileToolsValidator(config)
    for name in _FILE_TOOL_NAMES:
        registry.register(name, getattr(file_tools, name))
    policy.register_tool_validator(_FILE_TOOL_NAMES, file_validator)
