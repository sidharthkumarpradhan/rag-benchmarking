"""Chat with the indexed content, answered by the selected RAG architecture."""

from __future__ import annotations

from datetime import datetime

import streamlit as st

from crawlect import db
from crawlect.clients import ProviderError
from crawlect.rag import query_rag
from crawlect.ui import MODELS, RAG_LABELS, get_store

SUGGESTED_QUESTIONS = [
    "What topics does this knowledge base cover?",
    "Summarize the most important information available.",
    "What are the key services or features described?",
    "How can I get support or find help?",
    "What recent updates or news are available?",
    "Give me an overview of the content indexed.",
]
MODES = {"vector": "Vector", "vectorless": "PageIndex", "graph_vector": "Graph+Vector", "auto": "Auto"}

st.title("Crawlect Chat")
st.caption("Ask anything about your indexed knowledge base.")

store = get_store()

if "chat_messages" not in st.session_state:
    st.session_state.chat_messages = []
if "chat_session_id" not in st.session_state:
    st.session_state.chat_session_id = None

with st.container(horizontal=True):
    rag_mode = st.segmented_control(
        "Retrieval",
        options=list(MODES),
        format_func=lambda k: MODES[k],
        default="vector",
        key="rag_mode",
    ) or "vector"
    model = st.selectbox("Model", MODELS, key="chat_model", format_func=lambda m: m.split("/")[-1])
    if st.button("New chat", icon=":material/add:"):
        st.session_state.chat_messages = []
        st.session_state.chat_session_id = None
        st.rerun()


def _ensure_session() -> str:
    if st.session_state.chat_session_id is None:
        session = store.create(
            db.CHAT_SESSION,
            {
                "session_name": f"Session {datetime.now():%Y-%m-%d %H:%M}",
                "rag_mode": rag_mode,
                "model": model,
                "message_count": 0,
                "total_tokens": 0,
            },
        )
        st.session_state.chat_session_id = session["id"]
    return st.session_state.chat_session_id


def _send(text: str) -> None:
    text = text.strip()
    if not text:
        return
    session_id = _ensure_session()
    st.session_state.chat_messages.append({"role": "user", "content": text})
    store.create(db.CHAT_MESSAGE, {"session_id": session_id, "role": "user", "content": text})

    active = "vector" if rag_mode == "auto" else rag_mode
    try:
        with st.spinner("Retrieving and generating…"):
            result = query_rag(store, text, active, model=model, session_id=session_id)
        st.session_state.chat_messages.append(
            {
                "role": "assistant",
                "content": result["response"],
                "rag_type": active,
                "sources": result["sources"],
                "latency_ms": result["latency_ms"],
                "tokens_used": result["tokens_used"],
            }
        )
    except (ProviderError, ValueError) as exc:
        st.session_state.chat_messages.append(
            {
                "role": "assistant",
                "content": f"I encountered an issue: {exc}. Check that Qdrant and an LLM key are configured in Settings and that documents are indexed.",
                "error": True,
            }
        )


if not st.session_state.chat_messages:
    st.info("Start by asking a question, or try one of these:")
    cols = st.columns(2)
    for i, question in enumerate(SUGGESTED_QUESTIONS):
        if cols[i % 2].button(question, key=f"suggest_{i}", use_container_width=True):
            _send(question)
            st.rerun()

for message in st.session_state.chat_messages:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])
        if message["role"] == "assistant" and not message.get("error"):
            meta = [RAG_LABELS.get(message.get("rag_type", ""), message.get("rag_type", ""))]
            if message.get("latency_ms") is not None:
                meta.append(f"{message['latency_ms']} ms")
            if message.get("tokens_used") is not None:
                meta.append(f"~{message['tokens_used']} tokens")
            st.caption(" · ".join(meta))
            sources = message.get("sources") or []
            if sources:
                with st.expander(f"Sources ({len(sources)})"):
                    for src in sources:
                        label = src.get("title") or src.get("url") or "Untitled"
                        url = src.get("url")
                        st.markdown(f"- [{label}]({url})" if url else f"- {label}")

prompt = st.chat_input("Ask anything about your knowledge base…")
if prompt:
    _send(prompt)
    st.rerun()

st.caption("Crawlect AI uses AI and may make mistakes. Verify critical information against the original source.")
