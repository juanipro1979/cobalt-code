"""Primer arranque: crea ~/.cobalt con la configuración, el mcp.json y las skills de ejemplo.

Lo usan tanto `cobalt` al iniciar como los instaladores y el lanzador de npm, así que da igual
cómo se instaló Cobalt: nunca pisa archivos que ya existen.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import List, Optional

from .config import HOME_DIR

RESOURCES = Path(__file__).resolve().parent / "resources"
EMPTY_MCP = '{\n  "mcpServers": {}\n}\n'


def ensure_home(home: Optional[Path] = None) -> List[Path]:
    """Crea lo que falte en ~/.cobalt y devuelve la lista de archivos o carpetas creados."""
    home = home or HOME_DIR
    created: List[Path] = []
    try:
        home.mkdir(parents=True, exist_ok=True)

        env_file = home / ".env"
        if not env_file.exists() and (RESOURCES / "env.example").is_file():
            shutil.copyfile(RESOURCES / "env.example", env_file)
            if os.name != "nt":
                env_file.chmod(0o600)  # va a tener API keys
            created.append(env_file)

        mcp_file = home / "mcp.json"
        if not mcp_file.exists():
            mcp_file.write_text(EMPTY_MCP, encoding="utf-8")
            created.append(mcp_file)

        example = home / "mcp.example.json"
        if not example.exists() and (RESOURCES / "mcp.example.json").is_file():
            shutil.copyfile(RESOURCES / "mcp.example.json", example)

        skills_dir = home / "skills"
        if not skills_dir.exists():  # solo la primera vez: si borrás una skill, no vuelve
            skills_dir.mkdir(parents=True)
            bundled = RESOURCES / "skills"
            if bundled.is_dir():
                for skill in sorted(bundled.iterdir()):
                    if skill.is_dir():
                        shutil.copytree(skill, skills_dir / skill.name)
            created.append(skills_dir)
    except OSError:
        pass  # sin permisos de escritura: Cobalt igual funciona con variables de entorno
    return created


if __name__ == "__main__":
    for path in ensure_home():
        print(f"creado: {path}")
