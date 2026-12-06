"""Central configuration: every module reads settings from here.

`web.py` and drivers `import env` before anything else so `.env` is loaded before
`db/`, `outside/` and `mcp_clients/` read the environment.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parent


def _get(name: str, default: str) -> str:
    """Environment value; an empty variable counts as unset."""
    return os.environ.get(name) or default


# Models — every Agent reads its model from here, never a hardcoded string.
MODEL_EXTRACTOR = _get("MODEL_EXTRACTOR", "gemini-3.5-flash")

# Access policy (read directly by code, never by the model).
POLICY_PATH = Path(_get("POLICY_PATH", str(ROOT / "dados" / "politica.json")))

# Corporate e-mail domain (business rule 3).
EMAIL_DOMAIN = _get("EMAIL_DOMAIN", "nimbus.dev")

# Nimbus simulated systems (e-mail, GitHub, chat, cloud) and the directory MCP server.
NIMBUS_SYSTEMS_URL = _get("NIMBUS_SYSTEMS_URL", "http://localhost:8100").rstrip("/")
DIRECTORY_MCP_URL = _get("DIRECTORY_MCP_URL", "http://localhost:8765/mcp")

# HTTP calls to the Nimbus systems. A write takes ~800 ms on purpose.
HTTP_TIMEOUT_SECONDS = float(_get("HTTP_TIMEOUT_SECONDS", "15"))

# Retry policy for transient failures (503/504/timeout). Kept high on purpose:
# business rule says the pipeline insists until the system answers.
RETRY_MAX_ATTEMPTS = int(_get("RETRY_MAX_ATTEMPTS", "12"))
RETRY_INITIAL_DELAY_SECONDS = float(_get("RETRY_INITIAL_DELAY_SECONDS", "0.5"))
RETRY_MAX_DELAY_SECONDS = float(_get("RETRY_MAX_DELAY_SECONDS", "5"))
