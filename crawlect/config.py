"""Configuration: secrets and settings read from environment variables or Streamlit secrets."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "crawlect.db"


def secret(name: str, default: str | None = None) -> str | None:
    """Return a setting from the environment first, then from st.secrets.

    Empty strings count as unset. Works outside a Streamlit run too (background
    threads, tests) because the Streamlit lookup is wrapped in a try block.
    """
    value = os.environ.get(name)
    if value:
        return value
    try:
        import streamlit as st

        if name in st.secrets:
            value = str(st.secrets[name])
            if value:
                return value
    except Exception:  # no secrets file, or running outside Streamlit
        pass
    return default


def db_path() -> Path:
    return Path(secret("CRAWLECT_DB_PATH", str(DEFAULT_DB_PATH)))


def hf_token() -> str | None:
    return secret("HUGGING_FACE_TOKEN") or secret("HF_API_KEY")


def openrouter_key() -> str | None:
    return secret("LLM_API_KEY")


def fireworks_key() -> str | None:
    return secret("FIREWORKS_API_KEY")


def firecrawl_key() -> str | None:
    return secret("FIRECRAWL_API_KEY")


def github_token() -> str | None:
    return secret("GITHUB_TOKEN")


def falkordb_url() -> str | None:
    return secret("FALKORDB_URL")


def falkordb_graph() -> str:
    return secret("FALKORDB_GRAPH", "crawlect") or "crawlect"


def qdrant_url() -> str | None:
    return secret("QDRANT_URL")


def qdrant_api_key() -> str | None:
    return secret("QDRANT_API_KEY")


def qdrant_collection() -> str:
    return secret("QDRANT_COLLECTION", "fairfield_docs") or "fairfield_docs"
