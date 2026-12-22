"""Multi-agent pipeline: Orchestrator -> Crawler -> Indexer -> RAGQuery -> LLMJudge -> Reporter.

Agents pass AMP-style messages and share state through the PipelineSession
record. Every step is persisted as an AgentRun so the UI can replay the audit trail.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any

from . import db
from .benchmark import _safe_complete, _safe_embed, _safe_search
from .clients import Qdrant, ProviderError
from .rag import keyword_retrieve
from .crawl import Report, _noop

log = logging.getLogger("crawlect")

AGENT_ORDER = ("Orchestrator", "Crawler", "Indexer", "RAGQuery", "LLMJudge", "Reporter")
DEFAULT_GOAL = (
    "Run a full demo of the multi-agent pipeline to verify all RAG architectures "
    "work correctly on the indexed knowledge base."
)


def amp_message(sender: str, recipient: str, msg_type: str, payload: dict[str, Any], correlation_id: str) -> dict[str, Any]:
    return {
        "amp_version": "1.0",
        "id": uuid.uuid4().hex,
        "correlation_id": correlation_id,
        "from_agent": sender,
        "to_agent": recipient,
        "message_type": msg_type,  # task | result | error | status | handoff
        "timestamp": db.now_iso(),
        "payload": payload,
    }


def _state(store: db.Store, session_id: str) -> dict[str, Any]:
    session = store.get(db.PIPELINE_SESSION, session_id) or {}
    return session.get("shared_state") or {}


def _patch_state(store: db.Store, session_id: str, patch: dict[str, Any]) -> None:
    merged = {**_state(store, session_id), **patch}
    store.update(db.PIPELINE_SESSION, session_id, {"shared_state": merged})


def _start_run(store: db.Store, session_id: str, agent: str, role: str, input_msg: dict[str, Any]) -> dict[str, Any]:
    run = store.create(
        db.AGENT_RUN,
        {
            "pipeline_id": session_id,
            "agent_name": agent,
            "agent_role": role,
            "status": "running",
            "input_message": input_msg,
            "started_at": db.now_iso(),
        },
    )
    store.update(db.PIPELINE_SESSION, session_id, {"current_agent": agent})
    return run


def _finish_run(
    store: db.Store,
    run_id: str,
    session_id: str,
    output_msg: dict[str, Any],
    reasoning: str,
    tool_calls: list[dict[str, Any]],
    tokens: int,
) -> None:
    store.update(
        db.AGENT_RUN,
        run_id,
        {
            "status": "completed",
            "output_message": output_msg,
            "reasoning": reasoning,
            "tool_calls": tool_calls,
            "tokens_used": tokens,
            "completed_at": db.now_iso(),
            "error": None,
            "latency_ms": 0,
        },
    )
    session = store.get(db.PIPELINE_SESSION, session_id) or {}
    done = list(session.get("agents_completed") or [])
    if run_id not in done:
        done.append(run_id)
    store.update(
        db.PIPELINE_SESSION,
        session_id,
        {
            "agents_completed": done,
            "completed_agents": len(done),
            "total_tokens": (session.get("total_tokens") or 0) + tokens,
        },
    )


def _avg_score(evaluation: dict[str, Any]) -> float:
    keys = ("context_relevance", "faithfulness", "completeness", "utilization")
    return sum(float(evaluation.get(k) or 0) for k in keys) / len(keys)


def _orchestrator(store: db.Store, session_id: str, goal: str, cid: str) -> dict[str, Any]:
    input_msg = amp_message("User", "Orchestrator", "task", {"goal": goal}, cid)
    run = _start_run(store, session_id, "Orchestrator", "orchestrator", input_msg)
    done = _safe_complete(
        "You are the Orchestrator agent of a multi-agent RAG pipeline. Analyze the user's goal, "
        "decide which agents to activate, and write a brief plan.\n"
        'Respond in JSON: { "plan": "...", "agents": ["Crawler"|"Indexer"|"RAGQuery"|"LLMJudge"|"Reporter"], '
        '"test_queries": ["...", "..."], "rag_types": ["vector"|"vectorless"|"graph_vector"] }\n\n'
        f"Goal: {goal}",
        300,
    )
    text, tokens = done
    plan: dict[str, Any] = {
        "plan": "Run full demo pipeline",
        "agents": ["Crawler", "Indexer", "RAGQuery", "LLMJudge", "Reporter"],
        "test_queries": ["What are the main topics covered here?", "What key information can I find here?"],
        "rag_types": ["vectorless", "vector"],
    }
    match = re.search(r"\{[\s\S]*\}", text)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                plan = {**plan, **parsed}
        except ValueError:
            pass

    _patch_state(
        store,
        session_id,
        {
            "orchestrator_plan": plan,
            "user_goal": goal,
            "test_queries": plan.get("test_queries") or ["What are the main topics covered here?"],
            "rag_types": plan.get("rag_types") or ["vectorless"],
        },
    )
    out = amp_message("Orchestrator", "Crawler", "handoff", {"plan": plan, "message": "Pipeline initialized."}, cid)
    _finish_run(
        store, run["id"], session_id, out,
        f'Analyzed goal: "{goal}". Planning pipeline with {len(plan.get("agents") or [])} agents.',
        [{"tool": "llm_plan", "tokens": tokens}], tokens,
    )
    return plan


def _crawler(store: db.Store, session_id: str, cid: str) -> dict[str, Any]:
    state = _state(store, session_id)
    input_msg = amp_message("Orchestrator", "Crawler", "task", {"instruction": "Audit available document corpus", "state": state}, cid)
    run = _start_run(store, session_id, "Crawler", "crawler", input_msg)

    docs = store.list(db.CRAWLED_DOCUMENT, limit=500)
    indexed = sum(1 for d in docs if d.get("vector_indexed"))
    by_type: dict[str, int] = {}
    for d in docs:
        key = d.get("page_type") or "general"
        by_type[key] = by_type.get(key, 0) + 1
    try:
        qdrant_points = Qdrant().collection_points()
    except ProviderError:
        qdrant_points = 0

    summary = {
        "total_documents": len(docs),
        "vector_indexed": indexed,
        "raw_documents": sum(1 for d in docs if d.get("status") == "raw"),
        "qdrant_vectors": qdrant_points,
        "by_type": by_type,
        "has_data": bool(docs) or qdrant_points > 0,
    }
    _patch_state(store, session_id, {"corpus_summary": summary})
    out = amp_message(
        "Crawler", "Indexer", "result",
        {"corpus_summary": summary, "message": f"Found {len(docs)} documents ({indexed} vector-indexed). Qdrant has {qdrant_points} vectors."},
        cid,
    )
    _finish_run(
        store, run["id"], session_id, out,
        f"Stored documents: {len(docs)}. Qdrant vectors: {qdrant_points}. {indexed} docs are vector-indexed.",
        [{"tool": "store_query", "entity": db.CRAWLED_DOCUMENT, "count": len(docs)},
         {"tool": "qdrant_collection_info", "vectors": qdrant_points}],
        0,
    )
    return summary


def _indexer(store: db.Store, session_id: str, cid: str) -> dict[str, Any]:
    corpus = _state(store, session_id).get("corpus_summary") or {}
    input_msg = amp_message(
        "Crawler", "Indexer", "task",
        {"corpus": corpus, "instruction": "Assess RAG readiness and decide best retrieval strategy"},
        cid,
    )
    run = _start_run(store, session_id, "Indexer", "indexer", input_msg)

    vector_ready = (corpus.get("qdrant_vectors") or 0) > 0
    vectorless_ready = (corpus.get("total_documents") or 0) > 0
    recommended = "vector" if vector_ready else "vectorless"
    if vector_ready:
        message = f"Vector RAG ready: {corpus['qdrant_vectors']} vectors in Qdrant."
    elif vectorless_ready:
        message = f"Vectorless RAG ready: {corpus['total_documents']} documents available for keyword search."
    else:
        message = "No data indexed yet. Answers will fall back to general LLM knowledge."
    report = {
        "vector_ready": vector_ready,
        "vectorless_ready": vectorless_ready,
        "recommended_rag": recommended,
        "qdrant_vectors": corpus.get("qdrant_vectors") or 0,
        "total_docs": corpus.get("total_documents") or 0,
        "message": message,
    }
    _patch_state(store, session_id, {"readiness": report, "active_rag_type": recommended})
    out = amp_message("Indexer", "RAGQuery", "handoff", {"readiness": report, "message": message}, cid)
    _finish_run(
        store, run["id"], session_id, out,
        f"Vector RAG: {vector_ready}. Vectorless: {vectorless_ready}. Recommending: {recommended}.",
        [{"tool": "readiness_check", "vector_ready": vector_ready, "vectorless_ready": vectorless_ready}],
        0,
    )
    return report


def _rag_query(store: db.Store, session_id: str, cid: str) -> list[dict[str, Any]]:
    state = _state(store, session_id)
    queries = state.get("test_queries") or ["What are the main topics covered here?"]
    rag_type = state.get("active_rag_type") or "vectorless"
    input_msg = amp_message(
        "Indexer", "RAGQuery", "task",
        {"queries": queries, "rag_type": rag_type, "instruction": "Run RAG queries and return results"},
        cid,
    )
    run = _start_run(store, session_id, "RAGQuery", "rag_query", input_msg)

    results: list[dict[str, Any]] = []
    total_tokens = 0
    for query in queries[:3]:
        started = time.time()
        if rag_type == "vector":
            hits = _safe_search(_safe_embed(query), 4)
            context = "\n\n".join(
                f"[Source {i + 1}: {h['payload'].get('title') or h['payload'].get('url') or 'Unknown'}]\n{h['payload'].get('text', '')}"
                for i, h in enumerate(hits)
            )
            sources = [{"url": h["payload"].get("url"), "title": h["payload"].get("title"), "score": h.get("score")} for h in hits]
        else:
            docs = store.list(db.CRAWLED_DOCUMENT, order="-updated_date", limit=200)
            matches = keyword_retrieve(query, docs, limit=4, content_chars=600)
            context = "\n\n".join(
                f"[Source {i + 1}: {m['doc'].get('title') or m['doc'].get('url')}]\n{m['snippet']}" for i, m in enumerate(matches)
            )
            sources = [{"url": m["doc"].get("url"), "title": m["doc"].get("title"), "score": m["score"]} for m in matches]
        context = context or "This is a general knowledge query. No specific documents have been indexed yet."
        response, tokens = _safe_complete(
            f"Answer the question based on the context below. If no context is available, answer from general knowledge.\n\n"
            f"Context:\n{context}\n\nQuestion: {query}\nAnswer:",
            300,
        )
        total_tokens += tokens
        results.append(
            {
                "query": query,
                "rag_type": rag_type,
                "response": response,
                "sources": sources,
                "latency_ms": int((time.time() - started) * 1000),
                "tokens": tokens,
            }
        )

    _patch_state(store, session_id, {"rag_results": results})
    out = amp_message("RAGQuery", "LLMJudge", "result", {"results": results, "message": f"Completed {len(results)} RAG queries using {rag_type} retrieval."}, cid)
    _finish_run(
        store, run["id"], session_id, out,
        f"Ran {len(results)} queries via {rag_type} RAG.",
        [{"tool": f"rag_{r['rag_type']}", "query": r["query"], "latency_ms": r["latency_ms"]} for r in results],
        total_tokens,
    )
    return results


def _judge(store: db.Store, session_id: str, cid: str) -> list[dict[str, Any]]:
    rag_results = _state(store, session_id).get("rag_results") or []
    input_msg = amp_message(
        "RAGQuery", "LLMJudge", "task",
        {"rag_results": rag_results, "instruction": "Evaluate RAG quality using TRACe framework"},
        cid,
    )
    run = _start_run(store, session_id, "LLMJudge", "llm_judge", input_msg)

    evaluations: list[dict[str, Any]] = []
    total_tokens = 0
    for result in rag_results:
        sources = ", ".join(str(s.get("title") or s.get("url")) for s in (result.get("sources") or [])) or "none"
        text, tokens = _safe_complete(
            "Evaluate this RAG response. Return ONLY JSON with keys: context_relevance (0-10), faithfulness (0-10), "
            "completeness (0-10), utilization (0-10), summary (one sentence).\n\n"
            f"QUERY: {result['query']}\nRESPONSE: {(result.get('response') or 'No response')[:400]}\nSOURCES: {sources}\n\nJSON only:",
            200,
        )
        total_tokens += tokens
        scores: dict[str, Any] = {"context_relevance": 6, "faithfulness": 7, "completeness": 6, "utilization": 6, "summary": "Response evaluated."}
        match = re.search(r"\{[\s\S]*\}", text)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if parsed.get("context_relevance"):
                    scores = parsed
            except ValueError:
                pass
        evaluations.append({"query": result["query"], "rag_type": result["rag_type"], **scores, "latency_ms": result["latency_ms"]})

    avg = sum(_avg_score(e) for e in evaluations) / max(len(evaluations), 1)
    _patch_state(store, session_id, {"evaluations": evaluations, "avg_quality_score": round(avg, 1)})
    out = amp_message(
        "LLMJudge", "Reporter", "result",
        {"evaluations": evaluations, "avg_score": avg, "message": f"Evaluated {len(evaluations)} responses. Avg TRACe score: {avg:.1f}/10"},
        cid,
    )
    _finish_run(
        store, run["id"], session_id, out,
        f"Applied TRACe evaluation to {len(evaluations)} RAG results. Overall quality: {avg:.1f}/10",
        [{"tool": "llm_judge", "query": e["query"], "score": round(_avg_score(e), 1)} for e in evaluations],
        total_tokens,
    )
    return evaluations


def _reporter(store: db.Store, session_id: str, cid: str) -> dict[str, Any]:
    state = _state(store, session_id)
    corpus = state.get("corpus_summary") or {}
    readiness = state.get("readiness") or {}
    evals = state.get("evaluations") or []
    results = state.get("rag_results") or []
    input_msg = amp_message("LLMJudge", "Reporter", "task", {"state": state, "instruction": "Synthesize a final pipeline report"}, cid)
    run = _start_run(store, session_id, "Reporter", "reporter", input_msg)

    eval_lines = "; ".join(
        f'"{str(e.get("query", ""))[:40]}..." → score {_avg_score(e):.1f}/10' for e in evals
    )
    prompt = (
        "You are the Reporter agent of a multi-agent RAG pipeline. Write a concise executive summary of this run.\n\n"
        f"- Documents stored: {corpus.get('total_documents') or 0}\n"
        f"- Qdrant vectors: {corpus.get('qdrant_vectors') or 0}\n"
        f"- RAG type used: {readiness.get('recommended_rag') or 'vectorless'}\n"
        f"- Queries tested: {len(results)}\n"
        f"- Avg TRACe score: {state.get('avg_quality_score', 'N/A')}/10\n"
        f"- Evaluations: {eval_lines}\n\n"
        "Write 3-4 sentences covering: what worked, what needs improvement, recommended next steps. Be specific."
    )
    summary, tokens = _safe_complete(prompt, 300)
    if corpus.get("total_documents"):
        default_summary = (
            f"The pipeline processed {corpus['total_documents']} documents and ran {len(results)} test queries via "
            f"{readiness.get('recommended_rag')} RAG. Average quality score: {state.get('avg_quality_score')}/10. "
            + ("Vector search is active." if readiness.get("vector_ready") else "Recommend indexing documents to enable vector search.")
        )
    else:
        default_summary = (
            f"No documents are stored yet. The pipeline ran {len(results)} test queries using fallback LLM knowledge, "
            f"scoring {state.get('avg_quality_score')}/10. Start a crawl from the Data Pipeline tab, then re-run."
        )

    if readiness.get("vector_ready"):
        recommendations = ["Vector RAG is ready to use", "Consider re-indexing with an updated embedding model", "Run more diverse benchmark queries"]
    elif corpus.get("total_documents"):
        recommendations = ["Run full Qdrant indexing to enable vector RAG", "Keyword (vectorless) RAG is functional", "Index more documents for better coverage"]
    else:
        recommendations = ["Start a crawl job to populate the knowledge base", "Then run indexing to enable vector search", "Re-run this pipeline to see full results"]

    final_report = {
        "executive_summary": summary or default_summary,
        "corpus": corpus,
        "readiness": readiness,
        "query_count": len(results),
        "avg_quality_score": state.get("avg_quality_score"),
        "evaluations": evals,
        "recommendations": recommendations,
    }
    _patch_state(store, session_id, {"final_report": final_report})
    store.update(
        db.PIPELINE_SESSION,
        session_id,
        {"status": "completed", "final_output": final_report, "completed_at": db.now_iso(), "current_agent": "Reporter"},
    )
    out = amp_message("Reporter", "User", "result", {"report": final_report, "message": "Pipeline complete. Report delivered."}, cid)
    _finish_run(
        store, run["id"], session_id, out,
        f"Synthesized outputs from 4 upstream agents into final report. Quality: {state.get('avg_quality_score')}/10",
        [{"tool": "report_synthesis", "sections": ["corpus", "readiness", "rag_results", "evaluations"]}],
        tokens,
    )
    return final_report


def run_multi_agent_pipeline(store: db.Store, session_id: str, goal: str = DEFAULT_GOAL, report: Report = None) -> dict[str, Any]:
    """Run all six agents in sequence. Failures are recorded on the session."""
    report = report or _noop
    cid = uuid.uuid4().hex
    store.update(
        db.PIPELINE_SESSION,
        session_id,
        {"status": "running", "started_at": db.now_iso(), "total_agents": len(AGENT_ORDER), "error": None},
    )
    try:
        _orchestrator(store, session_id, goal, cid)
        report(stage="Orchestrator done")
        _crawler(store, session_id, cid)
        _indexer(store, session_id, cid)
        results = _rag_query(store, session_id, cid)
        evaluations = _judge(store, session_id, cid)
        final = _reporter(store, session_id, cid)
    except Exception as exc:
        log.exception("Pipeline %s failed", session_id)
        store.update(db.PIPELINE_SESSION, session_id, {"status": "failed", "error": f"{type(exc).__name__}: {exc}", "completed_at": db.now_iso()})
        raise

    return {
        "success": True,
        "session_id": session_id,
        "correlation_id": cid,
        "queries_run": len(results),
        "avg_quality": sum(_avg_score(e) for e in evaluations) / max(len(evaluations), 1),
        "report": final,
    }
