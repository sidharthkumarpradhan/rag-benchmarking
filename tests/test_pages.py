"""Smoke tests: every Streamlit page renders without exceptions against an empty store."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PAGES = ["views/chat.py", "views/benchmark.py", "views/pipeline.py", "views/documents.py", "views/github.py", "views/settings.py"]


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CRAWLECT_DB_PATH", str(tmp_path / "pages.db"))
    for name in ["QDRANT_URL", "QDRANT_API_KEY", "HUGGING_FACE_TOKEN", "HF_API_KEY", "LLM_API_KEY", "FIREWORKS_API_KEY", "FIRECRAWL_API_KEY", "FALKORDB_URL", "GITHUB_TOKEN"]:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("page", PAGES)
def test_page_renders_without_exceptions(page):
    at = AppTest.from_file(str(ROOT / page), default_timeout=30).run()
    assert not at.exception, [e.value for e in at.exception]


def test_settings_reports_unconfigured_services():
    at = AppTest.from_file(str(ROOT / "views/settings.py"), default_timeout=30).run()
    assert not at.exception
    assert any("0 of 7 services configured" in c.value for c in at.caption)


def test_app_entry_point_builds_navigation():
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    assert not at.exception
