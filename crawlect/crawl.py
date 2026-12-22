"""Crawling and indexing: Firecrawl jobs, a built-in BFS crawler, and bulk indexing."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable
from urllib.parse import urljoin, urlparse, urldefrag

from . import clients, db
from .clients import ProviderError, Qdrant
from .rag import index_document

log = logging.getLogger("crawlect")
Report = Callable[..., None] | None


def _noop(**_: Any) -> None:
    return None


def detect_page_type(url: str) -> str:
    """Firecrawl-job classification (crawlWebsite)."""
    if "catalog.fairfield" in url:
        return "catalog"
    if "itskb" in url or "atlassian" in url:
        return "it_kb"
    if "/faculty" in url or "/staff" in url:
        return "faculty"
    if "/course" in url or "/academics" in url:
        return "course"
    if "/news" in url or "/events" in url:
        return "news"
    if "/admission" in url:
        return "admissions"
    return "general"


def detect_page_type_bfs(url: str) -> str:
    """Classification used by the built-in crawler (crawlAndBenchmark)."""
    if "/catalog" in url:
        return "catalog"
    if "/faculty" in url or "/staff" in url:
        return "faculty"
    if "/course" in url or "/academic" in url:
        return "course"
    if "/news" in url or "/event" in url:
        return "news"
    if "/it" in url or "/help" in url or "/support" in url:
        return "it_kb"
    return "general"


def html_to_text(html: str) -> str:
    text = re.sub(r"<script[\s\S]*?</script>", "", html, flags=re.IGNORECASE)
    text = re.sub(r"<style[\s\S]*?</style>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:8000]


def extract_title(html: str) -> str:
    match = re.search(r"<title[^>]*>([^<]+)</title>", html, flags=re.IGNORECASE)
    return match.group(1).strip()[:200] if match else ""


def extract_links(html: str, base_url: str) -> list[str]:
    base_host = urlparse(base_url).hostname
    links: list[str] = []
    seen: set[str] = set()
    for href in re.findall(r"href=[\"']([^\"'#?]+)[\"']", html, flags=re.IGNORECASE):
        absolute = urldefrag(urljoin(base_url, href))[0].split("?")[0]
        parsed = urlparse(absolute)
        if parsed.scheme.startswith("http") and parsed.hostname == base_host and absolute not in seen:
            seen.add(absolute)
            links.append(absolute)
    return links


def crawl_firecrawl_job(
    store: db.Store,
    job_id: str,
    urls: list[str],
    max_depth: int = 3,
    max_pages: int = 500,
    report: Report = None,
) -> dict[str, Any]:
    """Crawl seed URLs with Firecrawl and store each page as a raw CrawledDocument."""
    report = report or _noop
    store.update(db.CRAWL_JOB, job_id, {"status": "running", "started_at": db.now_iso(), "pages_total": max_pages})
    total = 0
    errors: list[str] = []
    per_seed = max(1, max_pages // max(1, len(urls)))
    for seed in urls:
        try:
            pages = clients.firecrawl_crawl(seed, limit=per_seed, max_depth=max_depth)
        except (ProviderError, KeyError, ValueError) as exc:
            errors.append(f"Error crawling {seed}: {exc}")
            continue
        for page in pages:
            content = page.get("markdown") or page.get("content") or ""
            if not content:
                continue
            meta = page.get("metadata") or {}
            url = meta.get("sourceURL") or page.get("url") or ""
            store.create(
                db.CRAWLED_DOCUMENT,
                {
                    "url": url,
                    "title": meta.get("title") or "",
                    "content": content[:50000],
                    "source_domain": urlparse(url).hostname,
                    "crawl_job_id": job_id,
                    "status": "raw",
                    "word_count": len(content.split()),
                    "page_type": detect_page_type(url),
                },
            )
            total += 1
        store.update(db.CRAWL_JOB, job_id, {"pages_crawled": total})
        report(pages_crawled=total)

    store.update(
        db.CRAWL_JOB,
        job_id,
        {
            "status": "failed" if errors and total == 0 else "completed",
            "pages_crawled": total,
            "completed_at": db.now_iso(),
            "error_message": "; ".join(errors),
        },
    )
    return {"pages_crawled": total, "errors": errors}


def crawl_bfs(
    store: db.Store,
    seed_url: str,
    max_pages: int,
    report: Report = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Breadth-first crawl with plain HTTP fetches (no Firecrawl key needed).

    Returns the CrawlJob id and the stored documents.
    """
    report = report or _noop
    limit = min(max_pages, 25)
    host = urlparse(seed_url).hostname or seed_url
    job = store.create(
        db.CRAWL_JOB,
        {
            "name": f"E2E — {host}",
            "urls": [seed_url],
            "max_depth": 2,
            "max_pages": limit,
            "crawl_type": "manual",
            "status": "running",
            "started_at": db.now_iso(),
            "pages_total": limit,
        },
    )

    visited: set[str] = set()
    queue = [seed_url]
    docs: list[dict[str, Any]] = []
    while queue and len(docs) < limit:
        url = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        html = clients.fetch_html(url)
        if not html or len(html) < 200:
            continue
        content = html_to_text(html)
        if len(content) < 100:
            continue
        title = extract_title(html)
        stored = store.create(
            db.CRAWLED_DOCUMENT,
            {
                "url": url,
                "title": title,
                "content": content,
                "source_domain": urlparse(url).hostname,
                "crawl_job_id": job["id"],
                "status": "raw",
                "word_count": len(content.split()),
                "page_type": detect_page_type_bfs(url),
            },
        )
        docs.append(stored)
        report(pages_crawled=len(docs))
        for link in extract_links(html, url)[:4]:
            if link not in visited:
                queue.append(link)

    store.update(
        db.CRAWL_JOB,
        job["id"],
        {"status": "completed", "pages_crawled": len(docs), "completed_at": db.now_iso()},
    )
    return job["id"], docs


def index_raw_documents(
    store: db.Store,
    document_ids: list[str] | None = None,
    report: Report = None,
) -> dict[str, Any]:
    """Embed raw documents into Qdrant (indexDocuments)."""
    report = report or _noop
    qdrant = Qdrant()
    qdrant.ensure_collection()
    if document_ids:
        docs = [d for d in store.list(db.CRAWLED_DOCUMENT, order="created_date") if d["id"] in set(document_ids)]
    else:
        docs = store.list(db.CRAWLED_DOCUMENT, order="created_date", where={"status": "raw"})

    indexed = 0
    errors: list[str] = []
    for doc in docs:
        try:
            chunks = index_document(doc, qdrant)
            store.update(
                db.CRAWLED_DOCUMENT,
                doc["id"],
                {"status": "indexed", "vector_indexed": True, "chunk_count": chunks},
            )
            indexed += 1
        except (ProviderError, ValueError, KeyError) as exc:
            errors.append(f"Doc {doc['id']}: {exc}")
            store.update(db.CRAWLED_DOCUMENT, doc["id"], {"status": "failed"})
        report(indexed=indexed)
    return {"indexed": indexed, "errors": errors}
