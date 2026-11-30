# api/tests/test_api.py
# Tests for the Datum API. No real AI engine and no network: a fake engine answers instantly.
# TestClient sends real HTTP requests to the app without starting a server.

import json
import time

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from api.store import Store
from engine import cache, providers
from engine.tests.make_fixture import build_fixture

CONDUCTIVITY = {
    "material": "EG-P", "property": "electrical conductivity", "value": "590", "error": "20",
    "unit": "S/cm", "page": 3, "evidence": "EG-P\n590 ± 20", "conditions": "", "origin": "this paper",
}


def fake_answer(prompt):
    # the suggestion prompt: "which properties does this paper report?"
    if "decide what data to extract" in prompt:
        return json.dumps({"rows": [{"property": "electrical conductivity", "unit": "S/cm"}]})
    # the extraction prompt: answer only for the conductivity page
    if "=== PAGE 3 ===" in prompt:
        return json.dumps({"rows": [CONDUCTIVITY]})
    return json.dumps({"rows": []})


def fake_engine():
    return [{"name": "Fake", "model": "fake", "call": fake_answer}], []


def no_engine():
    return [], ["no keys"]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(providers.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(providers, "COOLDOWN_SECONDS", 0)


def make_client(tmp_path, engine=fake_engine):
    return TestClient(create_app(Store(str(tmp_path / "data")), engine))


@pytest.fixture
def client(tmp_path):
    return make_client(tmp_path)


def upload(client, data=None, name="paper.pdf"):
    data = build_fixture() if data is None else data
    return client.post("/papers", files={"file": (name, data, "application/pdf")})


def wait_for(client, run_id, seconds=10):
    # what the frontend does: ask "how's it going?" until the run finishes
    deadline = time.time() + seconds
    while time.time() < deadline:
        run = client.get(f"/runs/{run_id}").json()
        if run["status"] in ("done", "failed"):
            return run
        time.sleep(0.05)
    raise AssertionError("run did not finish in time")


def test_health_lists_engine_names_only(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "engines": ["Fake"]}


def test_upload_returns_paper_info(client):
    response = upload(client, name="crystallized.pdf")
    assert response.status_code == 201
    paper = response.json()
    assert paper["name"] == "crystallized.pdf"
    assert paper["pages"] == 4
    assert len(paper["id"]) == 16


def test_same_pdf_gets_same_id(client):
    data = build_fixture()  # built once: each build stamps a new creation time into the pdf
    first = upload(client, data).json()
    second = upload(client, data, name="renamed.pdf").json()
    assert first["id"] == second["id"]


def test_rejects_files_that_are_not_pdfs(client):
    response = upload(client, data=b"hello, I am a text file", name="notes.pdf")
    assert response.status_code == 400


def test_rejects_broken_pdf_with_pdf_header(client):
    response = upload(client, data=b"%PDF-1.7 then garbage", name="broken.pdf")
    assert response.status_code == 400


def test_file_name_cannot_escape_folder(client):
    paper = upload(client, name="../../etc/passwd.pdf").json()
    assert paper["name"] == "passwd.pdf"


def test_run_lifecycle(client):
    paper = upload(client).json()
    response = client.post("/runs", json={"paper_ids": [paper["id"]], "properties": "electrical conductivity"})
    assert response.status_code == 202
    started = response.json()
    assert started["status"] in ("queued", "running")

    run = wait_for(client, started["id"])
    assert run["status"] == "done", run["detail"]
    assert run["detail"] == "1 value from 1 paper"
    [row] = run["rows"]
    assert row["material"] == "EG-P"
    assert row["value"] == "590"
    assert row["page"] == 3
    assert row["status"] == "verified"
    assert isinstance(row["checks"], list)
    assert row["id"] == f"{run['id']}-0"
    # the efficiency report
    stats = run["stats"]
    assert stats["ai_calls"] >= 1
    assert stats["calls_by_engine"] == {"Fake": stats["ai_calls"]}
    assert stats["rate_limited"] == 0
    assert stats["pages_sent"] < stats["pages_total"]  # the filter skipped pages without the property


def test_empty_properties_uses_suggestions(client):
    paper = upload(client).json()
    started = client.post("/runs", json={"paper_ids": [paper["id"]], "properties": ""}).json()
    run = wait_for(client, started["id"])
    assert run["status"] == "done", run["detail"]
    assert [row["property"] for row in run["rows"]] == ["electrical conductivity"]


def test_suggestions_endpoint(client):
    paper = upload(client).json()
    response = client.post("/suggestions", json={"paper_ids": [paper["id"]]})
    assert response.status_code == 200
    assert response.json()["items"] == [{"name": "electrical conductivity", "unit": "S/cm", "papers": ["paper.pdf"]}]


def test_run_without_engine_fails_clearly(tmp_path):
    client = make_client(tmp_path, engine=no_engine)
    paper = upload(client).json()
    started = client.post("/runs", json={"paper_ids": [paper["id"]], "properties": "conductivity"}).json()
    run = wait_for(client, started["id"])
    assert run["status"] == "failed"
    assert "No AI engine" in run["detail"]


def test_engine_crash_marks_run_failed(tmp_path):
    def crashing_engine():
        raise RuntimeError("boom")

    client = make_client(tmp_path, engine=crashing_engine)
    paper = upload(client).json()
    started = client.post("/runs", json={"paper_ids": [paper["id"]], "properties": "conductivity"}).json()
    run = wait_for(client, started["id"])
    assert run["status"] == "failed"
    assert "boom" not in run["detail"]  # internal errors stay in the server log, not in the browser


def test_unknown_run_is_404(client):
    assert client.get("/runs/nope").status_code == 404


def test_unknown_paper_is_404(client):
    response = client.post("/runs", json={"paper_ids": ["0123456789abcdef"], "properties": "x"})
    assert response.status_code == 404


def test_run_needs_at_least_one_paper(client):
    response = client.post("/runs", json={"paper_ids": [], "properties": "x"})
    assert response.status_code == 422


def test_cors_allows_our_frontend_only(client):
    ours = client.get("/health", headers={"Origin": "http://localhost:3000"})
    assert ours.headers.get("access-control-allow-origin") == "http://localhost:3000"
    theirs = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in theirs.headers
