"""Behavior Gap runs and Gate 1 through the Workflow API, with the agent faked (spec §4, AC-3, AC-8, AC-12)."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.testing.fakes import DEMO_HEADERS, COMPONENT, FIXTURES, FakeExtraction, FakeInvoker, FakeS3
from backend.app import Services, create_app
from backend.config import Settings
from backend.store import Store

DOCS = FIXTURES / "docs"


def make_services(invoker=None):
    s3 = FakeS3()
    svc = Services(settings=Settings(web_dist=Path("/nonexistent")), s3=s3, store=Store(s3, "novos-agents", "psd-engine"),
                   invoker=invoker or FakeInvoker())
    svc.extraction, svc.component, svc.unavailable_reason, svc.storage_error = FakeExtraction(), COMPONENT, None, None
    return svc


@pytest.fixture
def svc():
    return make_services()


@pytest.fixture
def api(svc):
    with TestClient(create_app(svc, connect=False), headers=DEMO_HEADERS) as client:
        yield client


def new_run(api, upload="sog_table.xlsx") -> str:
    run_id = api.post("/api/runs", json={"name": "Gaps", "brand": "Brand X"}).json()["run_id"]
    if upload:
        with open(DOCS / upload, "rb") as f:
            api.post(f"/api/runs/{run_id}/files", files={"file": (upload, f)}, data={"label": "sog_table"})
    return run_id


def start(api, run_id, **body):
    return api.post(f"/api/runs/{run_id}/behavior-gap", json={"mode": "write", "user_request": "Write gaps."} | body)


def detail(api, run_id):
    return api.get(f"/api/runs/{run_id}").json()


def decide(api, run_id, revision_id, decision="approve", comment="", name="Kendall"):
    return api.post(f"/api/runs/{run_id}/revisions/{revision_id}/decision",
                    json={"decision": decision, "approver_name": name, "comment": comment,
                          "checklist": ["Current behaviors are observable"]})


def latest_revision(api, run_id) -> dict:
    return detail(api, run_id)["revisions"][-1]


def test_a_run_becomes_a_draft_revision(svc, api):
    run_id = new_run(api)
    response = start(api, run_id)
    assert response.status_code == 202 and response.json()["status"] == "queued"

    d = detail(api, run_id)
    assert d["state"] == "gap_draft"
    assert [j["status"] for j in d["jobs"]] == ["succeeded"]
    [revision] = d["revisions"]
    assert revision["revision"]["agent"] == "behavior_gap" and revision["decision"] is None
    assert revision["output"]["gaps"][0]["handoff_completeness"]["complete"] is False  # AC-3: shown, not bypassed

    [payload] = svc.invoker.payloads
    assert payload["input"]["brand"] == "Brand X"
    assert [f["label"] for f in payload["input"]["files"]] == ["sog_table"]


def test_knowledge_is_the_latest_ready_reference_version(svc, api):
    for name in ("findings.docx", "findings.docx"):
        with open(DOCS / name, "rb") as f:
            api.post("/api/reference/sog_handoff_schema", files={"file": ("schema.docx", f)})
    newest = api.get("/api/reference").json()["slots"][1]["versions"][0]["version"]
    start(api, new_run(api))
    [knowledge] = svc.invoker.payloads[0]["knowledge"]
    assert (knowledge["slot"], knowledge["version"]) == ("sog_handoff_schema", newest)


def test_refresh_mode_is_rejected(api):
    # AC-12
    response = start(api, new_run(api), mode="refresh")
    assert response.status_code == 422 and "not in PoC scope" in response.json()["detail"]


def test_no_inputs_is_rejected(api):
    response = start(api, new_run(api, upload=None))
    assert response.status_code == 422 and "at least one of" in response.json()["detail"]


def test_gate_1_must_review_before_another_run(api):
    run_id = new_run(api)
    start(api, run_id)
    response = start(api, run_id)
    assert response.status_code == 409 and "Gate 1" in response.json()["detail"]


def test_approval_locks_the_gap(api):
    run_id = new_run(api)
    start(api, run_id)
    revision_id = latest_revision(api, run_id)["revision"]["revision_id"]
    response = decide(api, run_id, revision_id)
    assert response.status_code == 201 and response.json()["job"] is None
    d = detail(api, run_id)
    assert d["state"] == "gap_approved"
    decision = d["revisions"][0]["decision"]
    assert (decision["approver_id"], decision["decision"]) == ("Kendall", "approve")
    assert decision["checklist"] == ["Current behaviors are observable"]
    assert start(api, run_id).status_code == 409


def test_decision_is_written_once(svc, api):
    # AC-8
    run_id = new_run(api)
    start(api, run_id)
    revision_id = latest_revision(api, run_id)["revision"]["revision_id"]
    decide(api, run_id, revision_id)
    assert decide(api, run_id, revision_id, "request_changes", "too late").status_code == 409
    writes = [w for w in svc.s3.writes if w["Key"].endswith("decision.json")]
    assert len(writes) == 1


def test_request_changes_starts_the_next_revision(svc, api):
    run_id = new_run(api)
    start(api, run_id)
    first = latest_revision(api, run_id)["revision"]["revision_id"]
    response = decide(api, run_id, first, "request_changes", "Cluster A is 1,200 patients from claims data.")
    assert response.status_code == 201 and response.json()["job"]["parent_revision_id"] == first

    d = detail(api, run_id)
    assert d["state"] == "gap_draft" and len(d["revisions"]) == 2
    assert d["revisions"][1]["revision"]["parent_revision_id"] == first  # R-LC-2
    follow_up = svc.invoker.payloads[1]["input"]
    assert follow_up["mode"] == "refine"
    assert follow_up["existing_gaps"] == [d["revisions"][0]["output"]["gaps"][0]["gap_statement"]]
    assert "1,200 patients" in follow_up["user_request"] and "How large is Cluster A?" in follow_up["user_request"]


def test_request_changes_needs_a_comment(api):
    run_id = new_run(api)
    start(api, run_id)
    revision_id = latest_revision(api, run_id)["revision"]["revision_id"]
    response = decide(api, run_id, revision_id, "request_changes", " ")
    assert response.status_code == 422 and "needs a comment" in response.json()["detail"]


def test_unknown_revision(api):
    run_id = new_run(api)
    start(api, run_id)
    assert decide(api, run_id, "00000000-0000-4000-8000-000000000000").status_code == 404


def test_failed_agent_leaves_the_state_and_can_be_retried():
    svc = make_services(FakeInvoker(error="Bedrock throttled"))
    with TestClient(create_app(svc, connect=False), headers=DEMO_HEADERS) as api:
        run_id = new_run(api)
        start(api, run_id)
        d = detail(api, run_id)
        assert d["state"] is None and d["revisions"] == []
        assert d["jobs"][0]["status"] == "failed" and "Bedrock throttled" in d["jobs"][0]["error"]
        svc.invoker.error = None
        assert start(api, run_id).status_code == 202
        assert detail(api, run_id)["state"] == "gap_draft"


def test_interrupted_jobs_are_failed_at_startup(svc):
    with TestClient(create_app(svc, connect=False), headers=DEMO_HEADERS) as api:
        run_id = new_run(api)
    from backend.agent_runs import JobRecord, JobStatus, Ledger, now
    import uuid

    ledger = Ledger(svc.store, uuid.UUID(run_id))
    ledger.put_job(JobRecord(job_id=uuid.uuid4(), agent="behavior_gap", status=JobStatus.RUNNING,
                             revision_id=uuid.uuid4(), created_at=now()))
    svc.fail_interrupted_jobs()
    [job] = ledger.history().jobs
    assert job.status is JobStatus.FAILED and "restarted" in job.error
