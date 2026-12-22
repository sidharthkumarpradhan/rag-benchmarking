"""Core tests: storage, chunking, PageIndex trees, judging, and the pipelines with providers faked out."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from crawlect import benchmark, db, pipeline, rag  # noqa: E402
from crawlect.clients import Completion, ProviderError  # noqa: E402


@pytest.fixture
def store(tmp_path):
    s = db.Store(tmp_path / "test.db")
    yield s
    s.close()


# ── Store ────────────────────────────────────────────────────────────────────


def test_store_create_get_update_delete(store):
    rec = store.create(db.CRAWLED_DOCUMENT, {"url": "https://a.test", "status": "raw"})
    assert rec["id"] and rec["created_date"] and rec["url"] == "https://a.test"

    updated = store.update(db.CRAWLED_DOCUMENT, rec["id"], {"status": "indexed", "chunk_count": 3})
    assert updated["status"] == "indexed" and updated["chunk_count"] == 3 and updated["url"] == "https://a.test"

    assert store.update(db.CRAWLED_DOCUMENT, "missing", {"x": 1}) is None
    store.delete(db.CRAWLED_DOCUMENT, rec["id"])
    assert store.get(db.CRAWLED_DOCUMENT, rec["id"]) is None


def test_store_list_filters_and_orders(store):
    first = store.create(db.QUERY_BENCHMARK, {"test_run_id": "a", "rag_type": "vector"})
    store.create(db.QUERY_BENCHMARK, {"test_run_id": "b", "rag_type": "vector"})
    third = store.create(db.QUERY_BENCHMARK, {"test_run_id": "a", "rag_type": "vectorless"})

    newest_first = store.list(db.QUERY_BENCHMARK)
    assert [r["id"] for r in newest_first][0] == third["id"]

    oldest_first = store.list(db.QUERY_BENCHMARK, order="created_date")
    assert oldest_first[0]["id"] == first["id"]

    only_a = store.list(db.QUERY_BENCHMARK, where={"test_run_id": "a"})
    assert {r["id"] for r in only_a} == {first["id"], third["id"]}
    assert store.count(db.QUERY_BENCHMARK) == 3


def test_store_rejects_unsafe_field_names(store):
    with pytest.raises(ValueError):
        store.list(db.TEST_RUN, where={"status; DROP TABLE records": "x"})


# ── Chunking and IDs ─────────────────────────────────────────────────────────


def test_chunk_text_windows_and_min_length():
    words = " ".join(f"w{i}" for i in range(1000))
    chunks = rag.chunk_text(words, size=400, overlap=50)
    assert len(chunks) == 3
    assert chunks[0].split()[0] == "w0" and chunks[0].split()[-1] == "w399"
    assert chunks[1].split()[0] == "w350"  # 50-word overlap


def test_chunk_text_drops_tiny_fragments():
    assert rag.chunk_text("short text") == []


def test_point_id_is_stable_uuid_shape():
    pid = rag.point_id("doc123", 7)
    assert pid == "b04a3488-3164-4d4b-087a-2122d6f2d1b4"  # matches the original JS indexer
    assert pid.count("-") == 4 and pid[14] == "4"


# ── PageIndex ────────────────────────────────────────────────────────────────

HTML = """
<h2>Admissions</h2><p>Apply online with transcripts and an essay by the deadline.</p>
<h3>Deadlines</h3><p>Early decision closes November 1 for all undergraduate applicants.</p>
<h2>Financial aid</h2><p>Submit the FAFSA every year to be considered for grants and loans.</p>
"""


def test_pageindex_builds_nested_tree():
    tree = rag.build_pageindex("Site", HTML)
    assert [n["title"] for n in tree] == ["Admissions", "Financial aid"]
    assert tree[0]["nodes"][0]["title"] == "Deadlines"
    flat = rag.flatten_tree(tree)
    assert [n["node_id"] for n in flat] == ["0001", "0002", "0003"]


def test_pageindex_falls_back_to_plain_text_without_headings():
    tree = rag.build_pageindex("Plain", "<p>Just some text with no headings at all.</p>")
    assert len(tree) == 1 and tree[0]["node_id"] == "0001"
    assert "Just some text" in tree[0]["text"]


def test_keyword_rank_prefers_title_hits():
    flat = rag.flatten_tree(rag.build_pageindex("Site", HTML))
    ranked = rag.keyword_rank_nodes("financial aid grants", flat, limit=1)
    assert ranked == ["0003"]


# ── Judge ────────────────────────────────────────────────────────────────────


def test_judge_parses_scores_and_clamps(monkeypatch):
    monkeypatch.setattr(rag, "complete", lambda *a, **k: Completion('{"context_relevance": 12, "utilization": 5, "faithfulness": 7, "completeness": -2}', 10, "x"))
    scores = rag.judge("q", "ctx", "resp", reference="ref")
    assert scores == {"context_relevance": 10.0, "utilization": 5.0, "faithfulness": 7.0, "completeness": 0.0}


def test_judge_returns_none_on_bad_output(monkeypatch):
    monkeypatch.setattr(rag, "complete", lambda *a, **k: Completion("no json here", 1, "x"))
    assert rag.judge("q", "ctx", "resp") is None


def test_trace_fields_maps_to_benchmark_schema():
    fields = rag.trace_fields({"context_relevance": 8, "faithfulness": 6, "completeness": 7, "utilization": 4.5})
    assert fields == {"relevance_score": 8, "faithfulness_score": 6, "completeness_score": 7, "human_notes": "utilization:4.5"}


# ── Fakes for providers ──────────────────────────────────────────────────────


class FakeQdrant:
    def __init__(self, *a, **k):
        pass

    def search(self, vector, limit=5):
        return [{"score": 0.9, "payload": {"url": "https://site.test/a", "title": "A", "text": "The library opens at 8am."}}][:limit]

    def ensure_collection(self):
        return None

    def upsert(self, points):
        return None

    def collection_points(self):
        return 1


@pytest.fixture
def fake_providers(monkeypatch):
    def fake_complete(messages, max_tokens=400, model=None):
        prompt = messages[0]["content"]
        if "JSON" in prompt and "context_relevance" in prompt:
            text = '{"context_relevance": 7, "faithfulness": 8, "completeness": 6, "utilization": 5}'
        elif "Orchestrator" in prompt:
            text = '{"plan": "p", "agents": ["Crawler"], "test_queries": ["What is the library?"], "rag_types": ["vector"]}'
        elif "executive summary" in prompt:
            text = "Summary of the run."
        else:
            text = "The library opens at 8am."
        return Completion(text, 12, "fake")

    for mod in (rag, benchmark):
        monkeypatch.setattr(mod, "complete", fake_complete)
        monkeypatch.setattr(mod, "embed", lambda text: [0.1] * 384)
        monkeypatch.setattr(mod, "Qdrant", FakeQdrant)
    monkeypatch.setattr(pipeline, "Qdrant", FakeQdrant)
    monkeypatch.setattr(pipeline, "_safe_complete", lambda prompt, max_tokens: (fake_complete([{"role": "user", "content": prompt}]).text, 12))
    monkeypatch.setattr(benchmark, "_safe_complete", lambda prompt, max_tokens: (fake_complete([{"role": "user", "content": prompt}]).text, 12))
    return fake_complete


# ── Benchmarks and pipeline ──────────────────────────────────────────────────


def test_query_rag_vector_saves_chat_message_and_benchmark(store, fake_providers):
    session = store.create(db.CHAT_SESSION, {"session_name": "s", "message_count": 0, "total_tokens": 0})
    result = rag.query_rag(store, "When does the library open?", "vector", session_id=session["id"], save_benchmark=True, test_run_id=None)
    assert result["response"] == "The library opens at 8am."
    assert result["sources"][0]["url"] == "https://site.test/a"
    assert store.count(db.CHAT_MESSAGE) == 1
    assert store.count(db.QUERY_BENCHMARK) == 1
    assert store.get(db.CHAT_SESSION, session["id"])["message_count"] == 2


def test_run_benchmark_scores_each_rag_type(store, fake_providers):
    run = store.create(db.TEST_RUN, {"name": "t", "status": "pending"})
    queries = [{"text": "When does the library open?", "category": "campus_life", "reference": "8am"}]
    out = benchmark.run_benchmark(store, run["id"], queries=queries, rag_types=["vector", "vectorless"], model="m")
    assert out["winner"] in {"vector", "vectorless"}
    rows = store.list(db.QUERY_BENCHMARK, where={"test_run_id": run["id"]})
    assert len(rows) == 2
    assert all(r["relevance_score"] == 7 and r["human_notes"] == "utilization:5.0" for r in rows)
    final = store.get(db.TEST_RUN, run["id"])
    assert final["status"] == "completed" and final["avg_relevance_vector"] == 7


def test_multi_agent_pipeline_runs_all_agents(store, fake_providers):
    session = store.create(db.PIPELINE_SESSION, {"name": "p", "status": "pending", "agents_completed": [], "completed_agents": 0, "total_tokens": 0, "total_agents": 6})
    result = pipeline.run_multi_agent_pipeline(store, session["id"], goal="check")
    assert result["success"]
    final = store.get(db.PIPELINE_SESSION, session["id"])
    assert final["status"] == "completed"
    assert final["completed_agents"] == 6
    runs = store.list(db.AGENT_RUN, order="created_date", where={"pipeline_id": session["id"]})
    assert [r["agent_name"] for r in runs] == list(pipeline.AGENT_ORDER)
    assert all(r["status"] == "completed" for r in runs)
    assert final["final_output"]["executive_summary"]


def test_multi_agent_pipeline_marks_failure(store, monkeypatch, fake_providers):
    def boom(*a, **k):
        raise ProviderError("qdrant down")

    monkeypatch.setattr(pipeline, "_crawler", boom)
    session = store.create(db.PIPELINE_SESSION, {"name": "p", "status": "pending", "agents_completed": [], "completed_agents": 0, "total_tokens": 0})
    with pytest.raises(ProviderError):
        pipeline.run_multi_agent_pipeline(store, session["id"])
    final = store.get(db.PIPELINE_SESSION, session["id"])
    assert final["status"] == "failed" and "qdrant down" in final["error"]


def test_job_registry_reports_result_and_errors():
    import time

    from crawlect.jobs import JobRegistry

    jobs = JobRegistry()

    def ok(x, report=None):
        report(progress=x)
        return x * 2

    def bad(report=None):
        raise RuntimeError("nope")

    ok_id = jobs.submit("ok", ok, 21)
    bad_id = jobs.submit("bad", bad)
    for _ in range(100):
        if jobs.get(ok_id)["status"] != "running" and jobs.get(bad_id)["status"] != "running":
            break
        time.sleep(0.02)
    assert jobs.get(ok_id)["result"] == 42 and jobs.get(ok_id)["meta"]["progress"] == 21
    assert jobs.get(bad_id)["status"] == "failed" and "nope" in jobs.get(bad_id)["error"]
