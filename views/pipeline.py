"""Data pipeline: end-to-end benchmark, multi-agent orchestration, crawl jobs and the audit trail."""

from __future__ import annotations

from datetime import datetime

import pandas as pd
import streamlit as st

from crawlect import db
from crawlect.benchmark import crawl_and_benchmark
from crawlect.crawl import crawl_firecrawl_job, index_raw_documents
from crawlect.pipeline import AGENT_ORDER, DEFAULT_GOAL, run_multi_agent_pipeline
from crawlect.ui import (
    RAG_DESCRIPTIONS,
    RAG_LABELS,
    STATUS_COLORS,
    get_jobs,
    get_store,
    latency_chart,
    metrics_by_rag,
    radar_chart,
)

store = get_store()
jobs = get_jobs()

for key, default in {
    "e2e_job": None,
    "pipe_session": None,
    "pipe_job": None,
    "crawl_urls": ["https://en.wikipedia.org/wiki/Retrieval-augmented_generation"],
}.items():
    st.session_state.setdefault(key, default)

AGENT_ICONS = {
    "Orchestrator": ":material/psychology:",
    "Crawler": ":material/travel_explore:",
    "Indexer": ":material/database:",
    "RAGQuery": ":material/search:",
    "LLMJudge": ":material/gavel:",
    "Reporter": ":material/description:",
}


def _badge(status: str) -> str:
    return f":{STATUS_COLORS.get(status, 'gray')}-badge[{status}]"


st.title("Data pipeline")
st.caption("Crawl websites, index them for retrieval, benchmark RAG architectures, and run the multi-agent pipeline.")

tab_e2e, tab_agents, tab_crawl, tab_audit = st.tabs(
    ["3-RAG benchmark", "Multi-agent run", "Crawl & index", "Audit trail"]
)

# ── 3-RAG benchmark (end to end) ─────────────────────────────────────────────

