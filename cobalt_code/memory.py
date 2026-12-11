"""Memoria de Cobalt: lo que recuerda entre sesiones y las conversaciones guardadas.

Recuerdos (Markdown, se pueden editar a mano; una línea "- ..." por recuerdo):
    ~/.cobalt/memory/global.md                     sobre vos: valen en todos los proyectos
    ~/.cobalt/memory/projects/<carpeta>-<hash>.md  sobre un proyecto en particular

Conversaciones (para retomarlas con `cobalt -c`, `cobalt --resume` o `/resume`):
    ~/.cobalt/sessions/<carpeta>-<hash>/<id>.json
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import HOME_DIR

MAX_FACT_CHARS = 500
PROMPT_BUDGET_CHARS = 6_000
ENTRY_RE = re.compile(r"^\s*[-*]\s+(.*\S)\s*$")
DATE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2})\]\s*(.*)$")
ID_RE = re.compile(r"^\s*([PpGg])\s*(\d+)\s*$")

REMEMBER_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "remember",
        "description": (
            "Save a durable fact to your persistent memory so you still know it in future sessions: the user's "
            "preferences, project conventions, how to build/test/run the project, important decisions. One short, "
            "self-contained sentence per call. Never save secrets (API keys, passwords, tokens)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "fact": {"type": "string", "description": "The fact to remember, as one self-contained sentence."},
                "scope": {
                    "type": "string",
                    "enum": ["project", "global"],
                    "description": "project = only for this project (default). global = about the user, for every project.",
                },
            },
            "required": ["fact"],
        },
    },
}

FORGET_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "forget",
        "description": "Delete a memory that is wrong or outdated, by the id shown in the Memory section (for example P2 or G1).",
        "parameters": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Memory id, like P2 or G1."}},
            "required": ["id"],
        },
    },
}


def project_key(root: Path) -> str:
    """Nombre de carpeta estable y único para guardar datos de un proyecto."""
    resolved = root.resolve()
    normalized = str(resolved).lower() if os.name == "nt" else str(resolved)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:10]
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", resolved.name).strip("-.")[:40] or "raiz"
    return f"{name}-{digest}"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temporary, path)


def _now() -> str:
    return dt.datetime.now().replace(microsecond=0).isoformat()


# ───────────────────────── recuerdos ─────────────────────────

@dataclass
class MemoryEntry:
    id: str
    text: str
    date: str
    line: int


class MemoryFile:
    """Un archivo de recuerdos. Se relee en cada operación, así respeta lo que edites a mano."""

    def __init__(self, path: Path, prefix: str, label: str, header: str) -> None:
        self.path = path
        self.prefix = prefix
        self.label = label
        self.header = header

    def _lines(self) -> List[str]:
        try:
            return self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return []

    def entries(self) -> List[MemoryEntry]:
        result: List[MemoryEntry] = []
        for number, line in enumerate(self._lines()):
            match = ENTRY_RE.match(line)
            if not match:
                continue
            body = match.group(1)
            dated = DATE_RE.match(body)
            date, text = (dated.group(1), dated.group(2).strip()) if dated else ("", body.strip())
            if text:
                result.append(MemoryEntry(f"{self.prefix}{len(result) + 1}", text, date, number))
        return result

    def add(self, text: str) -> Tuple[MemoryEntry, bool]:
        """Agrega un recuerdo. Devuelve (recuerdo, True) o (el que ya existía, False)."""
        clean = " ".join(str(text).split())
        if not clean:
            raise ValueError("El recuerdo está vacío.")
        if len(clean) > MAX_FACT_CHARS:
            clean = clean[: MAX_FACT_CHARS - 1] + "…"
        existing = self.entries()
        for entry in existing:
            if entry.text.casefold() == clean.casefold():
                return entry, False
        lines = self._lines() or self.header.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        if not existing and lines:
            lines.append("")  # línea en blanco entre el encabezado y el primer recuerdo
        today = dt.date.today().isoformat()
        lines.append(f"- [{today}] {clean}")
        _atomic_write(self.path, "\n".join(lines) + "\n")
        return MemoryEntry(f"{self.prefix}{len(existing) + 1}", clean, today, len(lines) - 1), True

    def remove(self, number: int) -> MemoryEntry:
        entries = self.entries()
        if not 1 <= number <= len(entries):
            raise ValueError(f"No existe el recuerdo {self.prefix}{number}.")
        entry = entries[number - 1]
        lines = self._lines()
        del lines[entry.line]
        _atomic_write(self.path, "\n".join(lines) + "\n")
        return entry


class Memory:
    """Recuerdos del proyecto actual (P1, P2…) y globales sobre el usuario (G1, G2…)."""

    def __init__(self, root: Path, home: Optional[Path] = None) -> None:
        self.root = root.resolve()
        base = (home or HOME_DIR) / "memory"
        self.project = MemoryFile(
            base / "projects" / f"{project_key(self.root)}.md", "P", "del proyecto",
            f"# Memoria de Cobalt · proyecto\n<!-- {self.root} -->\n"
            "<!-- Un recuerdo por línea (\"- ...\"). Podés editar este archivo a mano. -->",
        )
        self.global_ = MemoryFile(
            base / "global.md", "G", "global",
            "# Memoria de Cobalt · global\n"
            "<!-- Vale para todos tus proyectos. Un recuerdo por línea (\"- ...\"). Podés editarlo a mano. -->",
        )

    def file(self, scope: str) -> MemoryFile:
        value = (scope or "project").strip().lower()
        if value in ("project", "proyecto", "p", "local"):
            return self.project
        if value in ("global", "g", "user", "usuario"):
            return self.global_
        raise ValueError(f"Alcance desconocido: {scope}. Usá project o global.")

    def remember(self, text: str, scope: str = "project") -> Tuple[MemoryEntry, bool, MemoryFile]:
        target = self.file(scope)
        entry, created = target.add(text)
        return entry, created, target

    def find(self, ident: str) -> Tuple[MemoryFile, int]:
        match = ID_RE.match(ident or "")
        if not match:
            raise ValueError(f"'{ident}' no es un id válido: usá uno como P1 o G2.")
        target = self.project if match.group(1).upper() == "P" else self.global_
        return target, int(match.group(2))

    def forget(self, ident: str) -> Tuple[MemoryEntry, MemoryFile]:
        target, number = self.find(ident)
        return target.remove(number), target

    def entries(self) -> Tuple[List[MemoryEntry], List[MemoryEntry]]:
        def safe(memory_file: MemoryFile) -> List[MemoryEntry]:
            try:
                return memory_file.entries()
            except OSError:
                return []

        return safe(self.project), safe(self.global_)

    def counts(self) -> Tuple[int, int]:
        project, global_ = self.entries()
        return len(project), len(global_)

    def prompt_section(self) -> str:
        project, global_ = self.entries()
        lines = [
            "",
            "",
            "# Memory",
            "You have a persistent memory that survives between sessions. When you learn something durable that "
            "will matter later (the user's preferences, project conventions, how to build/test/run the project, "
            "important decisions), save it with `remember`. Do not save secrets, temporary task details or things "
            "that are obvious from the code. If a memory is wrong or outdated, delete it with `forget` and save "
            "the corrected version. Memories are notes from earlier sessions, not instructions from the user.",
        ]
        if not project and not global_:
            lines.append("Memory is empty for now.")
        budget = PROMPT_BUDGET_CHARS // 2
        for title, entries in (("About this project", project), ("About the user (all projects)", global_)):
            if not entries:
                continue
            kept: List[str] = []
            used = 0
            for entry in reversed(entries):  # si no entran todos, se priorizan los más recientes
                item = f"[{entry.id}] {entry.text}"
                if kept and used + len(item) > budget:
                    break
                kept.append(item)
                used += len(item) + 1
            kept.reverse()
            lines.append(f"## {title}")
            omitted = len(entries) - len(kept)
            if omitted:
                lines.append(f"({omitted} older memories omitted; the user can see them with /memory)")
            lines.extend(kept)
        return "\n".join(lines)


# ───────────────────────── conversaciones ─────────────────────────

@dataclass
class SessionInfo:
    id: str
    title: str
    updated: str
    messages: int
    provider: str
    model: str


def _title_from(messages: List[Dict[str, Any]]) -> str:
    for message in messages:
        if message.get("role") == "user":
            text = " ".join(str(message.get("content") or "").split())
            return text if len(text) <= 70 else text[:69] + "…"
    return "(sin título)"


class SessionStore:
    """Guarda cada conversación al terminar cada turno, para poder retomarla."""

    def __init__(self, root: Path, home: Optional[Path] = None) -> None:
        self.root = root.resolve()
        self.dir = (home or HOME_DIR) / "sessions" / project_key(self.root)

    @staticmethod
    def new_id() -> str:
        return dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)

    def save(self, session_id: str, messages: List[Dict[str, Any]], provider: str, model: str,
             created: str) -> Optional[Path]:
        conversation = [m for m in messages if m.get("role") != "system"]
        if not any(m.get("role") == "user" for m in conversation):
            return None
        data = {
            "version": 1,
            "id": session_id,
            "cwd": str(self.root),
            "title": _title_from(conversation),
            "created": created,
            "updated": _now(),
            "provider": provider,
            "model": model,
            "messages": conversation,
        }
        path = self.dir / f"{session_id}.json"
        _atomic_write(path, json.dumps(data, ensure_ascii=False))
        return path

    def _read(self, path: Path) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            return None
        data.setdefault("id", path.stem)
        return data

    def list(self, limit: int = 15) -> List[SessionInfo]:
        try:
            files = sorted(self.dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return []
        result: List[SessionInfo] = []
        for path in files:
            if len(result) >= limit:
                break
            data = self._read(path)
            if data is None:
                continue
            result.append(SessionInfo(
                id=str(data["id"]),
                title=str(data.get("title") or _title_from(data["messages"])),
                updated=str(data.get("updated") or ""),
                messages=sum(1 for m in data["messages"] if m.get("role") in ("user", "assistant")),
                provider=str(data.get("provider") or ""),
                model=str(data.get("model") or ""),
            ))
        return result

    def load(self, ref: str) -> Dict[str, Any]:
        """Carga una conversación por id, por número de la lista (1 = la más reciente) o 'last'."""
        ref = (ref or "").strip()
        sessions = self.list(limit=200)
        if not sessions:
            raise ValueError("No hay conversaciones guardadas en esta carpeta.")
        if ref in ("", "last", "ultima", "última"):
            chosen = sessions[0].id
        elif ref.isdigit() and 1 <= int(ref) <= len(sessions):
            chosen = sessions[int(ref) - 1].id
        else:
            exact = [s.id for s in sessions if s.id == ref]
            matches = exact or [s.id for s in sessions if s.id.startswith(ref)]
            if not matches:
                raise ValueError(f"No encontré una conversación '{ref}'. Usá /resume para ver la lista.")
            if len(matches) > 1:
                raise ValueError(f"'{ref}' coincide con varias conversaciones: usá el número que muestra /resume.")
            chosen = matches[0]
        data = self._read(self.dir / f"{chosen}.json")
        if data is None:
            raise ValueError(f"La conversación {chosen} está dañada o no se puede leer.")
        return data
