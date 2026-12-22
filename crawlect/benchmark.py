"""TRACe benchmark runners: a fixed query set across RAG architectures, with
LLM-judge scoring and a winner per test run."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable
from urllib.parse import urlparse

from . import clients, config, db
from .clients import ProviderError, Qdrant, complete, embed
from .crawl import Report, crawl_bfs, _noop
from .rag import (
    DEFAULT_MODEL,
    chunk_text,
    judge,
    keyword_retrieve,
    point_id,
    query_rag,
    trace_fields,
)

log = logging.getLogger("crawlect")

DEFAULT_TEST_QUERIES: list[dict[str, str]] = [
    {"text": "What are the admission requirements for Fairfield University?", "category": "admissions", "reference": "Fairfield University requires SAT/ACT scores, high school transcripts, recommendations, and a personal essay for undergraduate admission."},
    {"text": "How do I reset my Fairfield University password?", "category": "it_support", "reference": "Students can reset their Fairfield University password through the IT Help Desk portal or by contacting the IT department directly."},
    {"text": "What undergraduate programs does Fairfield offer?", "category": "academic", "reference": "Fairfield University offers undergraduate programs through the College of Arts and Sciences, Dolan School of Business, School of Engineering, School of Nursing, and School of Education."},
    {"text": "What is the tuition cost for Fairfield University?", "category": "financial", "reference": "Fairfield University tuition varies by program; undergraduate tuition is approximately $60,000 per year including fees."},
    {"text": "Where is the Dolan School of Business located?", "category": "campus_life", "reference": "The Dolan School of Business is located on the Fairfield University main campus in Fairfield, Connecticut."},
    {"text": "How do I connect to Fairfield WiFi?", "category": "it_support", "reference": "Students connect to Fairfield WiFi using their university credentials through the eduroam or FairfieldU-Secure networks."},
    {"text": "What are the library hours at Fairfield University?", "category": "campus_life", "reference": "The DiMenna-Nyselius Library at Fairfield University has varying hours during the semester and exam periods."},
    {"text": "How do I apply for financial aid at Fairfield University?", "category": "financial", "reference": "Students apply for financial aid at Fairfield University by completing the FAFSA and submitting required documents to the Financial Aid Office."},
    {"text": "Who are the faculty in the Computer Science department?", "category": "faculty", "reference": "The Computer Science department at Fairfield University has faculty members with expertise in algorithms, AI, systems, and software engineering."},
    {"text": "What graduate programs are available at Fairfield University?", "category": "academic", "reference": "Fairfield University offers graduate programs in business (MBA), education, engineering, nursing, and social work among others."},
]

E2E_QUERIES: list[dict[str, str]] = [
    {"text": "What is this website about?", "category": "general"},
    {"text": "What are the main topics covered here?", "category": "general"},
    {"text": "Who is the target audience for this content?", "category": "general"},
    {"text": "What key information can I find here?", "category": "general"},
    {"text": "Summarize the most important content on this site.", "category": "general"},
]

ALL_RAG_TYPES = ("vector", "vectorless", "graph_vector")
_AVG = lambda xs: sum(xs) / len(xs) if xs else 0.0  # noqa: E731
_R1 = lambda v: round(v * 10) / 10  # noqa: E731


def _safe_complete(prompt: str, max_tokens: int) -> tuple[str, int]:
    """LLM call that returns ('', 0) instead of raising, as the original runners did."""
    try:
        done = complete([{"role": "user", "content": prompt}], max_tokens=max_tokens)
        return done.text, done.tokens
    except ProviderError as exc:
        log.warning("LLM call failed: %s", exc)
        return "", 0


def _safe_embed(text: str) -> list[float] | None:
    try:
        return embed(text)
    except ProviderError as exc:
        log.warning("Embedding failed: %s", exc)
        return None


def _safe_search(vector: list[float] | None, limit: int) -> list[dict[str, Any]]:
    if not vector:
        return []
    try:
        return Qdrant().search(vector, limit)
    except ProviderError as exc:
        log.warning("Qdrant search failed: %s", exc)
        return []


def _graph_expand(hits: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    if not config.falkordb_url() or not hits:
        return []
    urls = ", ".join(f"'{h['payload'].get('url')}'" for h in hits)
    return clients.graph_query(
        "MATCH (d:Document)-[:RELATED_TO*1..2]->(r:Document) "
        f"WHERE d.url IN [{urls}] RETURN r.title, r.content, r.url LIMIT {int(limit)}"
    )


def _composite_winner(
    rag_types: list[str],
    agg: dict[str, dict[str, list[float]]],
    penalty: Callable[[float], float],
) -> str | None:
    def score(rt: str) -> float | None:
        a = agg[rt]
        if not a["lat"]:
            return None
        quality = (_AVG(a["cr"]) + _AVG(a["f"]) + _AVG(a["c"]) + _AVG(a["u"])) / 4
        return quality - penalty(_AVG(a["lat"]))

    ranked = [(rt, s) for rt in rag_types if (s := score(rt)) is not None]
    ranked.sort(key=lambda x: x[1], reverse=True)
    return ranked[0][0] if ranked else None


def _new_agg(rag_types: list[str]) -> dict[str, dict[str, list[float]]]:
    return {rt: {"lat": [], "tok": [], "cr": [], "u": [], "f": [], "c": []} for rt in rag_types}


def run_benchmark(
    store: db.Store,
    test_run_id: str,
    queries: list[dict[str, str]] | None = None,
    rag_types: list[str] | None = None,
    model: str | None = None,
    use_llm_judge: bool = True,
    report: Report = None,
) -> dict[str, Any]:
    """Run the query set through each RAG type and score the answers (runBenchmark)."""
    report = report or _noop
    queries = queries or DEFAULT_TEST_QUERIES
    rag_types = rag_types or ["vector", "vectorless"]
    model = model or DEFAULT_MODEL

    store.update(
        db.TEST_RUN,
        test_run_id,
        {
            "status": "running",
            "started_at": db.now_iso(),
            "rag_types_tested": rag_types,
            "model_used": model,
            "query_count": len(queries) * len(rag_types),
        },
    )
    agg = _new_agg(rag_types)

    for q in queries:
        for rt in rag_types:
            try:
                res = query_rag(store, q["text"], rt, model=model, save_benchmark=False)
            except (ProviderError, ValueError) as exc:
                log.error("Failed %s for %r: %s", rt, q["text"], exc)
                continue
            scores = None
            if use_llm_judge:
                context = "\n".join(
                    str(s.get("text") or s.get("title") or s.get("url") or "") for s in res["sources"]
                ) or res.get("context_text", "")
                scores = judge(q["text"], context, res["response"], q.get("reference"))
            store.create(
                db.QUERY_BENCHMARK,
                {
                    "query_text": q["text"],
                    "query_category": q.get("category") or "general",
                    "rag_type": rt,
                    "response_text": res["response"],
                    "sources_cited": [s.get("url") for s in res["sources"] if s.get("url")],
                    "latency_ms": res["latency_ms"],
                    "tokens_used": res["tokens_used"],
                    "model_used": model,
                    "test_run_id": test_run_id,
                    **trace_fields(scores),
                },
            )
            a = agg[rt]
            a["lat"].append(res["latency_ms"])
            a["tok"].append(res["tokens_used"])
            if scores:
                a["cr"].append(scores["context_relevance"])
                a["u"].append(scores["utilization"])
                a["f"].append(scores["faithfulness"])
                a["c"].append(scores["completeness"])
        report(queries_done=queries.index(q) + 1)

    updates: dict[str, Any] = {"status": "completed", "completed_at": db.now_iso()}
    for rt in rag_types:
        key = "graph" if rt == "graph_vector" else rt
        updates[f"avg_latency_{key}"] = round(_AVG(agg[rt]["lat"]))
        if agg[rt]["cr"]:
            updates[f"avg_relevance_{key}"] = _R1(_AVG(agg[rt]["cr"]))
    updates["winner"] = _composite_winner(rag_types, agg, lambda lat: min(5.0, lat / 2000)) or rag_types[0]
    updates["notes"] = " | ".join(
        f"{rt}: no data" if not agg[rt]["lat"] else
        f"{rt}: CR={_R1(_AVG(agg[rt]['cr']))}, F={_R1(_AVG(agg[rt]['f']))}, "
        f"C={_R1(_AVG(agg[rt]['c']))}, U={_R1(_AVG(agg[rt]['u']))}, lat={round(_AVG(agg[rt]['lat']))}ms"
        for rt in rag_types
    )
    store.update(db.TEST_RUN, test_run_id, updates)
    return {
        "success": True,
        "test_run_id": test_run_id,
        "queries_run": len(queries),
        "rag_types": rag_types,
        "winner": updates["winner"],
    }


def crawl_and_benchmark(
    store: db.Store,
    seed_url: str,
    max_pages: int = 15,
    rag_types: list[str] | None = None,
    report: Report = None,
) -> dict[str, Any]:
    """End-to-end run: crawl, index into Qdrant, then benchmark every RAG type (crawlAndBenchmark)."""
    report = report or _noop
    rag_types = rag_types or list(ALL_RAG_TYPES)
    host = urlparse(seed_url).hostname or seed_url
    job_id, crawled = crawl_bfs(store, seed_url, max_pages, report=report)

    test_run = store.create(
        db.TEST_RUN,
        {
            "name": f"3-RAG Benchmark — {host}",
            "description": f"{len(crawled)} pages crawled. Benchmarking: {', '.join(rag_types)}.",
            "status": "running",
            "started_at": db.now_iso(),
            "rag_types_tested": rag_types,
            "model_used": DEFAULT_MODEL,
        },
    )
    report(test_run_id=test_run["id"])

    indexed_chunks = _index_crawled(store, crawled)

    docs = crawled or store.list(db.CRAWLED_DOCUMENT, limit=200)
    agg = _new_agg(rag_types)
    for q in E2E_QUERIES:
        for rt in rag_types:
            t0 = time.time()
            if rt == "vector":
                hits = _safe_search(_safe_embed(q["text"]), 5)
                context = "\n".join(
                    f"[{i + 1}: {h['payload'].get('title') or h['payload'].get('url')}]\n{h['payload'].get('text', '')}"
                    for i, h in enumerate(hits)
                )
                sources = [h["payload"].get("url") for h in hits if h["payload"].get("url")]
                response, tokens = _safe_complete(
                    f"Answer the question using ONLY the context below. Be concise.\n\nContext:\n{context}\n\nQuestion: {q['text']}\nAnswer:",
                    300,
                )
            elif rt == "vectorless":
                matches = keyword_retrieve(q["text"], docs, limit=5, content_chars=600)
                context = "\n".join(f"[{i + 1}: {m['doc'].get('title') or m['doc'].get('url')}]\n{m['snippet']}" for i, m in enumerate(matches))
                sources = [m["doc"].get("url") for m in matches if m["doc"].get("url")]
                response, tokens = _safe_complete(
                    f"Answer the question using ONLY the context below. Be concise.\n\nContext:\n{context or 'No matching content found.'}\n\nQuestion: {q['text']}\nAnswer:",
                    300,
                )
            else:  # graph_vector
                hits = _safe_search(_safe_embed(q["text"]), 3)
                graph_rows = _graph_expand(hits, 5)
                vector_ctx = "\n\n".join(
                    f"[Vector {i + 1}: {h['payload'].get('title')}]\n{h['payload'].get('text', '')}" for i, h in enumerate(hits)
                )
                graph_ctx = "\n\n".join(
                    f"[Graph: {r.get('r.title')}]\n{(r.get('r.content') or '')[:400]}" for r in graph_rows
                )
                context = "\n\n--- Graph Context ---\n\n".join(p for p in (vector_ctx, graph_ctx) if p)
                sources = [h["payload"].get("url") for h in hits if h["payload"].get("url")]
                response, tokens = _safe_complete(
                    f"Answer the question using vector + graph context. Be concise.\n\nContext:\n{context or 'No content found.'}\n\nQuestion: {q['text']}\nAnswer:",
                    300,
                )

            latency = int((time.time() - t0) * 1000)
            scores = judge(q["text"], context, response)
            store.create(
                db.QUERY_BENCHMARK,
                {
                    "query_text": q["text"],
                    "query_category": q["category"],
                    "rag_type": rt,
                    "response_text": response,
                    "sources_cited": sources,
                    "latency_ms": latency,
                    "tokens_used": tokens or -(-len(context + response) // 4),
                    "model_used": DEFAULT_MODEL,
                    "test_run_id": test_run["id"],
                    **trace_fields(scores),
                },
            )
            a = agg[rt]
            a["lat"].append(latency)
            if scores:
                a["cr"].append(scores["context_relevance"])
                a["f"].append(scores["faithfulness"])
                a["c"].append(scores["completeness"])
                a["u"].append(scores["utilization"])

    updates: dict[str, Any] = {
        "status": "completed",
        "completed_at": db.now_iso(),
        "winner": _composite_winner(rag_types, agg, lambda lat: min(3.0, lat / 3000)) or rag_types[0],
    }
    for rt in rag_types:
        key = "graph" if rt == "graph_vector" else rt
        updates[f"avg_latency_{key}"] = round(_AVG(agg[rt]["lat"]))
        if agg[rt]["cr"]:
            updates[f"avg_relevance_{key}"] = _R1(_AVG(agg[rt]["cr"]))
    updates["notes"] = " | ".join(
        f"{rt}: CR={_R1(_AVG(agg[rt]['cr']))}, F={_R1(_AVG(agg[rt]['f']))}, "
        f"C={_R1(_AVG(agg[rt]['c']))}, U={_R1(_AVG(agg[rt]['u']))}, lat={round(_AVG(agg[rt]['lat']))}ms"
        for rt in rag_types
    )
    store.update(db.TEST_RUN, test_run["id"], updates)
    return {
        "success": True,
        "crawl_job_id": job_id,
        "test_run_id": test_run["id"],
        "pages_crawled": len(crawled),
        "indexed_chunks": indexed_chunks,
        "winner": updates["winner"],
        "summary": updates["notes"],
    }


def _index_crawled(store: db.Store, docs: list[dict[str, Any]]) -> int:
    """Embed crawled pages into Qdrant. Chunks whose embedding fails are skipped."""
    if not docs:
        return 0
    try:
        qdrant = Qdrant()
        qdrant.ensure_collection()
    except ProviderError as exc:
        log.warning("Skipping Qdrant indexing: %s", exc)
        return 0
    total = 0
    for doc in docs:
        points = []
        chunks = chunk_text(doc.get("content") or "", min_len=80)
        for i, chunk in enumerate(chunks):
            vector = _safe_embed(chunk)
            if not vector:
                continue
            points.append(
                {
                    "id": point_id(doc["id"], i),
                    "vector": vector,
                    "payload": {
                        "doc_id": doc["id"],
                        "url": doc.get("url"),
                        "title": doc.get("title"),
                        "chunk_index": i,
                        "text": chunk,
                    },
                }
            )
            total += 1
        if points:
            try:
                qdrant.upsert(points)
                store.update(db.CRAWLED_DOCUMENT, doc["id"], {"status": "indexed", "vector_indexed": True, "chunk_count": len(chunks)})
            except ProviderError as exc:
                log.warning("Qdrant upsert failed for %s: %s", doc.get("url"), exc)
    return total
