# api/settings.py
# Everything configurable about the backend, in one place. Values come from environment variables,
# so the same code runs on your laptop and on a server, with different settings.

import os
import tomllib

# where uploaded papers are kept (ignored by git)
DATA_DIR = os.environ.get("DATUM_DATA_DIR", ".datum_api")

# which websites may call this API from a browser (CORS). Comma-separated.
WEB_ORIGINS = [origin.strip() for origin in os.environ.get("DATUM_WEB_ORIGINS", "http://localhost:3000").split(",") if origin.strip()]

MAX_PAPER_BYTES = 50 * 1024 * 1024  # 50 MB, same as the frontend
MAX_PAPERS_PER_RUN = 20
MAX_PARALLEL_RUNS = 2  # how many extractions may run at once (protects your API budget)

# the v1 app keeps API keys in .streamlit/secrets.toml; reuse it locally so keys live in ONE place
_SECRETS_FILE = os.path.join(".streamlit", "secrets.toml")
_secrets_cache: dict | None = None


def get_secret(name: str) -> str:
    """An API key or setting: the environment variable first, then .streamlit/secrets.toml, else ""."""
    value = os.environ.get(name, "")
    if value:
        return value
    global _secrets_cache
    if _secrets_cache is None:
        _secrets_cache = {}
        if os.path.exists(_SECRETS_FILE):
            with open(_SECRETS_FILE, "rb") as file:
                _secrets_cache = tomllib.load(file)
    return str(_secrets_cache.get(name, ""))
