"""Retrieval, generation and TRACe judging for the three RAG architectures.

* vector        - embed the query, search Qdrant, answer from the top chunks
* vectorless    - PageIndex-style: build a heading tree per document, let the LLM
                  pick nodes from the table of contents (keyword fallback)
* graph_vector  - vector search plus FalkorDB graph expansion of related pages
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any, Iterable

from . import clients, config, db
from .clients import Qdrant, ProviderError, complete, embed

log = logging.getLogger("crawlect")

RAG_TYPES = ("vector", "vectorless", "graph_vector")
DEFAULT_MODEL = "meta-llama/llama-3.1-8b-instruct:free"
CHAT_PROMPT_HEAD = "You are a helpful assistant answering questions from the indexed website content."


# ── Chunking and vector IDs ──────────────────────────────────────────────────


def chunk_text(text: str, size: int = 400, overlap: int = 50, min_len: int = 50) -> list[str]:
    words = re.split(r"\s+", text)
    chunks: list[str] = []
    step = size - overlap
    for start in range(0, len(words), step):
        chunk = " ".join(words[start : start + size])
        if len(chunk.strip()) > min_len:
            chunks.append(chunk)
        if start + size >= len(words):
            break
    return chunks


def point_id(doc_id: str, index: int) -> str:
    """Deterministic UUID for a chunk. Same formula as the original indexer, so
    re-indexing overwrites existing Qdrant points instead of duplicating them."""
    hex_digest = hashlib.sha1(f"{doc_id}_{index}".encode("utf-8")).hexdigest()
    return f"{hex_digest[0:8]}-{hex_digest[8:12]}-4{hex_digest[13:16]}-{hex_digest[16:20]}-{hex_digest[20:32]}"


def index_document(doc: dict[str, Any], qdrant: Qdrant, min_len: int = 50) -> int:
    """Embed a document's chunks into Qdrant. Returns the number of chunks indexed."""
    chunks = chunk_text(doc.get("content") or "", min_len=min_len)
    points: list[dict[str, Any]] = []
    for i, chunk in enumerate(chunks):
        points.append(
            {
                "id": point_id(doc["id"], i),
                "vector": embed(chunk),
                "payload": {
                    "doc_id": doc["id"],
                    "url": doc.get("url"),
                    "title": doc.get("title"),
                    "page_type": doc.get("page_type"),
                    "chunk_index": i,
                    "text": chunk,
                },
            }
        )
    qdrant.upsert(points)
    return len(chunks)


# ── PageIndex (vectorless) ───────────────────────────────────────────────────

_HEADING_RE = re.compile(r"<h([1-4])[^>]*>([\s\S]*?)</h\1>", re.IGNORECASE)


