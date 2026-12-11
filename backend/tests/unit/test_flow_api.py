"""The strategy flow through the Workflow API, agents faked (spec v0.7 §4.1, §6A, AC-14 to AC-18 and the
backend-testable items of strategy flow spec §13)."""

import re
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.testing.fakes import COMPONENT, FIXTURES, FakeExtraction, FakeInvoker, FakeS3
from backend.app import Services, create_app
from backend.config import Settings
from backend.store import Store

DOCS = FIXTURES / "docs"
IPST, INSIGHTS, FUNCTIONAL = "demo-ipst", "demo-insights", "demo-functional"
STATEMENT = "In newly diagnosed patients, community cardiologists currently prescribe drug A instead of initiating drug class B."
REWRITE = "In newly diagnosed patients, community cardiologists currently prescribe drug A instead of starting class B."


def make_services(invoker: FakeInvoker) -> Services:
    s3 = FakeS3()
    svc = Services(settings=Settings(web_dist=Path("/nonexistent")), s3=s3, store=Store(s3, "novos-agents", "psd-engine"),
                   invoker=invoker)
    svc.extraction, svc.component, svc.unavailable_reason, svc.storage_error = FakeExtraction(), COMPONENT, None, None
    return svc


@pytest.fixture
def invoker():
    return FakeInvoker(gap_overrides={"alternatives": [REWRITE]})


@pytest.fixture
def client(invoker):
    with TestClient(create_app(make_services(invoker), connect=False)) as c:
        yield c


class As:
    """Calls the API as one demo user."""

    def __init__(self, client: TestClient, user: str, space: str | None = None) -> None:
        self.c, self.h, self.space = client, {"X-Demo-User": user}, space

    def get(self, path, **kw):
        return self.c.get(f"/api/{path}", headers=self.h, **kw)

    def post(self, path, **kw):
        return self.c.post(f"/api/{path}", headers=self.h, **kw)

    def put(self, path, **kw):
        return self.c.put(f"/api/{path}", headers=self.h, **kw)

    def s(self, path: str) -> str:
        return f"spaces/{self.space}/{path}"

    def state(self) -> dict:
        return self.get(self.s("state")).json()

    def step(self, key: str) -> dict:
        return next(s for s in self.state()["steps"] if s["key"] == key)

    def upload(self, name: str, **data) -> str:
        with open(DOCS / name, "rb") as f:
            response = self.post(self.s("files"), files={"file": (name, f)}, data=data)
        assert response.status_code == 201, response.text
        return response.json()["file_id"]

    def decide(self, key: str, **body):
        gate_id = self.step(key)["gate_id"]
        return self.post(self.s(f"steps/{key}/decision"), json={"gate_id": gate_id} | body)


@pytest.fixture
def people(client):
    space = As(client, IPST).post("spaces", json={"name": "Brand X 2027", "brand": "Brand X"}).json()["space_id"]
    return As(client, IPST, space), As(client, INSIGHTS, space), As(client, FUNCTIONAL, space)


def release_sog(ipst: As, text: str = "Grow initiation of class B in Segment A.") -> None:
    assert ipst.put(ipst.s("steps/sog/text"), json={"text": text}).status_code == 200
    assert ipst.post(ipst.s("steps/sog/release"), json={}).status_code == 201


def run_gaps(insights: As) -> tuple[str, dict]:
    sog_file = insights.upload("sog_table.xlsx", label="sog_table")
    response = insights.post(insights.s("steps/gaps/run"), json={"evidence_ids": [sog_file]})
    assert response.status_code == 202, response.text
    return sog_file, response.json()


def approve_gaps(insights: As, choice: str = "alternative_1") -> dict:
    gap_id = insights.get(insights.s(f"drafts/{insights.step('gaps')['latest_draft_id']}")).json()["output"]["gaps"][0]["gap_id"]
    response = insights.decide("gaps", decision="approve", choices={gap_id: choice})
    assert response.status_code == 201, response.text
    return response.json()


def run_whys(insights: As) -> dict:
    pmr = insights.upload("findings.docx", evidence_type="transcript", study_id="S1")
    gap_id = insights.step("gaps")["release"]["content"]["gaps"][0]["gap_id"]
    response = insights.post(insights.s("steps/whys/run"), json={
        "evidence_ids": [pmr], "gap_id": gap_id, "why_question": "Why do they prescribe drug A?",
        "customer_segment": "community cardiologists", "team_hypotheses": ["Habit"]})
    assert response.status_code == 202, response.text
    return response.json()


