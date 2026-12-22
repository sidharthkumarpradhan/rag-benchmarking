"""Settings: shows which services are configured. Secrets are read from the environment or Streamlit secrets, never edited here."""

from __future__ import annotations

import streamlit as st

from crawlect import config

SERVICES = [
    {
        "name": "Qdrant (vector store)",
        "required_for": "Vector RAG, indexing, E2E benchmark",
        "vars": ["QDRANT_URL", "QDRANT_API_KEY"],
        "ok": lambda: bool(config.qdrant_url() and config.qdrant_api_key()),
        "link": ("Qdrant Cloud", "https://cloud.qdrant.io"),
    },
    {
        "name": "HuggingFace (embeddings and LLM)",
        "required_for": "Primary embeddings and chat completions",
        "vars": ["HUGGING_FACE_TOKEN"],
        "ok": lambda: bool(config.hf_token()),
        "link": ("Get a token", "https://huggingface.co/settings/tokens"),
    },
    {
        "name": "OpenRouter (LLM fallback)",
        "required_for": "Chat completion fallback, model selection",
        "vars": ["LLM_API_KEY"],
        "ok": lambda: bool(config.openrouter_key()),
        "link": ("OpenRouter keys", "https://openrouter.ai/keys"),
    },
    {
        "name": "Fireworks AI (embeddings and LLM fallback)",
        "required_for": "Embedding and completion fallback",
        "vars": ["FIREWORKS_API_KEY"],
        "ok": lambda: bool(config.fireworks_key()),
        "link": ("Fireworks", "https://fireworks.ai"),
    },
    {
        "name": "Firecrawl (crawler)",
        "required_for": "Crawl jobs on the Data pipeline page",
        "vars": ["FIRECRAWL_API_KEY"],
        "ok": lambda: bool(config.firecrawl_key()),
        "link": ("Firecrawl", "https://firecrawl.dev"),
    },
    {
        "name": "FalkorDB (graph)",
        "required_for": "Optional: Graph+Vector RAG expansion",
        "vars": ["FALKORDB_URL", "FALKORDB_GRAPH (optional)"],
        "ok": lambda: bool(config.falkordb_url()),
        "optional": True,
        "link": ("FalkorDB Cloud", "https://app.falkordb.cloud"),
    },
    {
        "name": "GitHub (issue tracker)",
        "required_for": "Creating and closing issues (reads work without it)",
        "vars": ["GITHUB_TOKEN"],
        "ok": lambda: bool(config.github_token()),
        "optional": True,
        "link": ("Personal access tokens", "https://github.com/settings/tokens"),
    },
]

st.title("Settings")
st.caption("Services and API keys. Values are read from environment variables or Streamlit secrets and are never shown here.")

configured = 0
for svc in SERVICES:
    ok = svc["ok"]()
    configured += ok
    with st.container(border=True):
        a, b = st.columns([4, 1])
        a.markdown(f"**{svc['name']}**")
        a.caption(svc["required_for"])
        a.markdown("Variables: " + ", ".join(f"`{v}`" for v in svc["vars"]))
        if ok:
            b.markdown(":green-badge[Configured]")
        elif svc.get("optional"):
            b.markdown(":blue-badge[Optional]")
        else:
            b.markdown(":orange-badge[Not set]")
        label, url = svc["link"]
        st.markdown(f"[{label}]({url})")

st.divider()
st.subheader("Quick setup")
st.markdown(
    """
1. Set `QDRANT_URL` and `QDRANT_API_KEY` for your Qdrant cluster.
2. Set `HUGGING_FACE_TOKEN` (embeddings) and `LLM_API_KEY` (OpenRouter chat) or `FIREWORKS_API_KEY`.
3. Optional: `FIRECRAWL_API_KEY` for the Firecrawl crawler, `FALKORDB_URL` for graph RAG, `GITHUB_TOKEN` for issue writes.
4. Open **Data pipeline → Start crawl**, index the documents, then run a benchmark.
"""
)

st.subheader("RAG architectures")
for title, desc in [
    ("Vector RAG", "Embed the query, retrieve similar chunks from Qdrant, answer with the LLM."),
    ("PageIndex RAG (vectorless)", "Build a heading tree per page, let the LLM choose the relevant sections. No embeddings needed."),
    ("Graph+Vector RAG", "Vector search anchors the context, then FalkorDB adds pages linked to those anchors."),
]:
    st.markdown(f"**{title}**: {desc}")

st.caption(f"{configured} of {len(SERVICES)} services configured.")