def build_pageindex(title: str, html: str) -> list[dict[str, Any]]:
    text = re.sub(r"<script[\s\S]*?</script>", "", html, flags=re.IGNORECASE)
    text = re.sub(r"<style[\s\S]*?</style>", "", text, flags=re.IGNORECASE)

    nodes: list[dict[str, Any]] = []
    for match in _HEADING_RE.finditer(text):
        heading = re.sub(r"<[^>]+>", "", match.group(2)).strip()
        if len(heading) < 3:
            continue
        nodes.append({"level": int(match.group(1)), "title": heading, "pos": match.start()})

    for i, node in enumerate(nodes):
        end = nodes[i + 1]["pos"] if i + 1 < len(nodes) else len(text)
        segment = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text[node["pos"] : end])).strip()
        node["text"] = segment[:1200]
        node["node_id"] = str(i + 1).zfill(4)

    if not nodes:
        plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
        return [{"node_id": "0001", "title": title or "Document", "text": plain[:2000], "nodes": []}]

    roots: list[dict[str, Any]] = []
    stack: list[tuple[int, dict[str, Any]]] = []  # (level, tree node)
    for node in nodes:
        tree_node = {"node_id": node["node_id"], "title": node["title"], "text": node["text"], "nodes": []}
        while stack and stack[-1][0] >= node["level"]:
            stack.pop()
        if not stack:
            roots.append(tree_node)
        else:
            stack[-1][1]["nodes"].append(tree_node)
        stack.append((node["level"], tree_node))

    def clean(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for item in items:
            entry: dict[str, Any] = {"node_id": item["node_id"], "title": item["title"], "text": item["text"]}
            if item["nodes"]:
                entry["nodes"] = clean(item["nodes"])
            out.append(entry)
        return out

    return clean(roots)


def flatten_tree(tree: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []

    def walk(nodes: Iterable[dict[str, Any]]) -> None:
        for node in nodes:
            result.append({"node_id": node["node_id"], "title": node["title"], "text": node.get("text", "")})
            walk(node.get("nodes", []))

    walk(tree)
    return result


def tree_toc(tree: list[dict[str, Any]], indent: int = 0) -> str:
    lines = []
    for node in tree:
        lines.append(f"{'  ' * indent}[{node['node_id']}] {node['title']}")
        if node.get("nodes"):
            lines.append(tree_toc(node["nodes"], indent + 1))
    return "\n".join(lines)


def pageindex_retrieve(query: str, tree: list[dict[str, Any]], model: str | None) -> list[dict[str, Any]]:
    flat = flatten_tree(tree)
    prompt = (
        "You are a precise document retrieval system using the PageIndex method.\n"
        "Given this document tree (Table of Contents) and a user query, identify the 3-5 most relevant node IDs.\n\n"
        f"DOCUMENT TREE:\n{tree_toc(tree)}\n\nQUERY: {query}\n\n"
        'Reply ONLY with a JSON array of node_ids. Example: ["0001","0003","0007"]\nJSON only:'
    )
    selected: list[str] = []
    try:
        answer = complete([{"role": "user", "content": prompt}], max_tokens=200, model=model).text
        match = re.search(r"\[[\s\S]*?\]", answer)
        if match:
            selected = [str(x).zfill(4) for x in json.loads(match.group(0))]
    except (ProviderError, ValueError):
        selected = []

    if not selected:
        selected = keyword_rank_nodes(query, flat, limit=4)
    by_id = {n["node_id"]: n for n in flat}
    return [by_id[i] for i in selected if i in by_id]


def keyword_rank_nodes(query: str, flat: list[dict[str, Any]], limit: int) -> list[str]:
    words = [w for w in query.lower().split() if len(w) > 3]
    scored = []
    for node in flat:
        title = node["title"].lower()
        text = (node.get("text") or "").lower()
        score = sum((2 if w in title else 0) + (1 if w in text else 0) for w in words)
        scored.append((score, node["node_id"]))
    scored.sort(key=lambda s: s[0], reverse=True)
    return [node_id for _, node_id in scored[:limit]]


# ── Keyword retrieval (used by the benchmark runners) ────────────────────────


def keyword_retrieve(query: str, docs: list[dict[str, Any]], limit: int, content_chars: int) -> list[dict[str, Any]]:
    """BM25-style term counting over stored document text."""
    words = [w for w in query.lower().split() if len(w) > 3]
    scored = []
    for doc in docs:
        if not doc.get("content"):
            continue
        text = f"{doc.get('title') or ''} {doc['content']}".lower()
        score = sum(len(re.findall(re.escape(w), text)) for w in words)
        if score > 0:
            scored.append((score, doc))
    scored.sort(key=lambda s: s[0], reverse=True)
    return [{"doc": d, "score": s, "snippet": (d.get("content") or "")[:content_chars]} for s, d in scored[:limit]]


# ── Generation ───────────────────────────────────────────────────────────────


def _answer(prompt: str, model: str | None, max_tokens: int = 512) -> str:
    return complete([{"role": "user", "content": prompt}], max_tokens=max_tokens, model=model).text


def _vector_hits(query: str, limit: int) -> list[dict[str, Any]]:
    return Qdrant().search(embed(query), limit)


def query_rag(
    store: db.Store,
    query: str,
    rag_type: str = "vector",
    model: str | None = None,
    session_id: str | None = None,
    save_benchmark: bool = False,
    test_run_id: str | None = None,
    query_category: str = "general",
) -> dict[str, Any]:
    """Answer one question with the chosen RAG architecture.

    Mirrors the original queryRAG function, including saving benchmark rows and
    the assistant chat message when the matching ids are given.
    """
    if rag_type not in RAG_TYPES:
        raise ValueError("Invalid rag_type")
    started = time.time()

    if rag_type == "vector":
        hits = _vector_hits(query, 6)
        context = "\n\n---\n\n".join(
            f"[Source {i + 1}: {h['payload'].get('title') or h['payload'].get('url')}]\n{h['payload'].get('text', '')}"
            for i, h in enumerate(hits)
        )
        prompt = f"{CHAT_PROMPT_HEAD} Answer based ONLY on the provided context. Be concise and accurate.\n\nContext:\n{context}\n\nQuestion: {query}\n\nAnswer:"
        response = _answer(prompt, model)
        sources = [{"url": h["payload"].get("url"), "title": h["payload"].get("title"), "score": h.get("score"), "text": h["payload"].get("text")} for h in hits]
        result_context = context

    elif rag_type == "vectorless":
        docs = store.list(db.CRAWLED_DOCUMENT, order="-updated_date", limit=100)
        parts: list[str] = []
        sources = []
        for doc in (d for d in docs if d.get("content")):
            tree = build_pageindex(doc.get("title") or "", f"<h2>{doc.get('title') or 'Document'}</h2>\n{doc['content']}")
            for node in pageindex_retrieve(query, tree, model):
                if len((node.get("text") or "").strip()) > 50:
                    parts.append(f"[{doc.get('title') or doc.get('url')} › {node['title']}]\n{node['text'][:700]}")
                    sources.append({"url": doc.get("url"), "title": doc.get("title"), "score": 1, "text": node["text"][:300]})
            if len(parts) >= 6:
                break
        context = "\n\n---\n\n".join(parts[:6])
        prompt = (
            f"{CHAT_PROMPT_HEAD} Using the PageIndex retrieval below (structured document sections), "
            "answer accurately and cite the source sections.\n\n"
            f"Context (PageIndex retrieved sections):\n{context or 'No relevant sections found.'}\n\nQuestion: {query}\n\nAnswer:"
        )
        response = _answer(prompt, model)
        result_context = context

    else:  # graph_vector
        hits = _vector_hits(query, 3)
        urls = ", ".join(f"'{h['payload'].get('url')}'" for h in hits)
        graph_rows = []
        if urls and config.falkordb_url():
            graph_rows = clients.graph_query(
                "MATCH (d:Document)-[:RELATED_TO*1..2]->(related:Document) "
                f"WHERE d.url IN [{urls}] RETURN related.title, related.content, related.url LIMIT 10"
            )
        graph_context = "\n\n".join(
            f"[Related: {r.get('related.title')}]\n{(r.get('related.content') or '')[:400]}" for r in graph_rows
        )
        vector_context = "\n\n---\n\n".join(
            f"[Vector Source {i + 1}: {h['payload'].get('title') or h['payload'].get('url')}]\n{h['payload'].get('text', '')}"
            for i, h in enumerate(hits)
        )
        result_context = "\n\n=== Graph Related ===\n\n".join(p for p in (vector_context, graph_context) if p)
        prompt = (
            f"{CHAT_PROMPT_HEAD} You have directly relevant content AND graph-connected related information. "
            f"Synthesize both into the most complete and accurate answer.\n\nContext:\n{result_context}\n\nQuestion: {query}\n\nAnswer:"
        )
        response = _answer(prompt, model)
        sources = [{"url": h["payload"].get("url"), "title": h["payload"].get("title"), "score": h.get("score")} for h in hits]

    latency_ms = int((time.time() - started) * 1000)
    tokens_used = _estimate_tokens(query, result_context, response)
    result: dict[str, Any] = {
        "response": response,
        "sources": sources,
        "context_text": result_context,
        "latency_ms": latency_ms,
        "tokens_used": tokens_used,
        "rag_type": rag_type,
        "model": model or DEFAULT_MODEL,
    }
    if rag_type == "vectorless":
        result["retrieval_method"] = "pageindex"

    if save_benchmark:
        store.create(
            db.QUERY_BENCHMARK,
            {
                "query_text": query,
                "query_category": query_category,
                "rag_type": rag_type,
                "response_text": response,
                "sources_cited": [s.get("url") for s in sources if s.get("url")],
                "latency_ms": latency_ms,
                "tokens_used": tokens_used,
                "model_used": model or DEFAULT_MODEL,
                "session_id": session_id,
                "test_run_id": test_run_id,
            },
        )

    if session_id:
        store.create(
            db.CHAT_MESSAGE,
            {
                "session_id": session_id,
                "role": "assistant",
                "content": response,
                "rag_type_used": rag_type,
                "sources": sources,
                "latency_ms": latency_ms,
                "tokens_used": tokens_used,
                "model": model or DEFAULT_MODEL,
            },
        )
        session = store.get(db.CHAT_SESSION, session_id)
        if session:
            store.update(
                db.CHAT_SESSION,
                session_id,
                {
                    "message_count": (session.get("message_count") or 0) + 2,
                    "last_message_at": db.now_iso(),
                    "total_tokens": (session.get("total_tokens") or 0) + tokens_used,
                },
            )
    return result


def _estimate_tokens(*parts: str) -> int:
    return -(-sum(len(p or "") for p in parts) // 4)


# ── TRACe LLM judge ──────────────────────────────────────────────────────────

TRACE_KEYS = ("context_relevance", "utilization", "faithfulness", "completeness")


def judge(query: str, context: str, response: str, reference: str | None = None) -> dict[str, float] | None:
    """Score a response 0-10 on the four TRACe dimensions. Returns None if the judge fails."""
    if reference:
        prompt = (
            "You are an expert RAG system evaluator. Score the following RAG response on 4 metrics (0-10 scale each).\n\n"
            f"QUERY: {query}\nRETRIEVED CONTEXT: {(context or 'No context provided')[:1500]}\n"
            f"GENERATED RESPONSE: {(response or 'No response')[:800]}\nREFERENCE ANSWER: {reference}\n\n"
            "Return ONLY a JSON object with these exact keys:\n"
            '{"context_relevance": <0-10>, "utilization": <0-10>, "faithfulness": <0-10>, "completeness": <0-10>}\n'
            "Return ONLY valid JSON, no explanation."
        )
    else:
        prompt = (
            "You are an expert RAG evaluator. Score this RAG response. Return ONLY JSON with these keys (0-10 each):\n"
            '{"context_relevance": N, "faithfulness": N, "completeness": N, "utilization": N}\n\n'
            f"QUERY: {query}\nCONTEXT: {(context or '')[:800]}\nRESPONSE: {(response or '')[:600]}\n\nJSON only:"
        )
    try:
        text = complete([{"role": "user", "content": prompt}], max_tokens=200).text
    except ProviderError:
        return None
    match = re.search(r"\{[\s\S]*?\}", text)
    if not match:
        return None
    try:
        scores = json.loads(match.group(0))
    except ValueError:
        return None
    out: dict[str, float] = {}
    for key in TRACE_KEYS:
        if key not in scores:
            return None
        try:
            out[key] = max(0.0, min(10.0, float(scores[key])))
        except (TypeError, ValueError):
            return None
    return out


def trace_fields(scores: dict[str, float] | None) -> dict[str, Any]:
    """Map judge scores onto the QueryBenchmark fields the dashboards read."""
    if not scores:
        return {"relevance_score": None, "faithfulness_score": None, "completeness_score": None, "human_notes": None}
    util = scores.get("utilization")
    return {
        "relevance_score": scores.get("context_relevance"),
        "faithfulness_score": scores.get("faithfulness"),
        "completeness_score": scores.get("completeness"),
        "human_notes": f"utilization:{util:.1f}" if util is not None else None,
    }
