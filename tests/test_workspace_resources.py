"""Offline contract for the workspace's public link directory."""

import re
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from core.mock_service import MockEngineService
from tools import health_reference_catalog as catalog
from tools import health_references


URL = "/api/workspace/resources"


@pytest.fixture
def client(monkeypatch):
    # api.main also constructs a default app at import time. Keep a standalone run offline.
    monkeypatch.setitem(sys.modules, "examples.fitness_live_probe",
                        SimpleNamespace(configure_model_for_probe=lambda: None))
    from api.main import create_app

    def unexpected(*args, **kwargs):
        pytest.fail("Reading the directory must not schedule web checks or model calls")

    service = MockEngineService(synchronous=True)
    monkeypatch.setattr(health_references._WORKERS, "submit", unexpected)
    monkeypatch.setattr(health_references, "_check_page", unexpected)
    monkeypatch.setattr(service.model_manager, "activate", unexpected)
    with TestClient(create_app(service)) as instance:
        yield instance
    assert service.calls == []


def test_resources_are_a_public_projection_without_summaries_or_user_context(client):
    response = client.get(URL)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.json() == {
        "sources": [
            {"topic": key, "title": source.title, "organization": source.organization,
             "url": source.url, "locator": source.locator}
            for key, source in catalog.SOURCES.items()
        ],
        "directories": [
            {key: row[key] for key in ("title", "organization", "region", "url", "steps")}
            for row in catalog.DIRECTORIES
        ],
    }


def test_resources_do_not_accept_search_or_writes(client):
    route = client.app.openapi()["paths"][URL]
    assert set(route) == {"get"}
    assert not route["get"].get("parameters")
    assert "requestBody" not in route["get"]
    assert client.post(URL, json={"text": "unused"}).status_code == 405
    assert client.get(URL, params={"q": "unused"}).json() == client.get(URL).json()


def test_resources_skip_unapproved_links(monkeypatch, client):
    source = catalog.SOURCES["glucose"]
    invalid = ["http://wjw.fujian.gov.cn/example", "https://invalid.example/a",
               source.url + "#fragment", source.url + "?q=value"]
    monkeypatch.setattr(catalog, "SOURCES", {
        str(i): replace(source, url=url) for i, url in enumerate(invalid)
    })
    monkeypatch.setattr(catalog, "DIRECTORIES", [{**catalog.DIRECTORIES[0], "url": url} for url in invalid])
    assert client.get(URL).json() == {"sources": [], "directories": []}


def test_browser_pins_each_topic_and_region_to_the_catalog_destination():
    component = Path(__file__).resolve().parents[1] / "frontend/src/components/ResourceLibrary.tsx"
    text = component.read_text(encoding="utf-8")
    sources = re.findall(r"\['([a-z_]+)', '[^']+', '(https://[^']+)'\]", text)
    directories = re.findall(r"\['([^']+)', '(https://[^']+)'\]", text)
    assert sorted(sources) == sorted((key, row.url) for key, row in catalog.SOURCES.items())
    assert sorted(directories) == sorted((row["region"], row["url"]) for row in catalog.DIRECTORIES)