with tab_e2e:
    st.subheader("Crawl a website, index it, and benchmark all three RAG architectures")
    st.caption("Uses the built-in crawler and Qdrant. Needs QDRANT_URL, QDRANT_API_KEY and a HuggingFace or Fireworks key for embeddings.")

    cols = st.columns(3)
    for col, rt in zip(cols, RAG_LABELS):
        col.info(f"**{RAG_LABELS[rt]}**\n\n{RAG_DESCRIPTIONS[rt]}")

    url = st.text_input("Target website URL", value="https://en.wikipedia.org/wiki/Retrieval-augmented_generation", key="e2e_url")
    quick = st.columns(3)
    for col, candidate in zip(quick, [
        "https://en.wikipedia.org/wiki/Retrieval-augmented_generation",
        "https://www.fairfield.edu",
        "https://docs.python.org/3/",
    ]):
        if col.button(candidate.split("//")[1].split("/")[0], key=f"quick_{candidate}", use_container_width=True):
            st.session_state.e2e_url = candidate
            st.rerun()
    c1, c2 = st.columns([1, 3])
    max_pages = c1.number_input("Max pages", min_value=5, max_value=25, value=15, key="e2e_pages")
    e2e_rags = c2.multiselect("RAG types", list(RAG_LABELS), default=list(RAG_LABELS), format_func=lambda k: RAG_LABELS[k], key="e2e_rags")

    e2e_job = jobs.get(st.session_state.e2e_job)
    e2e_running = bool(e2e_job and e2e_job["status"] == "running")
    if st.button("Start end-to-end benchmark", type="primary", disabled=e2e_running or not url or not e2e_rags, icon=":material/play_arrow:"):
        st.session_state.e2e_job = jobs.submit(
            "e2e",
            crawl_and_benchmark,
            store,
            url,
            max_pages=int(max_pages),
            rag_types=list(e2e_rags),
        )
        st.rerun()

    @st.fragment(run_every=2 if e2e_running else None)
    def _e2e_live() -> None:
        job = jobs.get(st.session_state.e2e_job)
        if not job:
            return
        if job["status"] == "failed":
            st.error(job["error"])
            return
        meta = job["meta"]
        test_run = store.get(db.TEST_RUN, meta["test_run_id"]) if meta.get("test_run_id") else None
        if job["status"] == "running" and not test_run:
            st.info(f"Crawling… {meta.get('pages_crawled', 0)} page(s) so far")
            return
        if not test_run:
            return
        benchmarks = store.list(db.QUERY_BENCHMARK, order="created_date", where={"test_run_id": test_run["id"]})
        rag_types = test_run.get("rag_types_tested") or list(RAG_LABELS)
        running = test_run.get("status") == "running"

        st.markdown(f"Run status: {_badge(test_run.get('status') or 'running')}")
        if running:
            st.info(f"Benchmarking {len(rag_types)} RAG type(s) with LLM-as-judge scoring. This can take a few minutes.")
        m = st.columns(3)
        m[0].metric("Pages crawled", meta.get("pages_crawled", 0))
        m[1].metric("Queries scored", len(benchmarks))
        m[2].metric("Winner", RAG_LABELS.get(test_run.get("winner") or "", "—"))

        if benchmarks:
            metrics = metrics_by_rag(benchmarks, rag_types)
            st.markdown("**TRACe scores (0–10)**")
            table = pd.DataFrame(
                [
                    {
                        "Metric": label,
                        **{RAG_LABELS.get(rt, rt): (round(metrics[rt][key], 1) if metrics[rt].get(key) is not None else None) for rt in rag_types},
                    }
                    for key, label in [
                        ("context_relevance", "Context relevance"),
                        ("faithfulness", "Faithfulness"),
                        ("completeness", "Completeness"),
                        ("utilization", "Utilization"),
                    ]
                ]
                + [{"Metric": "Avg latency (ms)", **{RAG_LABELS.get(rt, rt): metrics[rt].get("avg_latency") for rt in rag_types}}]
            )
            st.dataframe(table, hide_index=True, use_container_width=True)
            g1, g2 = st.columns(2)
            g1.plotly_chart(radar_chart(metrics, rag_types), use_container_width=True)
            g2.plotly_chart(latency_chart(metrics, rag_types), use_container_width=True)
            with st.expander(f"Per-query results ({len(benchmarks)})"):
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "RAG": RAG_LABELS.get(b.get("rag_type"), b.get("rag_type")),
                                "Query": b.get("query_text"),
                                "CR": b.get("relevance_score"),
                                "F": b.get("faithfulness_score"),
                                "C": b.get("completeness_score"),
                                "Latency (ms)": b.get("latency_ms"),
                            }
                            for b in benchmarks
                        ]
                    ),
                    hide_index=True,
                    use_container_width=True,
                )

    _e2e_live()

# ── Multi-agent run ──────────────────────────────────────────────────────────