def release_whys(insights: As) -> None:
    draft = insights.step("whys")["latest_draft_id"]
    assert insights.post(insights.s("steps/whys/release"), json={"revision_id": draft}).status_code == 201


def pilot_until(ipst, insights, last: str) -> None:
    release_sog(ipst)
    if last == "sog":
        return
    run_gaps(insights)
    approve_gaps(insights)
    if last == "gaps":
        return
    run_whys(insights)
    release_whys(insights)


# --- identity and authorization (AC-15) ---------------------------------------------------------------


def all_routes(routes):
    """Every route, including those of included routers (FastAPI 0.143 keeps those nested)."""
    for route in routes:
        nested = getattr(route, "original_router", None)
        yield from all_routes(nested.routes) if nested is not None else [route]


def test_every_api_route_but_the_public_ones_needs_a_demo_user(client):
    checked = 0
    for route in all_routes(client.app.routes):
        path = getattr(route, "path", "")
        if not path.startswith("/api/") or path in ("/api/health", "/api/demo-users"):
            continue
        url = path
        for part in ("space_id", "revision_id", "job_id", "file_id", "run_id"):
            url = url.replace("{" + part + "}", str(uuid.uuid4()))
        url = url.replace("{key}", "gaps").replace("{session_id}", "s1").replace("{slot}", "x").replace("{version}", "v")
        for method in route.methods:
            assert client.request(method, url).status_code == 401, f"{method} {path}"
            assert client.request(method, url, headers={"X-Demo-User": "someone-else"}).status_code == 401
            checked += 1
    assert checked == 33  # 11 legacy routes and 22 flow routes, besides the 2 public ones


def test_health_and_the_demo_users_are_public(client):
    assert client.get("/api/health").status_code == 200
    users = client.get("/api/demo-users").json()["users"]
    assert [(u["id"], u["role"]) for u in users] == [(IPST, "ipst"), (INSIGHTS, "insights"), (FUNCTIONAL, "functional")]
    assert As(client, INSIGHTS).get("me").json()["role_label"] == "Insights lead"


def test_only_the_strategy_owner_creates_a_space(client):
    assert As(client, INSIGHTS).post("spaces", json={"name": "N", "brand": "B"}).status_code == 403


def test_only_the_owner_writes_and_releases_and_only_the_decider_decides(people):
    ipst, insights, functional = people
    assert insights.put(insights.s("steps/sog/text"), json={"text": "x"}).status_code == 403
    release_sog(ipst)
    assert ipst.post(ipst.s("steps/gaps/run"), json={"evidence_ids": []}).status_code == 403
    run_gaps(insights)
    assert ipst.decide("gaps", decision="request_changes", rationale="no").status_code == 403
    assert functional.decide("gaps", decision="request_changes", rationale="no").status_code == 403
    assert insights.step("gaps")["can_decide"] and not ipst.step("gaps")["can_decide"]  # others see it read-only


# --- states, releases and tasks (§13 items 1 to 3) ----------------------------------------------------


def test_a_fresh_space_starts_at_sources_of_growth(people):
    ipst, insights, _ = people
    state = ipst.state()
    steps = {s["key"]: s for s in state["steps"]}
    assert steps["sog"]["status"] == "ready"
    assert steps["gaps"]["status"] == "waiting" and steps["gaps"]["waiting_on"] == [{"key": "sog", "name": "Sources of growth"}]
    assert [s["key"] for s in state["steps"] if s["later"]] == ["lsa", "amb", "insight", "bt", "mob", "pfs", "met"]
    assert [(t["title"], t["mine"]) for t in state["tasks"]] == [("Define sources and waves of growth", True)]
    assert state["my_task_count"] == 1 and insights.state()["my_task_count"] == 0
    assert state["progress"] == {"released": 0, "total": 8}
    assert state["next"] == "Next: the Strategy owner writes and releases Sources of growth."
    assert len(state["biases"]) == 16 and state["biases"][0] == "Availability Heuristic"


