"""Skills: instrucciones empaquetadas que el agente carga solo cuando las necesita.

Una skill es una carpeta con un SKILL.md (mismo formato que las skills de Claude):

    ~/.cobalt/skills/commit/SKILL.md
    ---
    name: commit
    description: Escribe un buen mensaje de commit y commitea. Usala cuando...
    ---
    Instrucciones en Markdown. $ARGUMENTS se reemplaza por lo que escriba el usuario.

También vale un .md suelto (por ejemplo ~/.cobalt/skills/explicar.md).

Dónde se buscan (las últimas pisan a las primeras si se llaman igual):
1. ~/.cobalt/skills                     (global)
2. Carpetas de COBALT_SKILLS_PATH        (extra, separadas por ';' en Windows o ':' en Linux/macOS)
3. <proyecto>/.cobalt/skills             (proyecto)
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from .config import HOME_DIR, env_str

SKILL_FILE = "SKILL.md"
MAX_DESCRIPTION_CHARS = 400
MAX_PROMPT_SKILLS = 60
MAX_LISTED_FILES = 40
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv"}
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)


@dataclass
class Skill:
    name: str
    description: str
    path: Path
    body: str
    source: str
    single_file: bool = False

    @property
    def directory(self) -> Path:
        return self.path.parent

    def files(self) -> List[str]:
        """Archivos de apoyo de la skill (scripts, referencias), relativos a su carpeta."""
        if self.single_file:
            return []
        found: List[str] = []
        for dirpath, dirnames, filenames in os.walk(self.directory):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for filename in sorted(filenames):
                path = Path(dirpath) / filename
                if path == self.path:
                    continue
                found.append(path.relative_to(self.directory).as_posix())
                if len(found) >= MAX_LISTED_FILES:
                    return found
        return found


def normalize_name(name: str) -> str:
    return re.sub(r"[\s_]+", "-", name.strip().lower())


def split_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        meta = {}
    return (meta if isinstance(meta, dict) else {}), text[match.end():]


def _first_paragraph(body: str) -> str:
    for block in re.split(r"\n\s*\n", body):
        lines = [line.strip().lstrip("#").strip() for line in block.strip().splitlines()]
        text = " ".join(line for line in lines if line)
        if text:
            return text
    return ""


def parse_skill(path: Path, source: str, single_file: bool = False) -> Optional[Skill]:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    meta, body = split_frontmatter(text)
    default_name = path.stem if single_file else path.parent.name
    name = str(meta.get("name") or default_name).strip()
    description = str(meta.get("description") or _first_paragraph(body)).strip()
    description = " ".join(description.split())[:MAX_DESCRIPTION_CHARS]
    if not name or not body.strip():
        return None
    return Skill(name=name, description=description, path=path, body=body.strip(), source=source,
                 single_file=single_file)


class SkillRegistry:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.skills: Dict[str, Skill] = {}
        self.directories: List[Tuple[Path, str]] = []

    def search_directories(self) -> List[Tuple[Path, str]]:
        dirs: List[Tuple[Path, str]] = [(HOME_DIR / "skills", "global")]
        for raw in env_str("COBALT_SKILLS_PATH").split(os.pathsep):
            if raw.strip():
                dirs.append((Path(os.path.expandvars(os.path.expanduser(raw.strip()))), "extra"))
        dirs.append((self.root / ".cobalt" / "skills", "proyecto"))
        return dirs

    def load(self) -> None:
        self.skills = {}
        self.directories = []
        for directory, source in self.search_directories():
            if not directory.is_dir():
                continue
            self.directories.append((directory, source))
            for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
                skill: Optional[Skill] = None
                if entry.is_dir() and (entry / SKILL_FILE).is_file():
                    skill = parse_skill(entry / SKILL_FILE, source)
                elif entry.is_file() and entry.suffix.lower() == ".md" and entry.stem.lower() != "readme":
                    skill = parse_skill(entry, source, single_file=True)
                if skill is not None:
                    self.skills[normalize_name(skill.name)] = skill

    # ───────────── consultas ─────────────

    def get(self, name: str) -> Optional[Skill]:
        return self.skills.get(normalize_name(name or ""))

    def all(self) -> List[Skill]:
        return sorted(self.skills.values(), key=lambda s: s.name.lower())

    def __len__(self) -> int:
        return len(self.skills)

    # ───────────── para el modelo ─────────────

    def tool_schema(self) -> Dict[str, Any]:
        names = [skill.name for skill in self.all()]
        name_schema: Dict[str, Any] = {"type": "string", "description": "Name of the skill to load."}
        if len(names) <= 100:
            name_schema["enum"] = names
        return {
            "type": "function",
            "function": {
                "name": "use_skill",
                "description": (
                    "Load the full instructions of a skill (listed in the system prompt under 'Skills'). "
                    "Call it before doing a task that matches a skill's description, then follow the instructions."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": name_schema,
                        "arguments": {"type": "string", "description": "Optional details for the skill."},
                    },
                    "required": ["name"],
                },
            },
        }

    def prompt_section(self) -> str:
        skills = self.all()
        if not skills:
            return ""
        lines = [
            "\n\n# Skills",
            "Skills are expert instructions for specific tasks. If the user's request matches a skill "
            "description, call use_skill with its name BEFORE starting, and follow what it says.",
        ]
        for skill in skills[:MAX_PROMPT_SKILLS]:
            lines.append(f"- {skill.name}: {skill.description or '(sin descripción)'}")
        if len(skills) > MAX_PROMPT_SKILLS:
            lines.append(f"- … y {len(skills) - MAX_PROMPT_SKILLS} más (usá use_skill con el nombre exacto).")
        return "\n".join(lines)

    def render(self, skill: Skill, arguments: str = "") -> str:
        """Texto completo de la skill para el modelo."""
        arguments = (arguments or "").strip()
        body = skill.body.replace("$ARGUMENTS", arguments) if "$ARGUMENTS" in skill.body else skill.body
        parts = [f"# Skill: {skill.name}"]
        if not skill.single_file:
            parts.append(f"Carpeta de la skill: {skill.directory}")
            files = skill.files()
            if files:
                listed = "\n".join(f"- {skill.directory / f}" for f in files)
                parts.append(
                    "Archivos de apoyo (leelos con read_file o ejecutalos con run_command usando la ruta completa):\n"
                    + listed
                )
            parts.append("Las rutas relativas de estas instrucciones son relativas a la carpeta de la skill.")
        parts.append("")
        parts.append(body)
        if arguments and "$ARGUMENTS" not in skill.body:
            parts.append(f"\nArgumentos del usuario: {arguments}")
        return "\n".join(parts)