with tab_agents:
    st.subheader("Multi-agent orchestration")
    st.caption("Orchestrator → Crawler → Indexer → RAGQuery → LLMJudge → Reporter. Agents exchange AMP messages and share state.")

    goal = st.text_area("Pipeline goal", value=DEFAULT_GOAL, height=90, key="pipe_goal")
    if st.button("Run multi-agent pipeline", type="primary", icon=":material/bolt:"):
        session = store.create(
            db.PIPELINE_SESSION,
            {
                "name": f"Demo run — {datetime.now():%b %d %H:%M}",
                "pipeline_type": "demo_run",
                "status": "pending",
                "shared_state": {},
                "agents_completed": [],
                "total_agents": len(AGENT_ORDER),
                "completed_agents": 0,
                "total_tokens": 0,
            },
        )
        st.session_state.pipe_session = session["id"]
        st.session_state.pipe_job = jobs.submit("pipeline", run_multi_agent_pipeline, store, session["id"], goal)
        st.rerun()

    sessions = store.list(db.PIPELINE_SESSION, limit=20)
    if not sessions:
        st.caption("No pipeline runs yet.")
    else:
        ids = [s["id"] for s in sessions]
        current_id = st.session_state.pipe_session if st.session_state.pipe_session in ids else ids[0]
        chosen = st.selectbox(
            "Pipeline session",
            ids,
            index=ids.index(current_id),
            format_func=lambda i: next((f"{s.get('name')} · {s.get('status')}" for s in sessions if s["id"] == i), i),
            key="pipe_pick",
        )
        st.session_state.pipe_session = chosen
        active = next(s for s in sessions if s["id"] == chosen)
        pipe_job = jobs.get(st.session_state.pipe_job)
        live = active.get("status") == "running"

        @st.fragment(run_every=2 if live else None)
        def _agents_live() -> None:
            session = store.get(db.PIPELINE_SESSION, chosen) or active
            runs = store.list(db.AGENT_RUN, order="created_date", where={"pipeline_id": chosen})
            by_name = {r.get("agent_name"): r for r in runs}
            total = session.get("total_agents") or len(AGENT_ORDER)
            done = session.get("completed_agents") or 0

            st.markdown(f"{_badge(session.get('status') or 'pending')} · {done}/{total} agents · {session.get('total_tokens') or 0} tokens")
            st.progress(min(1.0, done / max(total, 1)))
            if session.get("status") == "failed":
                st.error(session.get("error") or "Pipeline failed")
            if pipe_job and pipe_job["status"] == "failed" and not session.get("error"):
                st.error(pipe_job["error"])

            cols = st.columns(len(AGENT_ORDER))
            for col, name in zip(cols, AGENT_ORDER):
                status = (by_name.get(name) or {}).get("status") or "pending"
                with col, st.container(border=True):
                    st.markdown(f"{AGENT_ICONS[name]} **{name}**")
                    st.markdown(_badge(status) if status != "pending" else ":gray-badge[pending]")

            if runs:
                st.markdown("**Execution log**")
                for run in runs:
                    with st.expander(f"{run.get('agent_name')} · {run.get('status')}", expanded=run.get("status") == "running"):
                        if run.get("reasoning"):
                            st.write(run["reasoning"])
                        if run.get("error"):
                            st.error(run["error"])
                        if run.get("tool_calls"):
                            st.json(run["tool_calls"], expanded=False)
                        if run.get("output_message"):
                            with st.expander("AMP output message"):
                                st.json(run["output_message"], expanded=False)

            if session.get("status") == "completed" and session.get("final_output"):
                report = session["final_output"]
                st.markdown("### Final report")
                st.write(report.get("executive_summary") or "")
                for rec in report.get("recommendations") or []:
                    st.markdown(f"- {rec}")
                evals = report.get("evaluations") or []
                if evals:
                    st.dataframe(
                        pd.DataFrame(
                            [
                                {
                                    "Query": e.get("query"),
                                    "RAG": RAG_LABELS.get(e.get("rag_type"), e.get("rag_type")),
                                    "Context relevance": e.get("context_relevance"),
                                    "Faithfulness": e.get("faithfulness"),
                                    "Completeness": e.get("completeness"),
                                    "Utilization": e.get("utilization"),
                                }
                                for e in evals
                            ]
                        ),
                        hide_index=True,
                        use_container_width=True,
                    )

            shared = session.get("shared_state") or {}
            if shared:
                with st.expander("Shared state"):
                    st.json(shared, expanded=False)

        _agents_live()

# ── Crawl and index ──────────────────────────────────────────────────────────