def test_releasing_a_step_unlocks_its_dependants_and_gives_their_owners_a_task(people):
    ipst, insights, _ = people
    assert ipst.post(ipst.s("steps/sog/release"), json={}).status_code == 422  # nothing written yet
    ipst.put(ipst.s("steps/sog/text"), json={"text": "Grow class B."})
    response = ipst.post(ipst.s("steps/sog/release"), json={})
    assert response.json()["unlocks"] == [{"key": "gaps", "name": "Behavior gaps", "owner": "insights",
                                           "owner_label": "Insights lead"}]
    assert insights.step("gaps")["status"] == "ready"
    assert [t["title"] for t in insights.state()["tasks"] if t["mine"]] == ["Run: Behavior gaps ready for 5 Whys"]
    assert ipst.post(ipst.s("steps/sog/release"), json={}).status_code == 409  # nothing new to release


def test_releasing_upstream_again_marks_released_dependants_stale_and_says_why(people):
    ipst, insights, _ = people
    pilot_until(ipst, insights, "gaps")
    release_sog(ipst, "Grow class B in Segment A and Segment B.")
    gaps = insights.step("gaps")
    assert gaps["status"] == "stale" and gaps["stale_because"] == [{"key": "sog", "name": "Sources of growth"}]
    assert any(t["title"] == "Re-check: Behavior gaps ready for 5 Whys" for t in insights.state()["tasks"])
    assert ipst.post(ipst.s("steps/gaps/recheck")).status_code == 403
    assert insights.post(insights.s("steps/gaps/recheck")).status_code == 201
    assert insights.step("gaps")["status"] == "at_gate"
    approve_gaps(insights, "drafted")
    assert insights.step("gaps")["status"] == "released"


# --- agent steps, pre-flight and evidence (§13 items 4, 8, 9) -----------------------------------------


def test_missing_input_blocks_the_run_and_says_what_is_missing(people, invoker):
    ipst, insights, _ = people
    release_sog(ipst)
    pmr = insights.upload("findings.docx", evidence_type="transcript", study_id="S1")
    response = insights.post(insights.s("steps/gaps/run"), json={"evidence_ids": []})
    assert response.status_code == 422
    assert response.json()["detail"]["missing"] == ["Tick at least one SoG evidence file for the agent to use"]
    check = insights.post(insights.s("steps/gaps/preflight"), json={"evidence_ids": [pmr]}).json()
    assert not check["ok"] and "is PMR, which the Behavior Gap Agent does not use" in check["missing"][0]
    assert invoker.calls == []


def test_nothing_is_pre_ticked_and_the_agent_gets_only_ticked_evidence(people, invoker):
    ipst, insights, _ = people
    release_sog(ipst, "Grow initiation of class B.")
    insights.upload("market_map.png", label="market_map")
    sog_file, _ = run_gaps(insights)
    [payload] = invoker.sent_to("behavior_gap")
    assert [f["s3_uri"].rsplit("/", 1)[1] for f in payload["input"]["files"]] == ["sog_table.xlsx"]
    assert "Grow initiation of class B." in payload["input"]["user_request"]  # reads the released Sources of growth


def test_agent_steps_stop_at_the_gate(people):
    ipst, insights, _ = people
    release_sog(ipst)
    run_gaps(insights)
    gaps = insights.step("gaps")
    assert gaps["status"] == "at_gate" and gaps["review_status"] == "done"
    assert [t["title"] for t in insights.state()["tasks"] if t["mine"]] == ["Decide: Behavior gaps ready for 5 Whys"]
    assert insights.step("whys")["status"] == "waiting"  # nothing auto-approves


def test_later_phase_steps_accept_no_action(people):
    ipst, insights, functional = people
    assert insights.put(insights.s("steps/lsa/text"), json={"text": "x"}).status_code == 409
    assert ipst.post(ipst.s("steps/mob/run"), json={"evidence_ids": []}).status_code == 409
    assert functional.post(functional.s("steps/pfs/decision"), json={"decision": "approve", "gate_id": "x"}).status_code == 409


# --- gates (§13 items 5, 6) ---------------------------------------------------------------------------


