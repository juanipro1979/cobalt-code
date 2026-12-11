"""Herramientas reales que el modelo puede invocar mediante tool calling."""

from __future__ import annotations

import difflib
import fnmatch
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from .ui import UI

IGNORED_DIRS = frozenset({
    ".git", "node_modules", "__pycache__",
    ".venv", "venv", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".next", ".turbo", ".gradle",
})
MAX_TOOL_OUTPUT = 16_000
DEFAULT_READ_LINES = 400
MAX_READ_LINES = 2_000
MAX_LINE_CHARS = 2_000
MAX_LIST_ENTRIES = 500
MAX_GREP_FILE_BYTES = 2_000_000
MAX_GREP_FILES = 20_000
MAX_SHOWN_OUTPUT_LINES = 120


# ───────────────────────── utilidades ─────────────────────────

def default_shell_name() -> str:
    return "powershell" if os.name == "nt" else "bash"


def to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "y", "si", "sí", "on")


def to_int(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def plural(count: int, singular: str, plural_form: Optional[str] = None) -> str:
    return f"{count} {singular if count == 1 else (plural_form or singular + 's')}"


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB"):
        if num < 1024:
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"


def truncate_middle(text: str, limit: int = MAX_TOOL_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - limit
    return f"{text[:half]}\n\n… [{omitted} caracteres omitidos] …\n\n{text[-half:]}"


def is_binary_file(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            return b"\0" in handle.read(8192)
    except OSError:
        return False


def read_text_any(path: Path) -> Tuple[str, str]:
    """Lee un archivo respetando sus saltos de línea. Devuelve (texto, encoding)."""
    data = path.read_bytes()
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace"), "utf-8-sig"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def write_text_any(path: Path, text: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "w", encoding=encoding, newline="") as handle:
            handle.write(text)
    except UnicodeEncodeError:
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)


def _to_crlf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


_LINE_PREFIX_RE = re.compile(r"^\s*\d+│", re.M)


def _strip_line_numbers(text: str) -> str:
    """Si el modelo copió las líneas con el prefijo 'N│' de read_file, lo quitamos."""
    lines = [line for line in text.split("\n") if line.strip()]
    if lines and all(_LINE_PREFIX_RE.match(line) for line in lines):
        return _LINE_PREFIX_RE.sub("", text)
    return text


def _find_loose(original: str, old: str) -> Optional[Tuple[int, int]]:
    """Busca `old` ignorando espacios al final de cada línea.
    Devuelve (inicio, fin) en caracteres si hay exactamente una coincidencia."""
    old_lines = [line.rstrip() for line in old.replace("\r\n", "\n").strip("\n").split("\n")]
    if not old_lines or not any(old_lines):
        return None
    original_lines = original.splitlines(keepends=True)
    stripped = [line.rstrip() for line in original_lines]
    size = len(old_lines)
    hits = [i for i in range(len(original_lines) - size + 1) if stripped[i:i + size] == old_lines]
    if len(hits) != 1:
        return None
    start = sum(len(line) for line in original_lines[:hits[0]])
    end = start + sum(len(line) for line in original_lines[hits[0]:hits[0] + size])
    return start, end


def _closest_hint(original: str, old: str, max_file_lines: int = 3000) -> str:
    """Busca el bloque más parecido a `old` para ayudar al modelo a corregirse."""
    original_lines = original.splitlines()
    old_lines = old.replace("\r\n", "\n").strip("\n").split("\n")
    size = max(1, len(old_lines))
    if not original_lines or len(original_lines) > max_file_lines:
        return ""
    target = "\n".join(line.strip() for line in old_lines)
    best_ratio, best_index = 0.0, 0
    for index in range(max(1, len(original_lines) - size + 1)):
        candidate = "\n".join(line.strip() for line in original_lines[index:index + size])
        matcher = difflib.SequenceMatcher(None, candidate, target, autojunk=False)
        if matcher.real_quick_ratio() <= best_ratio or matcher.quick_ratio() <= best_ratio:
            continue
        ratio = matcher.ratio()
        if ratio > best_ratio:
            best_ratio, best_index = ratio, index
    if best_ratio < 0.5:
        return ""
    end = min(len(original_lines), best_index + size)
    snippet = "\n".join(f"{n + 1:>5}│{original_lines[n]}" for n in range(best_index, end))
    return (
        f"\nLo más parecido ({best_ratio:.0%}) está en las líneas {best_index + 1}-{end}:\n{snippet}\n"
        "Copiá el texto exacto (sin el prefijo 'N│') y volvé a intentar."
    )


def _find_bash() -> Optional[str]:
    if os.name == "nt":
        bases = [
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs"),
        ]
        for base in bases:
            candidate = Path(base) / "Git" / "bin" / "bash.exe"
            if base and candidate.is_file():
                return str(candidate)
        return shutil.which("bash")  # puede ser WSL
    return shutil.which("bash") or shutil.which("sh")


def _fallback_encoding() -> str:
    if os.name == "nt":
        try:
            import ctypes

            return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
        except Exception:
            return "cp850"
    return "latin-1"


_FALLBACK_ENCODING = _fallback_encoding()


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(_FALLBACK_ENCODING, errors="replace")


# ───────────────────────── esquemas para el modelo ─────────────────────────

def build_tool_schemas() -> List[Dict[str, Any]]:
    shell = default_shell_name()

    def tool(name: str, description: str, properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
        parameters: Dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            parameters["required"] = required
        return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}

    return [
        tool(
            "list_dir",
            "List files and folders as a tree (skips .git, node_modules, __pycache__ and virtualenvs). "
            "Use it to explore the project structure.",
            {
                "path": {"type": "string", "description": "Folder to list, relative to the project root. Default '.'"},
                "depth": {"type": "integer", "description": "Levels to descend (1-6). Default 2."},
            },
            [],
        ),
        tool(
            "read_file",
            "Read a text file by line range. Each output line starts with 'N│' (its line number); "
            "that prefix is NOT part of the file. Reads 400 lines by default.",
            {
                "path": {"type": "string", "description": "File path relative to the project root."},
                "start_line": {"type": "integer", "description": "First line to read (1-based). Default 1."},
                "end_line": {"type": "integer", "description": "Last line to read, inclusive. Default start_line+399."},
            },
            ["path"],
        ),
        tool(
            "edit_file",
            "Edit an existing file by replacing an exact block of text. old_text must match the file exactly "
            "(same whitespace and indentation) and be unique, unless replace_all is true. Read the file first. "
            "The user sees a colored diff and must approve it.",
            {
                "path": {"type": "string", "description": "File path relative to the project root."},
                "old_text": {
                    "type": "string",
                    "description": "Exact text to replace, copied from the file without the 'N│' prefix. "
                                   "Include enough surrounding lines to make it unique.",
                },
                "new_text": {"type": "string", "description": "Text that replaces old_text."},
                "replace_all": {"type": "boolean", "description": "Replace every occurrence. Default false."},
            },
            ["path", "old_text", "new_text"],
        ),
        tool(
            "write_file",
            "Create a new file with the given content (parent folders are created). To replace an existing "
            "file entirely set overwrite=true; for partial changes use edit_file. The user must approve.",
            {
                "path": {"type": "string", "description": "File path relative to the project root."},
                "content": {"type": "string", "description": "Full content of the file."},
                "overwrite": {"type": "boolean", "description": "Allow replacing an existing file. Default false."},
            },
            ["path", "content"],
        ),
        tool(
            "run_command",
            f"Run a terminal command and return stdout, stderr and the exit code. Default shell: {shell}. "
            "It is non-interactive (no stdin) and has a timeout: do not start servers, watchers or programs "
            "that wait for input. The user must approve.",
            {
                "command": {"type": "string", "description": "The command line to run."},
                "cwd": {"type": "string", "description": "Working folder relative to the project root. Default '.'"},
                "timeout": {"type": "integer", "description": "Timeout in seconds. Default 120."},
                "shell": {
                    "type": "string",
                    "enum": ["auto", "powershell", "bash", "cmd"],
                    "description": f"Shell to use. 'auto' = {shell}.",
                },
            },
            ["command"],
        ),
        tool(
            "grep_search",
            "Search text in every file of the project (skips .git, node_modules, __pycache__ and binaries). "
            "Returns 'path:line: text' matches.",
            {
                "pattern": {"type": "string", "description": "Text to search for (or a regex if is_regex=true)."},
                "path": {"type": "string", "description": "Folder or file to search in. Default '.'"},
                "is_regex": {"type": "boolean", "description": "Treat pattern as a Python regex. Default false."},
                "case_sensitive": {"type": "boolean", "description": "Default false."},
                "include": {"type": "string", "description": "Glob filter for files, e.g. '*.py' or '*.ts,*.tsx'."},
                "max_results": {"type": "integer", "description": "Maximum matches to return. Default 100."},
            },
            ["pattern"],
        ),
    ]


# ───────────────────────── estado de la sesión ─────────────────────────

@dataclass
class SessionState:
    auto_approve: bool = False
    rejected: bool = False
    feedback: str = ""
    interrupted: bool = False
    undo_stack: List[Tuple[Path, Optional[str], str]] = field(default_factory=list)

    def reset_turn_flags(self) -> None:
        self.rejected = False
        self.feedback = ""
        self.interrupted = False


class ToolError(Exception):
    pass


@dataclass
class ExternalTool:
    """Herramienta que no es de Cobalt (MCP o skills): esquema para el modelo + función que la ejecuta."""

    schema: Dict[str, Any]
    handler: Callable[[Dict[str, Any]], str]


def kill_process_tree(process: subprocess.Popen) -> None:
    """Mata un proceso y todos sus hijos."""
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


# ───────────────────────── caja de herramientas ─────────────────────────

class Toolbox:
    def __init__(
        self,
        root: Path,
        ui: UI,
        state: SessionState,
        command_timeout: int = 120,
        secret_env_keys: Iterable[str] = (),
    ) -> None:
        self.root = root.resolve()
        self.ui = ui
        self.state = state
        self.command_timeout = command_timeout
        self.secret_env_keys: Set[str] = set(secret_env_keys)
        self._schemas = build_tool_schemas()
        self._params = {s["function"]["name"]: s["function"]["parameters"] for s in self._schemas}
        self._handlers: Dict[str, Callable[..., str]] = {
            "list_dir": self.list_dir,
            "read_file": self.read_file,
            "edit_file": self.edit_file,
            "write_file": self.write_file,
            "run_command": self.run_command,
            "grep_search": self.grep_search,
        }
        self._external: Dict[str, ExternalTool] = {}

    # ───────────── API para el agente ─────────────

    @property
    def names(self) -> Set[str]:
        return set(self._handlers) | set(self._external)

    def schemas(self) -> List[Dict[str, Any]]:
        return self._schemas + [tool.schema for tool in self._external.values()]

    def set_external_tools(self, tools: Dict[str, ExternalTool]) -> None:
        """Reemplaza las herramientas externas (MCP, skills). Nunca pisan a las propias."""
        self._external = {name: tool for name, tool in tools.items() if name not in self._handlers}

    def execute(self, name: str, arguments: Optional[Dict[str, Any]]) -> str:
        handler = self._handlers.get(name)
        if handler is None and name in self._external:
            return self._execute_external(name, arguments)
        if handler is None:
            self.ui.tool_call(name or "?")
            self.ui.tool_result("herramienta desconocida", ok=False)
            available = ", ".join(sorted(self.names))
            return f"Error: herramienta desconocida '{name}'. Disponibles: {available}."
        if arguments is None:
            self.ui.tool_call(name)
            self.ui.tool_result("argumentos con JSON inválido", ok=False)
            return "Error: los argumentos no eran JSON válido. Volvé a llamar la herramienta con un objeto JSON."
        params = self._params[name]
        clean = {k: v for k, v in arguments.items() if k in params["properties"]}
        missing = [r for r in params.get("required", []) if r not in clean]
        if missing:
            self.ui.tool_call(name)
            self.ui.tool_result(f"faltan argumentos: {', '.join(missing)}", ok=False)
            return f"Error: faltan argumentos requeridos para {name}: {', '.join(missing)}."
        try:
            return truncate_middle(handler(**clean))
        except KeyboardInterrupt:
            raise
        except ToolError as error:
            return self._fail(str(error))
        except Exception as error:  # nunca tumbar la sesión por una herramienta
            return self._fail(f"{type(error).__name__}: {error}")

    def _execute_external(self, name: str, arguments: Optional[Dict[str, Any]]) -> str:
        tool = self._external[name]
        if arguments is None:
            self.ui.tool_call(name)
            self.ui.tool_result("argumentos con JSON inválido", ok=False)
            return "Error: los argumentos no eran JSON válido. Volvé a llamar la herramienta con un objeto JSON."
        required = tool.schema["function"].get("parameters", {}).get("required", []) or []
        missing = [r for r in required if r not in arguments]
        if missing:
            self.ui.tool_call(name)
            self.ui.tool_result(f"faltan argumentos: {', '.join(missing)}", ok=False)
            return f"Error: faltan argumentos requeridos para {name}: {', '.join(missing)}."
        try:
            return truncate_middle(tool.handler(arguments))
        except KeyboardInterrupt:
            raise
        except Exception as error:
            return self._fail(f"{type(error).__name__}: {error}")

    def approve(self, question: str, target: Optional[Path] = None) -> Tuple[bool, str]:
        return self._approve(question, target)

    def rejected_message(self, feedback: str) -> str:
        return self._rejected_message(feedback)

    def undo(self) -> Optional[str]:
        if not self.state.undo_stack:
            return None
        path, previous, encoding = self.state.undo_stack.pop()
        rel = self._rel(path)
        if previous is None:
            if path.exists():
                path.unlink()
            return f"Eliminé {rel} (lo había creado Cobalt)."
        write_text_any(path, previous, encoding)
        return f"Restauré {rel} a su versión anterior."

    def run_user_command(self, command: str) -> str:
        """Comando escrito por el usuario con `!`: se ejecuta sin pedir confirmación."""
        shell_name, argv = self._shell_argv(command, "auto")
        self.ui.command_header(command, ".", shell_name)
        return self._exec(argv, self.root, self.command_timeout, command, shell_name)

    # ───────────── helpers internos ─────────────

    def _resolve(self, path: Any) -> Path:
        candidate = Path(os.path.expanduser(str(path or ".").strip() or "."))
        if not candidate.is_absolute():
            candidate = self.root / candidate
        return candidate.resolve()

    def _rel(self, path: Path) -> str:
        try:
            rel = path.resolve().relative_to(self.root).as_posix()
            return rel or "."
        except ValueError:
            return str(path)

    def _inside(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.root)
            return True
        except ValueError:
            return False

    def _fail(self, message: str) -> str:
        first_line = message.strip().splitlines()[0] if message.strip() else "error"
        self.ui.tool_result(first_line, ok=False)
        return f"Error: {message}"

    def _approve(self, question: str, target: Optional[Path] = None) -> Tuple[bool, str]:
        outside = target is not None and not self._inside(target)
        if outside:
            self.ui.warn(f"Ojo: {target} está fuera de la carpeta del proyecto.")
        if self.state.auto_approve and not outside:
            self.ui.note("aprobado automáticamente (modo auto)")
            return True, ""
        decision, feedback = self.ui.ask_approval(question)
        if decision == "auto":
            self.state.auto_approve = True
            self.ui.note("Modo auto activado: no vuelvo a preguntar en esta sesión (/auto para desactivarlo).")
            return True, ""
        if decision == "yes":
            return True, ""
        self.state.rejected = True
        if feedback:
            self.state.feedback = feedback
        return False, feedback

    @staticmethod
    def _rejected_message(feedback: str) -> str:
        message = "El usuario rechazó esta acción; no se aplicó nada."
        if feedback:
            message += f" Indicaciones del usuario: {feedback}"
        return message

    # ───────────── list_dir ─────────────

    def list_dir(self, path: str = ".", depth: Any = 2) -> str:
        depth_value = max(1, min(to_int(depth, 2), 6))
        base = self._resolve(path)
        rel = self._rel(base)
        self.ui.tool_call("list_dir", f"{rel}, depth={depth_value}")
        if not base.exists():
            return self._fail(f"{rel} no existe.")
        if base.is_file():
            self.ui.tool_result("es un archivo")
            return f"{rel} es un archivo ({human_size(base.stat().st_size)}). Usá read_file para leerlo."

        lines = [f"{rel}/"]
        counter = {"entries": 0, "truncated": False}

        def walk(directory: Path, prefix: str, level: int) -> None:
            try:
                entries = [e for e in directory.iterdir() if e.name not in IGNORED_DIRS]
            except OSError:
                lines.append(prefix + "└── [sin permiso de lectura]")
                return
            entries.sort(key=lambda e: (not e.is_dir(), e.name.lower()))
            for index, entry in enumerate(entries):
                if counter["entries"] >= MAX_LIST_ENTRIES:
                    counter["truncated"] = True
                    return
                last = index == len(entries) - 1
                branch = "└── " if last else "├── "
                counter["entries"] += 1
                if entry.is_dir():
                    if level < depth_value and not entry.is_symlink():
                        lines.append(f"{prefix}{branch}{entry.name}/")
                        walk(entry, prefix + ("    " if last else "│   "), level + 1)
                    else:
                        try:
                            inner = sum(1 for e in entry.iterdir() if e.name not in IGNORED_DIRS)
                            lines.append(f"{prefix}{branch}{entry.name}/ ({inner} elementos)")
                        except OSError:
                            lines.append(f"{prefix}{branch}{entry.name}/")
                else:
                    try:
                        size = human_size(entry.stat().st_size)
                    except OSError:
                        size = "?"
                    lines.append(f"{prefix}{branch}{entry.name} ({size})")

        walk(base, "", 1)
        if counter["truncated"]:
            lines.append(f"… listado cortado en {MAX_LIST_ENTRIES} entradas; usá una ruta más específica.")
        self.ui.tool_result(plural(counter["entries"], "entrada"))
        return "\n".join(lines)

    # ───────────── read_file ─────────────

    def read_file(self, path: str, start_line: Any = 1, end_line: Any = None) -> str:
        target = self._resolve(path)
        rel = self._rel(target)
        start = max(1, to_int(start_line, 1))
        end_requested = to_int(end_line, 0) or None
        if not target.exists():
            self.ui.tool_call("read_file", rel)
            return self._fail(f"{rel} no existe.")
        if target.is_dir():
            self.ui.tool_call("read_file", rel)
            return self._fail(f"{rel} es una carpeta; usá list_dir.")
        if is_binary_file(target):
            self.ui.tool_call("read_file", rel)
            return self._fail(f"{rel} parece un archivo binario ({human_size(target.stat().st_size)}).")

        text, _ = read_text_any(target)
        lines = text.splitlines()
        total = len(lines)
        end = end_requested if end_requested is not None else start + DEFAULT_READ_LINES - 1
        end = min(end, total, start + MAX_READ_LINES - 1)
        self.ui.tool_call("read_file", f"{rel}, líneas {start}-{max(start, end)}")
        if total == 0:
            self.ui.tool_result("archivo vacío")
            return f"{rel} está vacío."
        if start > total:
            return self._fail(f"start_line={start} supera el total de líneas ({total}).")

        width = len(str(end))
        numbered = []
        for number, line in enumerate(lines[start - 1:end], start):
            if len(line) > MAX_LINE_CHARS:
                line = line[:MAX_LINE_CHARS] + " … [línea cortada]"
            numbered.append(f"{number:>{width}}│{line}")
        header = f"{rel} · líneas {start}-{end} de {total}"
        footer = f"\n… quedan {total - end} líneas (usá start_line={end + 1})." if end < total else ""
        self.ui.tool_result(plural(end - start + 1, "línea leída", "líneas leídas"))
        return header + "\n" + "\n".join(numbered) + footer

    # ───────────── edit_file ─────────────

    def edit_file(self, path: str, old_text: Any, new_text: Any, replace_all: Any = False) -> str:
        target = self._resolve(path)
        rel = self._rel(target)
        self.ui.tool_call("edit_file", rel)
        if not target.exists():
            return self._fail(f"{rel} no existe. Para crear archivos usá write_file.")
        if target.is_dir():
            return self._fail(f"{rel} es una carpeta.")

        original, encoding = read_text_any(target)
        crlf = "\r\n" in original
        old = str(old_text if old_text is not None else "")
        new = str(new_text if new_text is not None else "")
        if not old:
            return self._fail("old_text está vacío. Para crear o reemplazar un archivo entero usá write_file.")
        if crlf:
            old, new = _to_crlf(old), _to_crlf(new)

        count = original.count(old)
        if count == 0:
            cleaned_old = _strip_line_numbers(old)
            if cleaned_old != old:
                old, new = cleaned_old, _strip_line_numbers(new)
                count = original.count(old)

        replace_every = to_bool(replace_all)
        if count == 0:
            span = _find_loose(original, old)
            if span is None:
                return self._fail(
                    f"No encontré old_text en {rel}. Tiene que coincidir exactamente "
                    "(espacios, tabs e indentación incluidos)." + _closest_hint(original, old)
                )
            start, end = span
            replacement = new.rstrip("\r\n")
            if replacement and original[start:end].endswith("\n"):
                replacement += "\r\n" if crlf else "\n"
            updated = original[:start] + replacement + original[end:]
            replacements = 1
        elif count > 1 and not replace_every:
            return self._fail(
                f"old_text aparece {count} veces en {rel}. Agregá líneas de contexto para que sea único "
                "o usá replace_all=true."
            )
        else:
            updated = original.replace(old, new) if replace_every else original.replace(old, new, 1)
            replacements = count if replace_every else 1

        if updated == original:
            return self._fail("old_text y new_text son iguales: no hay nada que cambiar.")

        added, removed = self.ui.show_diff(rel, original, updated)
        approved, feedback = self._approve("¿Aplicar este cambio?", target)
        if not approved:
            self.ui.tool_result("rechazado por el usuario", ok=False)
            return self._rejected_message(feedback)

        self.state.undo_stack.append((target, original, encoding))
        write_text_any(target, updated, encoding)
        self.ui.tool_result(f"guardado · +{added} -{removed}")
        return f"OK: {rel} editado ({plural(replacements, 'reemplazo')}, +{added} -{removed} líneas)."

    # ───────────── write_file ─────────────

    def write_file(self, path: str, content: Any, overwrite: Any = False) -> str:
        target = self._resolve(path)
        rel = self._rel(target)
        text = content if isinstance(content, str) else str(content if content is not None else "")
        self.ui.tool_call("write_file", rel)
        if target.exists() and target.is_dir():
            return self._fail(f"{rel} es una carpeta.")

        previous: Optional[str] = None
        encoding = "utf-8"
        if target.exists():
            if not to_bool(overwrite):
                return self._fail(
                    f"{rel} ya existe. Usá edit_file para modificarlo, o write_file con overwrite=true "
                    "para reemplazarlo entero."
                )
            previous, encoding = read_text_any(target)
            if "\r\n" in previous:
                text = _to_crlf(text)
            if previous == text:
                self.ui.tool_result("sin cambios")
                return f"OK: {rel} ya tenía exactamente ese contenido."
            self.ui.show_diff(rel, previous, text)
            question = "¿Sobrescribir el archivo?"
        else:
            self.ui.show_new_file(rel, text)
            question = "¿Crear el archivo?"

        approved, feedback = self._approve(question, target)
        if not approved:
            self.ui.tool_result("rechazado por el usuario", ok=False)
            return self._rejected_message(feedback)

        self.state.undo_stack.append((target, previous, encoding))
        write_text_any(target, text, encoding)
        line_count = len(text.splitlines())
        verb = "sobrescrito" if previous is not None else "creado"
        self.ui.tool_result(f"{verb} · {plural(line_count, 'línea')}")
        return f"OK: {rel} {verb} ({plural(line_count, 'línea')})."

    # ───────────── run_command ─────────────

    def _shell_argv(self, command: str, shell: Any) -> Tuple[str, List[str]]:
        choice = str(shell or "auto").strip().lower()
        if choice == "auto":
            choice = default_shell_name()
        if choice in ("powershell", "pwsh"):
            exe = shutil.which("pwsh") or shutil.which("powershell")
            if not exe:
                raise ToolError("No se encontró PowerShell en este sistema.")
            script = (
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                "$OutputEncoding=[System.Text.Encoding]::UTF8; "
                "$ProgressPreference='SilentlyContinue'\n"
                f"{command}\n"
                "$__cobaltOk = $?\n"
                "if ($LASTEXITCODE) { exit $LASTEXITCODE } elseif (-not $__cobaltOk) { exit 1 }"
            )
            return "powershell", [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script]
        if choice in ("bash", "sh"):
            exe = _find_bash() if choice == "bash" else shutil.which("sh")
            if not exe:
                raise ToolError("No se encontró bash. En Windows instalá Git for Windows o usá shell='powershell'.")
            return "bash", [exe, "-c", command]
        if choice == "cmd":
            if os.name != "nt":
                raise ToolError("cmd solo existe en Windows; usá shell='bash'.")
            return "cmd", ["cmd.exe", "/d", "/s", "/c", command]
        raise ToolError(f"Shell desconocido: {shell}. Opciones: auto, powershell, bash, cmd.")

    def run_command(self, command: Any, cwd: Any = ".", timeout: Any = None, shell: Any = "auto") -> str:
        command_text = str(command or "").strip()
        if not command_text:
            self.ui.tool_call("run_command")
            return self._fail("El comando está vacío.")
        workdir = self._resolve(cwd)
        limit = max(1, min(to_int(timeout, self.command_timeout), 1800))
        self.ui.tool_call("run_command", f"{shell or 'auto'} · {self._rel(workdir)}")
        shell_name, argv = self._shell_argv(command_text, shell)
        if not workdir.is_dir():
            return self._fail(f"La carpeta {self._rel(workdir)} no existe.")
        self.ui.command_header(command_text, self._rel(workdir), shell_name)
        approved, feedback = self._approve("¿Ejecutar este comando?", workdir)
        if not approved:
            self.ui.tool_result("rechazado por el usuario", ok=False)
            return self._rejected_message(feedback)
        return self._exec(argv, workdir, limit, command_text, shell_name)

    @staticmethod
    def _kill(process: subprocess.Popen) -> None:
        kill_process_tree(process)

    def _child_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        for key in self.secret_env_keys:  # no exponer las API keys de Cobalt a los comandos
            env.pop(key, None)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUNBUFFERED", "1")
        return env

    def _exec(self, argv: List[str], workdir: Path, limit: int, command: str, shell_name: str) -> str:
        popen_kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
        started = time.monotonic()
        try:
            process = subprocess.Popen(
                argv, cwd=str(workdir), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=self._child_env(), **popen_kwargs,
            )
        except OSError as error:
            return self._fail(f"No pude iniciar {argv[0]}: {error}")

        lines: "queue.Queue[Tuple[bool, Optional[str]]]" = queue.Queue()

        def reader(stream: Any, is_err: bool) -> None:
            try:
                for raw in iter(stream.readline, b""):
                    lines.put((is_err, _decode(raw).rstrip("\r\n")))
            finally:
                stream.close()
                lines.put((is_err, None))

        for stream, is_err in ((process.stdout, False), (process.stderr, True)):
            threading.Thread(target=reader, args=(stream, is_err), daemon=True).start()

        stdout_lines: List[str] = []
        stderr_lines: List[str] = []
        finished_streams = 0
        shown = 0
        timed_out = interrupted = False
        try:
            while finished_streams < 2:
                if time.monotonic() - started > limit:
                    timed_out = True
                    self._kill(process)
                    break
                try:
                    is_err, line = lines.get(timeout=0.1)
                except queue.Empty:
                    continue
                if line is None:
                    finished_streams += 1
                    continue
                (stderr_lines if is_err else stdout_lines).append(line)
                if shown < MAX_SHOWN_OUTPUT_LINES:
                    self.ui.command_line(line, is_err)
                elif shown == MAX_SHOWN_OUTPUT_LINES:
                    self.ui.note("  … (hay más salida; el modelo la recibe completa)")
                shown += 1
        except KeyboardInterrupt:
            interrupted = True
            self._kill(process)

        try:
            code: Optional[int] = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._kill(process)
            code = None
        # Recoger lo que haya quedado en la cola tras matar el proceso.
        while True:
            try:
                is_err, line = lines.get_nowait()
            except queue.Empty:
                break
            if line is not None:
                (stderr_lines if is_err else stdout_lines).append(line)

        elapsed = time.monotonic() - started
        self.ui.command_done(code, elapsed, timed_out, interrupted)
        if interrupted:
            self.state.interrupted = True

        parts = [f"$ {command}", f"shell: {shell_name} · exit code: {code} · {elapsed:.1f}s"]
        if timed_out:
            parts.append(f"AVISO: el comando se cortó por timeout a los {limit}s.")
        if interrupted:
            parts.append("AVISO: el usuario interrumpió el comando (Ctrl+C).")
        parts.append("--- stdout ---\n" + ("\n".join(stdout_lines) or "(vacío)"))
        if stderr_lines:
            parts.append("--- stderr ---\n" + "\n".join(stderr_lines))
        return truncate_middle("\n".join(parts))

    # ───────────── grep_search ─────────────

    def _iter_files(self, base: Path) -> Iterator[Path]:
        if base.is_file():
            yield base
            return
        count = 0
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
            for name in sorted(filenames):
                count += 1
                if count > MAX_GREP_FILES:
                    return
                yield Path(dirpath) / name

    def grep_search(
        self,
        pattern: Any,
        path: str = ".",
        is_regex: Any = False,
        case_sensitive: Any = False,
        include: Any = None,
        max_results: Any = 100,
    ) -> str:
        pattern_text = str(pattern or "")
        base = self._resolve(path)
        rel = self._rel(base)
        limit = max(1, min(to_int(max_results, 100), 500))
        detail = f'"{pattern_text}" en {rel}' + (f", {include}" if include else "")
        self.ui.tool_call("grep_search", detail)
        if not pattern_text:
            return self._fail("El patrón está vacío.")
        if not base.exists():
            return self._fail(f"{rel} no existe.")
        flags = 0 if to_bool(case_sensitive) else re.IGNORECASE
        try:
            regex = re.compile(pattern_text if to_bool(is_regex) else re.escape(pattern_text), flags)
        except re.error as error:
            return self._fail(f"Regex inválida: {error}")
        globs = [g.strip() for g in str(include).split(",") if g.strip()] if include else []

        results: List[str] = []
        scanned = matched_files = 0
        for file_path in self._iter_files(base):
            file_rel = self._rel(file_path)
            if globs and not any(fnmatch.fnmatch(file_path.name, g) or fnmatch.fnmatch(file_rel, g) for g in globs):
                continue
            try:
                if file_path.stat().st_size > MAX_GREP_FILE_BYTES:
                    continue
                data = file_path.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:8192]:
                continue
            scanned += 1
            text = data.decode("utf-8", errors="replace")
            hit = False
            for number, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    results.append(f"{file_rel}:{number}: {line.strip()[:240]}")
                    hit = True
                    if len(results) >= limit:
                        break
            matched_files += int(hit)
            if len(results) >= limit:
                break

        if not results:
            self.ui.tool_result(f"sin coincidencias ({scanned} archivos revisados)")
            return f"Sin coincidencias para {pattern_text!r} ({scanned} archivos revisados)."
        self.ui.tool_result(f"{plural(len(results), 'coincidencia')} en {plural(matched_files, 'archivo')}")
        summary = f"{plural(len(results), 'coincidencia')} en {plural(matched_files, 'archivo')} ({scanned} revisados):"
        tail = f"\n… se alcanzó el límite de {limit} resultados; refiná la búsqueda." if len(results) >= limit else ""
        return summary + "\n" + "\n".join(results) + tail
