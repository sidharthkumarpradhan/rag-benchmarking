"""Benchmark dashboard: create TRACe test runs, execute them in the background, and compare RAG types."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from crawlect import db
from crawlect.benchmark import run_benchmark
from crawlect.clients import ProviderError
from crawlect.rag import query_rag
from crawlect.ui import (
    MODELS,
    RAG_LABELS,
    STATUS_COLORS,
    TRACE_METRICS,
    fmt,
    get_jobs,
    get_store,
    latency_chart,
    metrics_by_rag,
    radar_chart,
    utilization_of,
)

store = get_store()
jobs = get_jobs()

st.title("RAG Benchmark")
st.caption("Evaluate RAG architectures with the TRACe framework: context relevance, utilization, faithfulness and completeness.")

if "bench_selected" not in st.session_state:
    st.session_state.bench_selected = None
if "bench_jobs" not in st.session_state:
    st.session_state.bench_jobs = {}  # test_run_id -> job_id


@st.dialog("New test run")
def _create_run_dialog() -> None:
    name = st.text_input("Run name", placeholder="e.g. Baseline benchmark v1")
    description = st.text_area("Description", placeholder="Optional notes about this run")
    model = st.selectbox("LLM model", MODELS, format_func=lambda m: m.split("/")[-1])
    rag_types = st.multiselect(
        "RAG types to test",
        options=list(RAG_LABELS),
        default=["vector", "vectorless"],
        format_func=lambda k: RAG_LABELS[k],
    )
    st.info("A benchmark runs 10 queries per RAG type with LLM-judge scoring. Expect 2–5 minutes. Index documents first.")
    if st.button("Create test run", type="primary", disabled=not name or not rag_types):
        run = store.create(
            db.TEST_RUN,
            {
                "name": name,
                "description": description,
                "model_used": model,
                "status": "pending",
                "rag_types_tested": rag_types,
            },
        )
        st.session_state.bench_selected = run["id"]
        st.rerun()


left, right = st.columns([1, 3], gap="large")

with left:
    head_a, head_b = st.columns([2, 1])
    head_a.subheader("Test runs")
    if head_b.button("New", icon=":material/add:"):
        _create_run_dialog()

    runs = store.list(db.TEST_RUN, limit=20)
    if not runs:
        st.caption("No test runs yet. Create one to start benchmarking.")
    for run in runs:
        label = run.get("name") or "Untitled"
        status = run.get("status") or "pending"
        winner = RAG_LABELS.get(run.get("winner") or "", "")
        with st.container(border=True):
            st.markdown(f"**{label}**")
            st.markdown(f":{STATUS_COLORS.get(status, 'gray')}-badge[{status}]" + (f" · 🏆 {winner}" if winner else ""))
            if st.button("Open", key=f"open_{run['id']}", use_container_width=True):
                st.session_state.bench_selected = run["id"]
                st.rerun()

selected_id = st.session_state.bench_selected
selected = store.get(db.TEST_RUN, selected_id) if selected_id else None

with right:
    if not selected:
        st.info("Select a test run on the left, or create a new one.")
        for key, label in TRACE_METRICS:
            st.markdown(f"**{key[:2].upper()} · {label}**")
        st.stop()

    rag_types = selected.get("rag_types_tested") or ["vector", "vectorless"]

    def _current_job() -> dict | None:
        job_id = st.session_state.bench_jobs.get(selected["id"])
        return jobs.get(job_id)

    job = _current_job()
    running = bool((job and job["status"] == "running") or selected.get("status") == "running")

    head_a, head_b = st.columns([3, 1])
    with head_a:
        st.header(selected.get("name") or "Untitled")
        if selected.get("description"):
            st.caption(selected["description"])
        st.markdown(
            f":{STATUS_COLORS.get(selected.get('status') or 'pending', 'gray')}-badge[{selected.get('status') or 'pending'}] "
            f"· model `{(selected.get('model_used') or '').split('/')[-1]}`"
            + (f" · 🏆 **{RAG_LABELS.get(selected.get('winner'), selected.get('winner'))}**" if selected.get("winner") else "")
        )
    with head_b:
        if st.button(
            "Run benchmark" if selected.get("status") != "completed" else "Re-run benchmark",
            icon=":material/play_arrow:",
            type="primary",
            disabled=running,
            use_container_width=True,
        ):
            job_id = jobs.submit(
                f"benchmark-{selected['id'][:6]}",
                run_benchmark,
                store,
                selected["id"],
                rag_types=rag_types,
                model=selected.get("model_used"),
                use_llm_judge=True,
            )
            st.session_state.bench_jobs[selected["id"]] = job_id
            st.rerun()

    if job and job["status"] == "failed":
        st.error(f"Benchmark failed: {job['error']}")

    @st.fragment(run_every=3 if running else None)
    def _live() -> None:
        current = store.get(db.TEST_RUN, selected["id"]) or selected
        benchmarks = store.list(db.QUERY_BENCHMARK, order="created_date", where={"test_run_id": selected["id"]})
        still_running = current.get("status") == "running"
        if still_running:
            st.info("Benchmark running: queries across RAG types, scored by the LLM judge. Results appear as they arrive.")

        tab_overview, tab_categories, tab_results = st.tabs(
            ["Overview", "By category", f"Results ({len(benchmarks)})"]
        )
        metrics = metrics_by_rag(benchmarks, rag_types)

        with tab_overview:
            st.caption("TRACe evaluation scores (LLM-as-judge, 0–10)")
            cols = st.columns(len(rag_types))
            for col, rt in zip(cols, rag_types):
                m = metrics.get(rt) or {}
                with col, st.container(border=True):
                    st.markdown(f"**{RAG_LABELS.get(rt, rt)}**")
                    if not m.get("count"):
                        st.caption("No data yet")
                        continue
                    a, b = st.columns(2)
                    a.metric("Context relevance", fmt(m.get("context_relevance")))
                    b.metric("Faithfulness", fmt(m.get("faithfulness")))
                    a.metric("Completeness", fmt(m.get("completeness")))
                    b.metric("Utilization", fmt(m.get("utilization")))
                    st.caption(f"{m.get('count')} queries · avg {m.get('avg_latency')} ms")

            if benchmarks:
                c1, c2 = st.columns(2)
                c1.markdown("**TRACe radar**")
                c1.plotly_chart(radar_chart(metrics, rag_types), use_container_width=True)
                c2.markdown("**Latency (ms)**")
                c2.plotly_chart(latency_chart(metrics, rag_types), use_container_width=True)
            elif not still_running:
                st.info("No benchmark data yet. Click **Run benchmark** to evaluate every RAG type.")

            st.divider()
            st.markdown("**Manual query** — saved to this run and scored by the judge when you run a benchmark")
            q_col, rag_col, btn_col = st.columns([4, 2, 1])
            manual_query = q_col.text_input("Query", key="manual_query", label_visibility="collapsed", placeholder="Enter a test query…")
            manual_rag = rag_col.selectbox("RAG", rag_types, key="manual_rag", format_func=lambda k: RAG_LABELS.get(k, k), label_visibility="collapsed")
            if btn_col.button("Run", key="manual_run", disabled=not manual_query, use_container_width=True):
                try:
                    with st.spinner("Querying…"):
                        result = query_rag(
                            store,
                            manual_query,
                            manual_rag,
                            model=selected.get("model_used"),
                            save_benchmark=True,
                            test_run_id=selected["id"],
                        )
                    st.success(f"{RAG_LABELS[manual_rag]} answered in {result['latency_ms']} ms")
                    st.markdown(result["response"])
                except (ProviderError, ValueError) as exc:
                    st.error(str(exc))

        with tab_categories:
            if not benchmarks:
                st.info("Run the benchmark to see scores by category.")
            else:
                categories = sorted({b.get("query_category") or "general" for b in benchmarks})
                rows = []
                for cat in categories:
                    row: dict[str, object] = {"Category": cat.replace("_", " ")}
                    for rt in rag_types:
                        items = [b for b in benchmarks if (b.get("query_category") or "general") == cat and b.get("rag_type") == rt]
                        scored = [b for b in items if b.get("relevance_score") is not None]
                        if not items:
                            row[RAG_LABELS.get(rt, rt)] = "—"
                        elif not scored:
                            row[RAG_LABELS.get(rt, rt)] = f"{len(items)} queries"
                        else:
                            vals = [
                                (b["relevance_score"] + (b.get("faithfulness_score") or 0) + (b.get("completeness_score") or 0)) / 3
                                for b in scored
                            ]
                            row[RAG_LABELS.get(rt, rt)] = round(sum(vals) / len(vals), 1)
                    rows.append(row)
                st.caption("Composite = mean of context relevance, faithfulness and completeness (0–10)")
                st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)

        with tab_results:
            if not benchmarks:
                st.info("No results yet. Run the benchmark first.")
            else:
                frame = pd.DataFrame(
                    [
                        {
                            "Query": b.get("query_text"),
                            "RAG": RAG_LABELS.get(b.get("rag_type"), b.get("rag_type")),
                            "Relevance": b.get("relevance_score"),
                            "Utilization": utilization_of(b),
                            "Faithfulness": b.get("faithfulness_score"),
                            "Completeness": b.get("completeness_score"),
                            "Latency (ms)": b.get("latency_ms"),
                            "Response": b.get("response_text"),
                        }
                        for b in benchmarks
                    ]
                )
                st.dataframe(frame, hide_index=True, use_container_width=True, height=420)

    _live()
