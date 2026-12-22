"""Thin HTTP clients for the external services the pipelines call.

Provider order matches the original Deno functions: embeddings try HuggingFace
then Fireworks; chat completions try HuggingFace, then OpenRouter, then Fireworks.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass
from typing import Any

import requests

from . import config

log = logging.getLogger("crawlect")

HF_EMBED_URL = "https://router.huggingface.co/hf-inference/models/sentence-transformers/all-MiniLM-L6-v2"
HF_CHAT_URL = "https://router.huggingface.co/v1/chat/completions"
HF_CHAT_MODEL = "meta-llama/Llama-3.1-8B-Instruct"
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_DEFAULT_MODEL = "meta-llama/llama-3.1-8b-instruct:free"
FIREWORKS_EMBED_URL = "https://api.fireworks.ai/inference/v1/embeddings"
FIREWORKS_CHAT_URL = "https://api.fireworks.ai/inference/v1/chat/completions"
FIREWORKS_CHAT_MODEL = "accounts/fireworks/models/llama-v3p1-8b-instruct"
FIREWORKS_EMBED_MODEL = "BAAI/bge-small-en-v1.5"
FIRECRAWL_URL = "https://api.firecrawl.dev/v1/crawl"
GITHUB_API = "https://api.github.com"
EMBEDDING_DIM = 384
TIMEOUT = 60


class ProviderError(RuntimeError):
    """Raised when no configured provider could serve a request."""


@dataclass
class Completion:
    text: str
    tokens: int
    provider: str


def _tokens_estimate(*parts: str) -> int:
    return math.ceil(sum(len(p) for p in parts) / 4)


# ── Embeddings ────────────────────────────────────────────────────────────────


def embed(text: str) -> list[float]:
    """Embed text with HuggingFace, falling back to Fireworks (same 384-dim family)."""
    errors: list[str] = []
    token = config.hf_token()
    if token:
        try:
            res = requests.post(
                HF_EMBED_URL,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"inputs": text, "options": {"wait_for_model": True}},
                timeout=TIMEOUT,
            )
            if res.ok:
                data = res.json()
                if not (isinstance(data, dict) and data.get("error")):
                    return data[0] if data and isinstance(data[0], list) else data
            errors.append(f"HuggingFace {res.status_code}")
        except requests.RequestException as exc:
            errors.append(f"HuggingFace {exc}")

    key = config.fireworks_key()
    if key:
        res = requests.post(
            FIREWORKS_EMBED_URL,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"input": text, "model": FIREWORKS_EMBED_MODEL},
            timeout=TIMEOUT,
        )
        if res.ok:
            embedding = (res.json().get("data") or [{}])[0].get("embedding")
            if embedding:
                return embedding
        errors.append(f"Fireworks {res.status_code}: {res.text[:200]}")
    else:
        errors.append("FIREWORKS_API_KEY not set")

    raise ProviderError("No embedding provider available. " + " | ".join(errors))


# ── Chat completions ─────────────────────────────────────────────────────────


def complete(messages: list[dict[str, str]], max_tokens: int = 400, model: str | None = None) -> Completion:
    """Run a chat completion through the first provider that returns text."""
    failures: list[str] = []

    token = config.hf_token()
    if token:
        try:
            res = requests.post(
                HF_CHAT_URL,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"model": HF_CHAT_MODEL, "messages": messages, "max_tokens": max_tokens},
                timeout=TIMEOUT,
            )
            if res.ok:
                data = res.json()
                text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                if text:
                    return Completion(text, _usage(data, text, messages), "huggingface")
                failures.append("HuggingFace: empty response")
            else:
                failures.append(f"HuggingFace {res.status_code}: {res.text[:200]}")
        except requests.RequestException as exc:
            failures.append(f"HuggingFace {exc}")

    key = config.openrouter_key()
    if key:
        try:
            res = requests.post(
                OPENROUTER_CHAT_URL,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "X-Title": "Crawlect AI",
                },
                json={
                    "model": model or OPENROUTER_DEFAULT_MODEL,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": 0,
                },
                timeout=TIMEOUT,
            )
            if res.ok:
                data = res.json()
                text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                if text:
                    return Completion(text, _usage(data, text, messages), "openrouter")
                failures.append("OpenRouter: empty response")
            else:
                failures.append(f"OpenRouter {res.status_code}: {res.text[:200]}")
        except requests.RequestException as exc:
            failures.append(f"OpenRouter {exc}")
    else:
        failures.append("LLM_API_KEY not set")

    key = config.fireworks_key()
    if key:
        try:
            res = requests.post(
                FIREWORKS_CHAT_URL,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"model": FIREWORKS_CHAT_MODEL, "messages": messages, "max_tokens": max_tokens},
                timeout=TIMEOUT,
            )
            if res.ok:
                data = res.json()
                text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                if text:
                    return Completion(text, _usage(data, text, messages), "fireworks")
                failures.append("Fireworks: empty response")
            else:
                failures.append(f"Fireworks {res.status_code}: {res.text[:200]}")
        except requests.RequestException as exc:
            failures.append(f"Fireworks {exc}")
    else:
        failures.append("FIREWORKS_API_KEY not set")

    raise ProviderError("All LLM providers failed. " + " | ".join(failures))


def _usage(data: dict[str, Any], text: str, messages: list[dict[str, str]]) -> int:
    usage = data.get("usage") or {}
    if usage.get("total_tokens"):
        return int(usage["total_tokens"])
    return _tokens_estimate(text, *(m.get("content", "") for m in messages))


# ── Qdrant ────────────────────────────────────────────────────────────────────


class Qdrant:
    def __init__(self, url: str | None = None, api_key: str | None = None, collection: str | None = None):
        self.url = (url or config.qdrant_url() or "").rstrip("/")
        self.api_key = api_key or config.qdrant_api_key()
        self.collection = collection or config.qdrant_collection()
        if not self.url:
            raise ProviderError("QDRANT_URL is not set")
        if not self.api_key:
            raise ProviderError("QDRANT_API_KEY is not set")

    def _headers(self) -> dict[str, str]:
        return {"api-key": self.api_key or "", "Content-Type": "application/json"}

    def ensure_collection(self) -> None:
        check = requests.get(f"{self.url}/collections/{self.collection}", headers=self._headers(), timeout=TIMEOUT)
        if check.status_code == 404:
            res = requests.put(
                f"{self.url}/collections/{self.collection}",
                headers=self._headers(),
                json={"vectors": {"size": EMBEDDING_DIM, "distance": "Cosine"}},
                timeout=TIMEOUT,
            )
            if not res.ok:
                raise ProviderError(f"Failed to create Qdrant collection: {res.text[:300]}")

    def collection_points(self) -> int:
        res = requests.get(f"{self.url}/collections/{self.collection}", headers=self._headers(), timeout=TIMEOUT)
        if not res.ok:
            return 0
        return int((res.json().get("result") or {}).get("points_count") or 0)

    def upsert(self, points: list[dict[str, Any]]) -> None:
        if not points:
            return
        for start in range(0, len(points), 50):
            res = requests.put(
                f"{self.url}/collections/{self.collection}/points",
                headers=self._headers(),
                json={"points": points[start : start + 50]},
                timeout=TIMEOUT,
            )
            if not res.ok:
                raise ProviderError(f"Qdrant upsert failed: {res.text[:300]}")

    def search(self, vector: list[float], limit: int = 5) -> list[dict[str, Any]]:
        res = requests.post(
            f"{self.url}/collections/{self.collection}/points/search",
            headers=self._headers(),
            json={"vector": vector, "limit": limit, "with_payload": True},
            timeout=TIMEOUT,
        )
        if not res.ok:
            return []
        return res.json().get("result") or []


# ── FalkorDB (graph expansion over HTTP) ─────────────────────────────────────


def graph_query(query: str) -> list[dict[str, Any]]:
    base = config.falkordb_url()
    if not base:
        return []
    try:
        res = requests.post(
            f"{base.rstrip('/')}/graph/{config.falkordb_graph()}/query",
            json={"query": query},
            timeout=TIMEOUT,
        )
        if not res.ok:
            return []
        return res.json().get("results") or []
    except requests.RequestException:
        return []


# ── Firecrawl ────────────────────────────────────────────────────────────────


def firecrawl_crawl(seed_url: str, limit: int, max_depth: int, poll_seconds: int = 5, max_polls: int = 60) -> list[dict[str, Any]]:
    """Start a Firecrawl crawl and poll until it finishes. Returns the page list."""
    key = config.firecrawl_key()
    if not key:
        raise ProviderError("FIRECRAWL_API_KEY not configured")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    started = requests.post(
        FIRECRAWL_URL,
        headers=headers,
        json={
            "url": seed_url,
            "limit": limit,
            "maxDepth": max_depth,
            "scrapeOptions": {"formats": ["markdown", "html"], "onlyMainContent": True},
            "includePaths": [],
            "excludePaths": ["/cdn-cgi/", "/wp-content/uploads/"],
        },
        timeout=TIMEOUT,
    )
    body = started.json() if started.content else {}
    if not started.ok:
        raise ProviderError(f"Failed to start crawl for {seed_url}: {body.get('error', 'Unknown error')}")
    crawl_id = body["id"]
    for _ in range(max_polls):
        time.sleep(poll_seconds)
        status = requests.get(f"{FIRECRAWL_URL}/{crawl_id}", headers=headers, timeout=TIMEOUT).json()
        if status.get("status") in ("completed", "failed"):
            return status.get("data") or []
    return []


# ── GitHub ───────────────────────────────────────────────────────────────────


class GitHub:
    def __init__(self, token: str | None = None):
        self.token = token if token is not None else config.github_token()

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _base(self, owner: str, repo: str) -> str:
        return f"{GITHUB_API}/repos/{owner}/{repo}"

    def repo_stats(self, owner: str, repo: str) -> dict[str, Any]:
        base = self._base(owner, repo)
        closed_res = requests.get(f"{base}/issues", params={"state": "closed", "per_page": 1}, headers=self._headers(), timeout=TIMEOUT)
        repo_res = requests.get(base, headers=self._headers(), timeout=TIMEOUT)
        if not repo_res.ok:
            raise ProviderError(f"GitHub {repo_res.status_code}: {repo_res.text[:200]}")
        data = repo_res.json()
        return {
            "open_issues": data.get("open_issues_count", 0),
            "closed_issues": _total_count(closed_res),
            "stars": data.get("stargazers_count", 0),
            "forks": data.get("forks_count", 0),
            "description": data.get("description"),
            "html_url": data.get("html_url"),
        }

    def list_issues(self, owner: str, repo: str, state: str = "open") -> list[dict[str, Any]]:
        res = requests.get(
            f"{self._base(owner, repo)}/issues",
            params={"state": state, "per_page": 50},
            headers=self._headers(),
            timeout=TIMEOUT,
        )
        if not res.ok:
            raise ProviderError(f"GitHub {res.status_code}: {res.text[:200]}")
        return res.json()

    def create_issue(self, owner: str, repo: str, title: str, body: str, labels: list[str]) -> dict[str, Any]:
        res = requests.post(
            f"{self._base(owner, repo)}/issues",
            headers=self._headers(),
            json={"title": title, "body": body, "labels": labels},
            timeout=TIMEOUT,
        )
        if not res.ok:
            raise ProviderError(f"GitHub {res.status_code}: {res.text[:200]}")
        return res.json()

    def close_issue(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        res = requests.patch(
            f"{self._base(owner, repo)}/issues/{number}",
            headers=self._headers(),
            json={"state": "closed"},
            timeout=TIMEOUT,
        )
        if not res.ok:
            raise ProviderError(f"GitHub {res.status_code}: {res.text[:200]}")
        return res.json()


def _total_count(res: requests.Response) -> int:
    if not res.ok:
        return 0
    header = res.headers.get("x-total-count")
    if header and header.isdigit():
        return int(header)
    return len(res.json())


# ── Plain HTML fetch (used by the built-in BFS crawler) ──────────────────────


def fetch_html(url: str, timeout: float = 8.0) -> str | None:
    try:
        res = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; CrawlectBot/1.0)", "Accept": "text/html"},
            timeout=timeout,
        )
    except requests.RequestException:
        return None
    if not res.ok or "html" not in res.headers.get("content-type", ""):
        return None
    return res.text


def new_id() -> str:
    return uuid.uuid4().hex
