"""Shared Streamlit helpers: cached singletons, labels, and small chart builders."""

from __future__ import annotations

from typing import Any

import plotly.graph_objects as go
import streamlit as st

from . import config, db
from .jobs import JobRegistry

RAG_LABELS = {
    "vector": "Vector RAG",
    "vectorless": "PageIndex RAG",
    "graph_vector": "Graph+Vector RAG",
}
RAG_COLORS = {"vector": "#3b82f6", "vectorless": "#10b981", "graph_vector": "#a855f7"}
RAG_DESCRIPTIONS = {
    "vector": "Qdrant semantic search + embeddings",
    "vectorless": "PageIndex-style tree index + LLM selection (no vector DB)",
    "graph_vector": "Vector anchors + FalkorDB graph expansion",
}
STATUS_COLORS = {
    "pending": "orange",
    "running": "blue",
    "completed": "green",
    "failed": "red",
}
MODELS = [
    "meta-llama/llama-3.1-8b-instruct:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "google/gemma-3-9b-it:free",
]
TRACE_METRICS = [
    ("context_relevance", "Context Relevance"),
    ("faithfulness", "Faithfulness"),
    ("completeness", "Completeness"),
    ("utilization", "Utilization"),
]


@st.cache_resource(show_spinner=False)
def get_store() -> db.Store:
    return db.Store(config.db_path())


@st.cache_resource(show_spinner=False)
def get_jobs() -> JobRegistry:
    return JobRegistry()


def score_color(value: float | None) -> str:
    if value is None:
        return "gray"
    if value >= 7:
        return "green"
    if value >= 4:
        return "orange"
    return "red"


def fmt(value: Any, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{float(value):.{digits}f}"


def avg(values: list[Any]) -> float | None:
    nums = [float(v) for v in values if v is not None]
    return sum(nums) / len(nums) if nums else None


def utilization_of(benchmark: dict[str, Any]) -> float | None:
    notes = benchmark.get("human_notes") or ""
    if notes.startswith("utilization:"):
        try:
            return float(notes.split(":", 1)[1])
        except ValueError:
            return None
    return None


def metrics_by_rag(benchmarks: list[dict[str, Any]], rag_types: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for rt in rag_types:
        items = [b for b in benchmarks if b.get("rag_type") == rt]
        if not items:
            out[rt] = {"count": 0}
            continue
        out[rt] = {
            "count": len(items),
            "avg_latency": round(avg([b.get("latency_ms") for b in items]) or 0),
            "context_relevance": avg([b.get("relevance_score") for b in items]),
            "faithfulness": avg([b.get("faithfulness_score") for b in items]),
            "completeness": avg([b.get("completeness_score") for b in items]),
            "utilization": avg([utilization_of(b) for b in items]),
        }
    return out


def radar_chart(metrics: dict[str, dict[str, Any]], rag_types: list[str]) -> go.Figure:
    categories = [label for _, label in TRACE_METRICS]
    fig = go.Figure()
    for rt in rag_types:
        m = metrics.get(rt) or {}
        values = [m.get(key) or 0 for key, _ in TRACE_METRICS]
        fig.add_trace(
            go.Scatterpolar(
                r=values + values[:1],
                theta=categories + categories[:1],
                name=RAG_LABELS.get(rt, rt),
                line={"color": RAG_COLORS.get(rt)},
                fill="toself",
                opacity=0.5,
            )
        )
    fig.update_layout(polar={"radialaxis": {"range": [0, 10]}}, margin={"l": 30, "r": 30, "t": 20, "b": 20}, height=340)
    return fig


def latency_chart(metrics: dict[str, dict[str, Any]], rag_types: list[str]) -> go.Figure:
    names = [RAG_LABELS.get(rt, rt) for rt in rag_types]
    values = [(metrics.get(rt) or {}).get("avg_latency") or 0 for rt in rag_types]
    fig = go.Figure(go.Bar(x=names, y=values, marker_color=[RAG_COLORS.get(rt) for rt in rag_types]))
    fig.update_layout(yaxis_title="ms", margin={"l": 20, "r": 20, "t": 20, "b": 20}, height=340)
    return fig

