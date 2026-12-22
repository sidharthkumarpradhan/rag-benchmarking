"""Crawlect AI: multi-RAG benchmarking and management platform (Streamlit entry point).

Run locally with:  streamlit run app.py
"""

import streamlit as st

st.set_page_config(page_title="Crawlect AI", page_icon=":material/hub:", layout="wide")

pages = [
    st.Page("views/chat.py", title="Chat", icon=":material/chat:", default=True),
    st.Page("views/benchmark.py", title="Benchmark", icon=":material/monitoring:"),
    st.Page("views/pipeline.py", title="Data pipeline", icon=":material/database:"),
    st.Page("views/documents.py", title="Documents", icon=":material/description:"),
    st.Page("views/github.py", title="GitHub tracker", icon=":material/code:"),
    st.Page("views/settings.py", title="Settings", icon=":material/settings:"),
]

st.navigation(pages).run()
