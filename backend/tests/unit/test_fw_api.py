"""5 Whys runs and Gate 2 through the Workflow API, with the agents faked (spec §4, AC-4, AC-7, AC-8)."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.five_whys.postchecks import REFUSAL
from agent.testing.fakes import DEMO_HEADERS, COMPONENT, FIXTURES, FakeExtraction, FakeInvoker, FakeS3
from backend.app import Services, create_app
from backend.config import Settings
from backend.store import Store

DOCS = FIXTURES / "docs"


@pytest.fixture
def svc():
    s3 = FakeS3()
    svc = Services(settings=Settings(web_dist=Path("/nonexistent")), s3=s3, store=Store(s3, "novos-agents", "psd-engine"),
                   invoker=FakeInvoker())
    svc.extraction, svc.component, svc.unavailable_reason, svc.storage_error = FakeExtraction(), COMPONENT, None, None
    return svc


@pytest.fixture
def api(svc):
    with TestClient(create_app(svc, connect=False), headers=DEMO_HEADERS) as client:
        yield client


def upload(api, run_id, name, **data):
    with open(DOCS / name, "rb") as f:
        return api.post(f"/api/runs/{run_id}/files", files={"file": (name, f)}, data=data)


def detail(api, run_id):
    return api.get(f"/api/runs/{run_id}").json()


def decide(api, run_id, revision_id, decision="approve", comment=""):
    return api.post(f"/api/runs/{run_id}/revisions/{revision_id}/decision",
                    json={"decision": decision, "approver_name": "Kendall", "comment": comment})


def approved_run(api, pmr=True) -> tuple[str, dict]:
    """A run whose gap Gate 1 has approved, and the body to start its 5 Whys."""
    run_id = api.post("/api/runs", json={"name": "Gaps", "brand": "Brand X"}).json()["run_id"]
    upload(api, run_id, "sog_table.xlsx", label="sog_table")
    if pmr:
        upload(api, run_id, "findings.docx", evidence_type="transcript", study_id="S2")
    api.post(f"/api/runs/{run_id}/behavior-gap", json={"mode": "write"})
    revision = detail(api, run_id)["revisions"][-1]
    decide(api, run_id, revision["revision"]["revision_id"])
    gap = revision["output"]["gaps"][0]
    return run_id, {"gap_revision_id": revision["revision"]["revision_id"], "gap_id": gap["gap_id"],
                    "why_question": "Why do community cardiologists prescribe drug A instead of initiating B?",
                    "customer_segment": "community cardiologists", "team_hypotheses": ["Fear of blame", " "]}


def start(api, run_id, body):
    return api.post(f"/api/runs/{run_id}/five-whys", json=body)


def whys(api, run_id):
    return [r for r in detail(api, run_id)["revisions"] if r["revision"]["agent"] == "five_whys"]


def test_pmr_files_carry_evidence_and_stay_out_of_the_behavior_gap(svc, api):
    run_id, _ = approved_run(api)
    files = detail(api, run_id)["files"]
    assert [(f["filename"], f["label"], f["evidence_type"], f["study_id"]) for f in files] == [
        ("sog_table.xlsx", "sog_table", None, None), ("findings.docx", None, "transcript", "S2")]
    [bg_payload] = svc.invoker.payloads
    assert [f["s3_uri"].rsplit("/", 1)[1] for f in bg_payload["input"]["files"]] == ["sog_table.xlsx"]


def test_pmr_must_be_docx_pdf_or_pptx_and_name_its_study(api):
    run_id, _ = approved_run(api, pmr=False)
    assert upload(api, run_id, "sog_table.xlsx", evidence_type="transcript", study_id="S1").status_code == 415
    assert upload(api, run_id, "findings.docx", evidence_type="transcript").status_code == 422


def test_a_tree_becomes_a_draft_revision(svc, api):
    run_id, body = approved_run(api)
    assert start(api, run_id, body).status_code == 202
    [revision] = whys(api, run_id)
    assert detail(api, run_id)["state"] == "whys_draft"
    assert revision["revision"]["gap_revision_id"] == body["gap_revision_id"]
    payload = svc.invoker.payloads[-1]
    assert payload["gap"]["gap_id"] == body["gap_id"] and payload["prior_output"] is None
    assert payload["input"]["team_hypotheses"] == ["Fear of blame"]
    assert [(f["study_id"], f["evidence_type"]) for f in payload["input"]["pmr_files"]] == [("S2", "transcript")]


def test_five_whys_needs_an_approved_gap(api):
    # AC-4
    run_id = api.post("/api/runs", json={"name": "Gaps", "brand": "Brand X"}).json()["run_id"]
    upload(api, run_id, "sog_table.xlsx", label="sog_table")
    api.post(f"/api/runs/{run_id}/behavior-gap", json={"mode": "write"})
    revision = detail(api, run_id)["revisions"][-1]
    body = {"gap_revision_id": revision["revision"]["revision_id"], "gap_id": revision["output"]["gaps"][0]["gap_id"],
            "why_question": "Why?", "customer_segment": "x"}
    response = start(api, run_id, body)
    assert response.status_code == 409 and "approved at Gate 1" in response.json()["detail"]


def test_unknown_gap_or_no_pmr(api):
    run_id, body = approved_run(api)
    assert start(api, run_id, body | {"gap_id": "00000000-0000-4000-8000-000000000000"}).status_code == 422
    run_id, body = approved_run(api, pmr=False)
    assert start(api, run_id, body).status_code == 422


def test_refusal_is_recorded_and_changes_nothing(svc, api):
    # AC-7: the agent's exact reply lands on the job; no revision, state unchanged.
    svc.invoker.refusal = REFUSAL
    run_id, body = approved_run(api)
    start(api, run_id, body)
    d = detail(api, run_id)
    job = d["jobs"][-1]
    assert (job["agent"], job["status"], job["message"]) == ("five_whys", "refused", REFUSAL)
    assert d["state"] == "gap_approved" and whys(api, run_id) == []
    svc.invoker.refusal = None
    assert start(api, run_id, body).status_code == 202


def test_gate_2_iteration_and_the_end_of_the_run(svc, api):
    run_id, body = approved_run(api)
    start(api, run_id, body)
    assert start(api, run_id, body).status_code == 409  # Gate 2 has not reviewed yet
    v1 = whys(api, run_id)[0]["revision"]["revision_id"]

    response = decide(api, run_id, v1, "request_changes", "Go deeper on branch 1.")
    assert response.status_code == 201 and response.json()["job"]["parent_revision_id"] == v1
    v2 = whys(api, run_id)[1]
    assert v2["revision"]["parent_revision_id"] == v1  # R-LC-2
    follow_up = svc.invoker.payloads[-1]
    assert follow_up["input"]["iteration_instruction"] == "Go deeper on branch 1."
    assert follow_up["input"]["prior_revision_id"] == v1 and follow_up["prior_output"]["revision_id"] == v1
    assert follow_up["input"]["gap_id"] == body["gap_id"]

    assert decide(api, run_id, v2["revision"]["revision_id"]).status_code == 201
    assert detail(api, run_id)["state"] == "whys_approved"
    calls = len(svc.invoker.calls)
    assert start(api, run_id, body).status_code == 409  # R-LC-4: terminal
    assert decide(api, run_id, v2["revision"]["revision_id"], "request_changes", "late").status_code == 409  # AC-8
    assert len(svc.invoker.calls) == calls  # nothing downstream is called
