"""Document explorer: search and inspect everything the crawler has stored."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from crawlect import db
from crawlect.ui import get_store

PAGE_TYPES = ["general", "course", "faculty", "policy", "it_kb", "catalog", "news", "event", "admissions"]

st.title("Document explorer")
st.caption("Browse the crawled content, its index status and metadata.")

store = get_store()
docs = store.list(db.CRAWLED_DOCUMENT, order="-created_date", limit=1000)

f1, f2, f3 = st.columns([3, 1, 1])
query = f1.text_input("Search title or URL", placeholder="Search documents…", label_visibility="collapsed")
type_filter = f2.selectbox("Page type", ["All types", *PAGE_TYPES], label_visibility="collapsed")
status_filter = f3.selectbox("Status", ["All status", "raw", "indexed", "failed"], label_visibility="collapsed")

needle = query.lower().strip()
filtered = [
    d
    for d in docs
    if (not needle or needle in (d.get("title") or "").lower() or needle in (d.get("url") or "").lower())
    and (type_filter == "All types" or d.get("page_type") == type_filter)
    and (status_filter == "All status" or d.get("status") == status_filter)
]
st.caption(f"{len(filtered)} document(s)")

if not filtered:
    st.info("No documents found. Run a crawl from the Data pipeline page.")
else:
    frame = pd.DataFrame(
        [
            {
                "Title": d.get("title") or "(no title)",
                "URL": d.get("url"),
                "Type": d.get("page_type") or "general",
                "Status": d.get("status"),
                "Vector indexed": bool(d.get("vector_indexed")),
                "Words": d.get("word_count") or 0,
                "Crawled": (d.get("created_date") or "")[:16].replace("T", " "),
            }
            for d in filtered[:300]
        ]
    )
    event = st.dataframe(
        frame,
        hide_index=True,
        use_container_width=True,
        on_select="rerun",
        selection_mode="single-row",
        key="docs_table",
    )
    selected_rows = event.selection.rows if event and event.selection else []
    if selected_rows:
        doc = filtered[selected_rows[0]]
        with st.container(border=True):
            st.subheader(doc.get("title") or "(no title)")
            st.markdown(f"[{doc.get('url')}]({doc.get('url')})")
            st.caption(
                f"{doc.get('page_type') or 'general'} · {doc.get('status')} · "
                f"{doc.get('chunk_count') or 0} chunks · {(doc.get('word_count') or 0):,} words · {doc.get('source_domain') or ''}"
            )
            content = doc.get("content") or ""
            st.text_area("Content", content[:3000] + ("…" if len(content) > 3000 else "") or "No content", height=260, disabled=True)
    else:
        st.caption("Select a row to view its content.")
