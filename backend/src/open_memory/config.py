"""Settings, from the environment or ~/.open-memory/server.env (KEY=value).

Both entry points read the file, so a stdio MCP server started by Claude Code
uses the same database as the viewer. Real environment variables win.
"""

import os
from pathlib import Path

DEFAULT_DB = "~/.open-memory/open-memory.db"
# backend/src/open_memory/config.py → the repo's frontend/ folder.
REPO_FRONTEND = Path(__file__).resolve().parents[3] / "frontend"
ENV_FILE = "~/.open-memory/server.env"


def load_env_file() -> None:
    file = Path(ENV_FILE).expanduser()
    if not file.is_file():
        return
    for line in file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip().removeprefix("export ").strip(), value)


def database_target(cli_value: str | None = None) -> str:
    return cli_value or os.environ.get("OPEN_MEMORY_DATABASE_URL") or os.environ.get("OPEN_MEMORY_DB") or DEFAULT_DB


def version() -> str:
    """The commit this build was made from; the Docker build sets it."""
    return os.environ.get("OPEN_MEMORY_VERSION") or "dev"


def frontend_dir() -> Path:
    path = Path(os.environ.get("OPEN_MEMORY_FRONTEND_DIR") or REPO_FRONTEND).expanduser()
    if not (path / "index.html").is_file():
        raise FileNotFoundError(f"No front end at {path} (expected index.html). Set OPEN_MEMORY_FRONTEND_DIR.")
    return path