with tab_crawl:
    st.subheader("Crawl & index")
    docs = store.list(db.CRAWLED_DOCUMENT, limit=500)
    raw_count = sum(1 for d in docs if d.get("status") == "raw")
    stats = st.columns(4)
    stats[0].metric("Documents", len(docs))
    stats[1].metric("Vector indexed", sum(1 for d in docs if d.get("vector_indexed")))
    stats[2].metric("Awaiting index", raw_count)
    stats[3].metric("Pipeline runs", store.count(db.PIPELINE_SESSION))

    index_job = jobs.get(st.session_state.get("index_job"))
    index_running = bool(index_job and index_job["status"] == "running")
    b1, b2 = st.columns(2)
    with b1:
        with st.popover("Start crawl", icon=":material/travel_explore:", use_container_width=True):
            job_name = st.text_input("Job name", value="New crawl job", key="crawl_name")
            new_url = st.text_input("Add seed URL", placeholder="https://…", key="crawl_new_url")
            if st.button("Add URL", key="crawl_add") and new_url.strip():
                if new_url.strip() not in st.session_state.crawl_urls:
                    st.session_state.crawl_urls.append(new_url.strip())
                st.rerun()
            for u in list(st.session_state.crawl_urls):
                st.caption(f"• {u}")
            depth = st.number_input("Max depth", min_value=1, max_value=5, value=2, key="crawl_depth")
            limit = st.number_input("Max pages", min_value=10, max_value=500, value=100, key="crawl_limit")
            if st.button("Start crawling", type="primary", disabled=not st.session_state.crawl_urls, key="crawl_go"):
                job = store.create(
                    db.CRAWL_JOB,
                    {
                        "name": job_name,
                        "urls": list(st.session_state.crawl_urls),
                        "max_depth": int(depth),
                        "max_pages": int(limit),
                        "crawl_type": "manual",
                        "status": "pending",
                    },
                )
                jobs.submit(
                    "crawl",
                    crawl_firecrawl_job,
                    store,
                    job["id"],
                    list(st.session_state.crawl_urls),
                    max_depth=int(depth),
                    max_pages=int(limit),
                )
                st.rerun()
    with b2:
        if st.button(
            f"Index {raw_count} raw document(s) into Qdrant",
            icon=":material/database:",
            disabled=index_running or raw_count == 0,
            use_container_width=True,
        ):
            st.session_state.index_job = jobs.submit("index", index_raw_documents, store)
            st.rerun()

    if index_job and index_job["status"] == "completed":
        result = index_job["result"] or {}
        st.success(f"Indexed {result.get('indexed', 0)} document(s).")
        for err in result.get("errors") or []:
            st.warning(err)
    elif index_job and index_job["status"] == "failed":
        st.error(index_job["error"])

    jobs_list = store.list(db.CRAWL_JOB, limit=20)
    if jobs_list:
        st.markdown("**Crawl jobs**")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Job": j.get("name"),
                        "Status": j.get("status"),
                        "Pages": f"{j.get('pages_crawled') or 0} / {j.get('pages_total') or j.get('max_pages') or '?'}",
                        "Started": j.get("started_at"),
                        "Error": j.get("error_message"),
                    }
                    for j in jobs_list
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )

    st.markdown("**Crawled documents**")
    if docs:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Title": d.get("title") or "(no title)",
                        "URL": d.get("url"),
                        "Type": d.get("page_type"),
                        "Words": d.get("word_count"),
                        "Status": d.get("status"),
                    }
                    for d in docs[:30]
                ]
            ),
            hide_index=True,
            use_container_width=True,
        )
    else:
        st.info("No documents yet. Start a crawl to populate the knowledge base.")

# ── Audit trail ──────────────────────────────────────────────────────────────

with tab_audit:
    st.subheader("Audit trail: all pipeline sessions")
    sessions = store.list(db.PIPELINE_SESSION, limit=100)
    if not sessions:
        st.info("No pipeline runs yet. Launch one from the Multi-agent run tab.")
    for s in sessions:
        with st.container(border=True):
            a, b = st.columns([4, 1])
            a.markdown(f"**{s.get('name')}** · {_badge(s.get('status') or 'pending')}")
            a.caption(
                f"{s.get('completed_agents') or 0}/{s.get('total_agents') or len(AGENT_ORDER)} agents · "
                f"{s.get('total_tokens') or 0} tokens · {s.get('created_date', '')[:16].replace('T', ' ')}"
            )
            summary = (s.get("final_output") or {}).get("executive_summary")
            if summary:
                a.write(summary)
            if b.button("Open", key=f"audit_{s['id']}"):
                st.session_state.pipe_session = s["id"]
                st.rerun()
