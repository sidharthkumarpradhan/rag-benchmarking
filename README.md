# Crawlect AI: Multi-RAG Benchmarking & Management

Crawlect AI crawls websites, indexes them, and compares three retrieval architectures side by side, scoring every answer with the TRACe LLM-as-judge framework:

- **Vector RAG**: semantic search over Qdrant with HuggingFace or Fireworks embeddings.
- **PageIndex RAG (vectorless)**: a heading tree per page; the LLM picks the relevant sections. No embeddings.
- **Graph+Vector RAG**: vector search anchors the context, then FalkorDB adds pages linked to those anchors.

The app is a single Python [Streamlit](https://streamlit.io) application.

## Pages

| Page | What it does |
| --- | --- |
| **Chat** | Ask questions answered by the selected RAG architecture, with sources. |
| **Benchmark** | Create TRACe test runs, run them in the background, compare architectures (radar and latency charts, per-category scores, per-query results). |
| **Data pipeline** | End-to-end crawl → index → benchmark; multi-agent orchestration (Orchestrator → Crawler → Indexer → RAGQuery → LLMJudge → Reporter) with a full audit trail; Firecrawl crawl jobs and Qdrant indexing. |
| **Documents** | Search and inspect crawled pages and their index status. |
| **GitHub tracker** | Repository stats and issues; create and close issues with a token. |
| **Settings** | Shows which services are configured. Secrets are never displayed. |

## Project layout

```
app.py                  Streamlit entry point and navigation
views/                  One file per page
crawlect/
  config.py             Settings from environment variables or Streamlit secrets
  db.py                 SQLite record store (replaces the hosted entity API)
  clients.py            HuggingFace, OpenRouter, Fireworks, Qdrant, FalkorDB, Firecrawl, GitHub
  rag.py                Chunking, PageIndex trees, query_rag, TRACe judge
  benchmark.py          Benchmark runners and the end-to-end pipeline
  crawl.py              Firecrawl jobs, built-in BFS crawler, indexing
  pipeline.py           Multi-agent pipeline
  jobs.py               Background job runner for long tasks
  ui.py                 Shared Streamlit helpers and charts
tests/                  Unit tests and page smoke tests
```

## Run locally

Requires Python 3.10+.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .streamlit\secrets.toml.example .streamlit\secrets.toml   # then fill in your keys
streamlit run app.py
```

Open http://localhost:8501.

## Configuration

Set values as environment variables or in `.streamlit/secrets.toml` (see `.streamlit/secrets.toml.example`).

| Variable | Required | Purpose |
| --- | --- | --- |
| `QDRANT_URL` | For vector RAG and indexing | Qdrant cluster URL |
| `QDRANT_API_KEY` | For vector RAG and indexing | Qdrant API key |
| `QDRANT_COLLECTION` | No (default `fairfield_docs`) | Qdrant collection name |
| `HUGGING_FACE_TOKEN` | Recommended | Embeddings and primary chat provider |
| `LLM_API_KEY` | Recommended | OpenRouter key, chat fallback |
| `FIREWORKS_API_KEY` | Optional | Embedding and chat fallback |
| `FIRECRAWL_API_KEY` | For Firecrawl crawl jobs | Crawler |
| `FALKORDB_URL` | Optional | Graph expansion for Graph+Vector RAG |
| `FALKORDB_GRAPH` | No (default `crawlect`) | FalkorDB graph name |
| `GITHUB_TOKEN` | Optional | Create and close issues |
| `CRAWLECT_DB_PATH` | No (default `data/crawlect.db`) | SQLite file location |

Never commit real keys. `.streamlit/secrets.toml` and `.env` are git-ignored.

## Deploy to Streamlit Community Cloud

1. Push this repository to GitHub.
2. In [share.streamlit.io](https://share.streamlit.io), choose **Create app**, select the repository and branch, and set the main file path to `app.py`.
3. Under **Advanced settings → Secrets**, paste the contents of `secrets.toml.example` with your values filled in.
4. Deploy.

Storage on Streamlit Community Cloud is not durable. The SQLite file in `data/` is reset when the app restarts or is redeployed. Qdrant and FalkorDB are external services, so their data persists. Background jobs also stop if the app goes to sleep, so re-run any benchmark that was interrupted.

## Tests

```powershell
pip install pytest
pytest -q
```

## Notes

- The Qdrant collection name defaults to `fairfield_docs` so existing vectors keep working. Change `QDRANT_COLLECTION` for a new knowledge base.
- Vector IDs use the same deterministic formula as the previous indexer, so re-indexing overwrites points instead of duplicating them.
