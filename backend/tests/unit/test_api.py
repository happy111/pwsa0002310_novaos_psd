import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.testing.fakes import DEMO_HEADERS, COMPONENT, FIXTURES, FakeExtraction, FakeS3
from backend.app import Services, create_app
from backend.config import Settings
from agent.tools.reference_library import SLOTS
from backend.store import Store

DOCS = FIXTURES / "docs"
SPEC = Path(__file__).resolve().parents[3] / "specs" / "spec.md"


def services(available=True, extraction=None):
    s3 = FakeS3()
    svc = Services(settings=Settings(web_dist=Path("/nonexistent")), s3=s3, store=Store(s3, "novos-agents", "psd-engine"))
    if available:
        svc.extraction, svc.component, svc.unavailable_reason = extraction or FakeExtraction(), COMPONENT, None
    else:
        svc.unavailable_reason = "document-processing-tools is DRAFT, not APPROVED"
    svc.storage_error = None
    return svc


@pytest.fixture
def svc():
    return services()


@pytest.fixture
def api(svc):
    with TestClient(create_app(svc, connect=False), headers=DEMO_HEADERS) as client:
        yield client


def new_run(api) -> str:
    response = api.post("/api/runs", json={"name": "Brand X gaps", "brand": "Brand X"})
    assert response.status_code == 201
    return response.json()["run_id"]


def upload(api, run_id, name, label="other"):
    with open(DOCS / name, "rb") as f:
        return api.post(f"/api/runs/{run_id}/files", files={"file": (name, f)}, data={"label": label})


def test_health_reports_the_component(api):
    body = api.get("/api/health").json()
    assert body["ok"] and body["extraction"]["available"]
    assert body["extraction"]["component"]["record_version"] == "1.0.0"
    assert body["models"]["behavior_gap"] == "us.anthropic.claude-sonnet-5-5"


def test_unavailable_component_blocks_uploads_with_the_reason():
    # AC-13
    with TestClient(create_app(services(available=False), connect=False), headers=DEMO_HEADERS) as api:
        health = api.get("/api/health").json()
        assert not health["ok"] and "not APPROVED" in health["extraction"]["reason"]
        run_id = new_run(api)
        response = upload(api, run_id, "market_map.png")
        assert response.status_code == 503 and "not APPROVED" in response.json()["detail"]


def test_runs_are_created_and_listed(api):
    run_id = new_run(api)
    assert [r["run_id"] for r in api.get("/api/runs").json()["runs"]] == [run_id]
    detail = api.get(f"/api/runs/{run_id}").json()
    assert detail["run"]["brand"] == "Brand X" and detail["state"] is None and detail["files"] == []
    assert api.get("/api/runs/00000000-0000-0000-0000-000000000000").status_code == 404


def test_new_run_needs_name_and_brand(api):
    assert api.post("/api/runs", json={"name": " ", "brand": "Brand X"}).status_code == 422


@pytest.mark.parametrize(
    "name, first_locator",
    [("market_map.png", "image"), ("findings.docx", "para 1"), ("opportunity.pptx", "slide 1"),
     ("sog_table.xlsx", "sheet Clusters"), ("transcript.pdf", "page 1")],
)
def test_upload_is_extracted_with_locators(api, name, first_locator):
    # AC-11: stored, extracted, status shown, parsed text available.
    run_id = new_run(api)
    response = upload(api, run_id, name, label="research")
    assert response.status_code == 201
    created = response.json()
    assert created["status"] == "extracting" and created["label"] == "research"

    files = api.get(f"/api/runs/{run_id}").json()["files"]
    assert [f["status"] for f in files] == ["ready"]
    parsed = api.get(f"/api/runs/{run_id}/files/{created['file_id']}/parsed").json()
    assert parsed["pages"][0]["locator"] == first_locator
    assert parsed["extraction"]["record_version"] == "1.0.0"


def test_pdf_is_extracted_page_by_page(svc, api):
    run_id = new_run(api)
    file_id = upload(api, run_id, "transcript.pdf").json()["file_id"]
    assert [c.rsplit("/", 1)[-1] for c in svc.extraction.calls] == ["0001.pdf", "0002.pdf", "0003.pdf"]
    parsed = api.get(f"/api/runs/{run_id}/files/{file_id}/parsed").json()
    assert [p["locator"] for p in parsed["pages"]] == ["page 1", "page 2", "page 3"]


def test_failed_extraction_is_reported():
    with TestClient(create_app(services(extraction=FakeExtraction(fail_all=True)), connect=False), headers=DEMO_HEADERS) as api:
        run_id = new_run(api)
        file_id = upload(api, run_id, "findings.docx").json()["file_id"]
        [meta] = api.get(f"/api/runs/{run_id}").json()["files"]
        assert meta["status"] == "failed" and meta["error_code"] == "E010"
        response = api.get(f"/api/runs/{run_id}/files/{file_id}/parsed")
        assert response.status_code == 404 and "failed" in response.json()["detail"]


def test_unsupported_file_type(api):
    run_id = new_run(api)
    response = api.post(f"/api/runs/{run_id}/files", files={"file": ("notes.txt", b"hello")})
    assert response.status_code == 415


def test_every_write_uses_kms(svc, api):
    run_id = new_run(api)
    upload(api, run_id, "transcript.pdf")
    assert svc.s3.writes and all(w["ServerSideEncryption"] == "aws:kms" for w in svc.s3.writes)


class TestReferenceLibrary:
    def test_lists_every_slot(self, api):
        slots = api.get("/api/reference").json()["slots"]
        assert [s["slot"] for s in slots] == [s.slot for s in SLOTS]
        assert all(s["versions"] == [] for s in slots)

    def test_upload_creates_a_new_version_each_time(self, api):
        for _ in range(2):
            with open(DOCS / "findings.docx", "rb") as f:
                assert api.post("/api/reference/hi_playbook", files={"file": ("playbook.docx", f)}).status_code == 201
        [slot] = [s for s in api.get("/api/reference").json()["slots"] if s["slot"] == "hi_playbook"]
        assert len(slot["versions"]) == 2
        newest = slot["versions"][0]
        assert newest["status"] == "ready" and newest["version"] > slot["versions"][1]["version"]
        parsed = api.get(f"/api/reference/hi_playbook/{newest['version']}/parsed").json()
        assert parsed["pages"][0]["locator"] == "para 1"

    def test_unknown_slot(self, api):
        assert api.post("/api/reference/nope", files={"file": ("a.docx", b"x")}).status_code == 404

    def test_slots_match_spec_section_2(self):
        section = SPEC.read_text(encoding="utf-8").split("## 2. Source documents")[1].split("\n## ")[0]
        rows = [line for line in section.splitlines() if line.startswith("| `")]
        names = {name for row in rows for name in re.findall(r"`([^`]+)`", row.split("|")[1])}
        names.discard("golden_set/*.json")  # evaluations are deferred (spec §9)
        assert names == {s.title for s in SLOTS}