def test_gate_options_are_never_pre_selected(people):
    ipst, insights, _ = people
    release_sog(ipst)
    run_gaps(insights)
    response = insights.decide("gaps", decision="approve")
    assert response.status_code == 422
    assert response.json()["detail"]["missing"] == ["Choose the wording for gap G1: as drafted or one of its 1 suggested rewrites"]
    approve_gaps(insights, "alternative_1")
    assert insights.step("gaps")["release"]["content"]["gaps"][0]["statement"] == REWRITE


def test_request_changes_needs_a_rationale_and_returns_the_step_to_its_owner(people):
    ipst, insights, _ = people
    release_sog(ipst)
    run_gaps(insights)
    assert insights.decide("gaps", decision="request_changes").status_code == 422
    assert insights.decide("gaps", decision="request_changes", rationale="Segment A is too broad.").status_code == 201
    gaps = insights.step("gaps")
    assert gaps["status"] == "in_progress" and gaps["decision"]["rationale"] == "Segment A is too broad."
    assert [t["title"] for t in insights.state()["tasks"] if t["mine"]] == ["Run: Behavior gaps ready for 5 Whys"]


def test_a_draft_is_decided_once(people):
    ipst, insights, _ = people
    release_sog(ipst)
    run_gaps(insights)
    gate_id = insights.step("gaps")["gate_id"]
    body = {"decision": "request_changes", "rationale": "x", "gate_id": gate_id}
    assert insights.post(insights.s("steps/gaps/decision"), json=body).status_code == 201
    assert insights.post(insights.s("steps/gaps/decision"), json=body).status_code == 409


def test_every_gate_decision_is_in_the_decision_log(people):
    ipst, insights, _ = people
    pilot_until(ipst, insights, "whys")
    ipst.decide("branch", decision="select", branch_id="B2", bias="Loss Aversion", rationale="Strongest evidence.")
    log = ipst.get(ipst.s("decisions")).json()["decisions"]
    assert [(d["step"], d["decision"], d["role_label"]) for d in log] == [
        ("branch", "select", "Strategy owner"), ("gaps", "approve", "Insights lead")]
    assert log[0]["rationale"] == "Strongest evidence." and log[0]["details"]["suggested_bias"] == "Loss Aversion"


# --- 5 Whys and the branch and bias gate (spec §6.7, AC-16) -------------------------------------------


def test_5_whys_waits_for_released_gaps_and_uses_the_approved_wording(people, invoker):
    ipst, insights, _ = people
    release_sog(ipst)
    assert insights.post(insights.s("steps/whys/run"), json={"evidence_ids": []}).status_code == 409
    run_gaps(insights)
    approve_gaps(insights, "alternative_1")
    run_whys(insights)
    [payload] = invoker.sent_to("five_whys")
    assert payload["gap"]["gap_statement"] == REWRITE
    whys = insights.step("whys")
    assert whys["status"] == "in_progress"
    assert [t["title"] for t in insights.state()["tasks"] if t["mine"]] == ["Release: Causal branches (5 Whys)"]
    assert ipst.post(ipst.s("steps/whys/release"), json={"revision_id": whys["latest_draft_id"]}).status_code == 403
    assert insights.post(insights.s("steps/whys/release"), json={"revision_id": str(uuid.uuid4())}).status_code == 409
    release_whys(insights)
    assert [t["title"] for t in ipst.state()["tasks"] if t["mine"]] == ["Decide: Choose branch and bias"]


def test_the_branch_gate_needs_one_branch_one_approved_bias_and_a_rationale(people, invoker):
    ipst, insights, _ = people
    pilot_until(ipst, insights, "whys")
    response = ipst.decide("branch", decision="select")
    assert response.json()["detail"]["missing"] == ["Choose one branch", "Choose one bias", "A rationale is required"]
    assert ipst.decide("branch", decision="select", branch_id="B1", bias="NON_MAPPING", rationale="r").status_code == 422
    assert ipst.decide("branch", decision="select", branch_id="B1", bias="Confirmation Bias", rationale="r").status_code == 422
    assert insights.decide("branch", decision="select", branch_id="B1", bias="Loss Aversion", rationale="r").status_code == 403
    calls = list(invoker.calls)
    assert ipst.decide("branch", decision="select", branch_id="B1", bias="loss aversion", rationale="r").status_code == 201
    state = ipst.state()
    branch = next(s for s in state["steps"] if s["key"] == "branch")
    assert branch["status"] == "released" and branch["release"]["content"]["bias"] == "Loss Aversion"
    assert state["next"].startswith("The pilot path is complete")
    assert invoker.calls == calls  # nothing downstream is called (R-FL-6)


