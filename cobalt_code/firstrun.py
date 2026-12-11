"""First run: create ~/.cobalt with the configuration, mcp.json and the example skills.

Used by `cobalt` on start, by the installers and by the npm launcher, so it does not matter
how Cobalt was installed. It never overwrites files that already exist.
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
    """Create whatever is missing in ~/.cobalt and return the files or folders created."""
    home = home or HOME_DIR
    created: List[Path] = []
    try:
        home.mkdir(parents=True, exist_ok=True)

        env_file = home / ".env"
        if not env_file.exists() and (RESOURCES / "env.example").is_file():
            shutil.copyfile(RESOURCES / "env.example", env_file)
            if os.name != "nt":
                env_file.chmod(0o600)  # it will hold API keys
            created.append(env_file)

        mcp_file = home / "mcp.json"
        if not mcp_file.exists():
            mcp_file.write_text(EMPTY_MCP, encoding="utf-8")
            created.append(mcp_file)

        example = home / "mcp.example.json"
        if not example.exists() and (RESOURCES / "mcp.example.json").is_file():
            shutil.copyfile(RESOURCES / "mcp.example.json", example)

        skills_dir = home / "skills"
        if not skills_dir.exists():  # first time only: a skill you delete does not come back
            skills_dir.mkdir(parents=True)
            bundled = RESOURCES / "skills"
            if bundled.is_dir():
                for skill in sorted(bundled.iterdir()):
                    if skill.is_dir():
                        shutil.copytree(skill, skills_dir / skill.name)
            created.append(skills_dir)
    except OSError:
        pass  # no write permission: Cobalt still works with environment variables
    return created


if __name__ == "__main__":
    for path in ensure_home():
        print(f"created: {path}")