# --- reviewers, claims and the conversation (§13 items 7, 10) -----------------------------------------


def test_reviewers_open_the_draft_but_not_the_conversation(people):
    ipst, insights, _ = people
    release_sog(ipst)
    _, started = run_gaps(insights)
    session_id = started["session"]["session_id"]
    draft_id = insights.step("gaps")["latest_draft_id"]
    draft = ipst.get(ipst.s(f"drafts/{draft_id}")).json()
    assert "input" not in draft and "user_request" not in str(draft) and draft["released"] is False
    assert ipst.get(ipst.s(f"sessions/{session_id}")).status_code == 403
    assert insights.get(insights.s(f"sessions/{session_id}")).status_code == 200
    job_id = started["job"]["job_id"]
    assert ipst.get(ipst.s(f"jobs/{job_id}/progress")).status_code == 403
    assert insights.get(insights.s(f"jobs/{job_id}/progress")).json()["phase"] == "Draft ready"


def test_every_member_sees_each_run_its_status_review_and_release_but_not_its_messages(people):
    ipst, insights, _ = people
    release_sog(ipst)
    sog_file, started = run_gaps(insights)
    session = started["session"]["session_id"]
    insights.post(insights.s(f"sessions/{session}/turns"), json={"evidence_ids": [sog_file], "message": "Split Segment A."})
    approve_gaps(insights)
    runs = ipst.get(ipst.s("steps/gaps/runs")).json()["runs"]
    assert [r["status"] for r in runs] == ["succeeded", "succeeded"]
    newest, first = runs
    assert newest["latest"] and newest["released"] and newest["decision"] == "approve"
    assert not first["latest"] and not first["released"] and first["decision"] is None
    assert newest["parent_revision_id"] == first["revision_id"]
    assert newest["started_by"] == "Insights lead (demo)" and newest["agent_name"] == "Behavior Gap"
    assert newest["review"]["status"] == "done" and newest["review"]["flags"] == 2
    assert "Split Segment A." not in str(runs)  # the conversation stays with its author (rule 6)
    assert ipst.get(ipst.s("steps/whys/runs")).json()["runs"] == []
    assert ipst.get(ipst.s("steps/sog/runs")).status_code == 409


def test_every_claim_has_a_source_or_an_ai_inferred_label(people):
    ipst, insights, _ = people
    pilot_until(ipst, insights, "whys")
    gaps = insights.get(insights.s(f"drafts/{insights.step('gaps')['latest_draft_id']}")).json()
    tree = insights.get(insights.s(f"drafts/{insights.step('whys')['latest_draft_id']}")).json()
    assert [c["basis"] for c in gaps["claims"]] == ["ai_inferred"]  # the fake gap cites no source
    assert {c["basis"] for c in tree["claims"]} == {"sourced"} and all(c["refs"] for c in tree["claims"])
    assert tree["sources"][0]["id"] == "S1" and tree["sources"][0]["filename"] == "findings.docx"


def test_a_follow_up_turn_refines_the_latest_draft(people, invoker):
    ipst, insights, _ = people
    release_sog(ipst)
    sog_file, started = run_gaps(insights)
    session = started["session"]["session_id"]
    assert insights.post(insights.s(f"sessions/{session}/turns"), json={"evidence_ids": [sog_file]}).status_code == 422
    assert insights.post(insights.s(f"sessions/{session}/turns"),
                         json={"evidence_ids": [sog_file], "message": "Split Segment A."}).status_code == 202
    first, second = invoker.sent_to("behavior_gap")
    assert first["input"]["mode"] == "write" and second["input"]["mode"] == "refine"
    assert second["input"]["existing_gaps"] == [STATEMENT] and "Split Segment A." in second["input"]["user_request"]
    turns = insights.get(insights.s(f"sessions/{session}")).json()["turns"]
    assert [t["message"] for t in turns] == ["", "Split Segment A."]


# --- Red Team (AC-14; §13 item 11) ---------------------------------------------------------------------


def test_red_team_reviews_each_draft_without_blocking_it(people, invoker):
    ipst, insights, _ = people
    pilot_until(ipst, insights, "whys")
    reviewed = [p["input"]["step"] for p in invoker.sent_to("red_team")]
    assert reviewed == ["gaps", "whys"]
    gaps_payload = invoker.sent_to("red_team")[0]["input"]
    assert gaps_payload["upstream"] == {"sog": "Grow initiation of class B in Segment A."}
    assert "user_request" not in str(gaps_payload)  # it reads the draft, never the conversation (RT-3)
    review = insights.get(insights.s(f"drafts/{insights.step('gaps')['latest_draft_id']}")).json()["review"]
    assert review["status"] == "done"
    flags = review["result"]["flags"]
    # The fake gap cites no source and its SoG handoff lacks cluster size.
    assert [(f["check"], f["basis"]) for f in flags] == [("unsupported_claim", "strategy flow spec §8.1"),
                                                         ("rule_risk", "BG-9")]
    assert "author" not in str(flags).lower()


def test_a_failed_review_never_blocks_the_gate(client):
    with TestClient(create_app(make_services(FakeInvoker(rt_error="unreachable")), connect=False)) as c:
        space = As(c, IPST).post("spaces", json={"name": "S", "brand": "B"}).json()["space_id"]
        ipst, insights = As(c, IPST, space), As(c, INSIGHTS, space)
        release_sog(ipst)
        run_gaps(insights)
        assert insights.step("gaps")["review_status"] == "failed"
        assert insights.decide("gaps", decision="approve").status_code == 201  # no alternatives to choose here


# --- spaces --------------------------------------------------------------------------------------------


def test_spaces_do_not_leak_into_each_other(client, people):
    ipst, insights, _ = people
    release_sog(ipst)
    run_gaps(insights)
    other = As(client, IPST).post("spaces", json={"name": "Other", "brand": "Brand Y"}).json()["space_id"]
    draft_id = insights.step("gaps")["latest_draft_id"]
    assert As(client, IPST, other).get(f"spaces/{other}/drafts/{draft_id}").status_code == 404
    assert [s["name"] for s in As(client, FUNCTIONAL).get("spaces").json()["spaces"]] == ["Other", "Brand X 2027"]


# --- sample evidence (backend/src/backend/samples.py) -------------------------------------------------------------


def test_a_sample_is_added_ready_parsed_and_usable_for_a_run(people):
    ipst, insights, _ = people
    samples = {s["sample_id"]: s for s in insights.get("samples").json()["samples"]}
    assert {"sog_opportunities", "market_map", "hcp_interviews", "pmr_interviews"} <= set(samples)
    assert samples["market_map"]["label"] == "market_map"
    assert samples["pmr_interviews"]["kind"] == "pmr" and samples["sog_opportunities"]["kind"] == "sog"
    texts = {t["sample_id"]: t for t in insights.get("samples").json()["texts"]}
    assert {t["step"] for t in texts.values()} == {"sog"}
    assert "Wave 1" in texts["sog_full"]["text"] and "1,200 patients" in texts["sog_full"]["text"]
    assert not re.search(r"\d[\d,]* patients", texts["sog_no_sizing"]["text"])  # the variant has no sizing

    response = insights.post(insights.s("files/samples/sog_opportunities"))
    assert response.status_code == 201, response.text
    record = response.json()
    assert record["status"] == "ready" and record["label"] == "sog_table" and record["evidence_type"] is None
    parsed = insights.get(insights.s(f"files/{record['file_id']}/parsed")).json()
    assert parsed["pages"][0]["locator"] == "para 1" and parsed["extraction"]["engines"] == ["sample"]

    # Adding it again returns the same file rather than a duplicate.
    assert insights.post(insights.s("files/samples/sog_opportunities")).json()["file_id"] == record["file_id"]
    assert len(insights.get(insights.s("files")).json()["files"]) == 1

    pmr = insights.post(insights.s("files/samples/pmr_interviews")).json()
    assert pmr["evidence_type"] == "transcript" and pmr["study_id"] == "S2"
    assert insights.post(insights.s("files/samples/nope")).status_code == 404

    release_sog(ipst)
    response = insights.post(insights.s("steps/gaps/run"), json={"evidence_ids": [record["file_id"]]})
    assert response.status_code == 202, response.text
