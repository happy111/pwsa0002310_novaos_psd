"""Ankit's UI contract on our Workflow API, through wf1_adapter (docs/wf1-frontend-adapter.md). The adapter
talks to a real Workflow API app in process; the agents are faked."""

import base64
import hashlib
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.unit.test_flow_api import (DOCS, INSIGHTS, IPST, REWRITE, As, FakeInvoker, approve_gaps, make_services,
                                      release_sog)
from backend.wf1_adapter import mapping
from backend.wf1_adapter.app import create_app as create_adapter
from backend.wf1_adapter.config import Settings
from backend.app import create_app

UI = Path(__file__).resolve().parents[1] / "fixtures" / "wf1"


@pytest.fixture
def backend():
    app = create_app(make_services(FakeInvoker(gap_overrides={"alternatives": [REWRITE]})), connect=False)
    with TestClient(app) as c:
        yield c


def adapter_for(backend: TestClient, **settings) -> TestClient:
    s = Settings(api_url="http://backend", ui_root=UI, turn_wait_seconds=5, poll_seconds=0.01)
    s = Settings(**{**s.__dict__, **settings})
    return TestClient(create_adapter(s, transport=httpx.ASGITransport(app=backend.app)))


@pytest.fixture
def ui(backend):
    with adapter_for(backend) as c:
        yield c


@pytest.fixture
def space(backend) -> str:
    return As(backend, IPST).post("spaces", json={"name": "Brand X 2027", "brand": "Brand X"}).json()["space_id"]


class Role:
    """Their UI's calls as one role: `X-Demo-User` is the role itself."""

    def __init__(self, client: TestClient, role: str) -> None:
        self.c, self.h = client, {"X-Demo-User": role}

    def get(self, path, **kw):
        return self.c.get(path, headers=self.h, **kw)

    def post(self, path, **kw):
        return self.c.post(path, headers=self.h, **kw)

    def put(self, path, **kw):
        return self.c.put(path, headers=self.h, **kw)

    def state(self) -> dict:
        r = self.get("/api/state")
        assert r.status_code == 200, r.text
        return r.json()


def b64(name: str) -> str:
    return base64.b64encode((DOCS / name).read_bytes()).decode()


def draft_gaps(ui: TestClient) -> tuple[Role, str]:
    insights = Role(ui, "insights")
    assert insights.post("/api/library", json={"filename": "sog_table.xlsx", "content_base64": b64("sog_table.xlsx")}).status_code == 200
    sid = insights.post("/api/agents/behavior_gap/sessions", json={}).json()["id"]
    r = insights.post(f"/api/sessions/{sid}/turns", json={"text": "Draft the gaps", "inputs": {"evidence_ids": ["library:all"]},
                                                          "progress_token": "tok-bg"})
    assert r.status_code == 200, r.text
    return insights, sid


# --- the page --------------------------------------------------------------------------------------


def test_the_page_loads_the_pilot_script_before_live_js(ui):
    html = ui.get("/").text
    assert html.index("wf1/pilot.js") < html.index('src="live.js"')
    assert "wf1/pilot.css" in html
    assert ui.get("/wf1/pilot.js").status_code == 200
    assert ui.get("/live.js").text.startswith("window.LIVE")


def test_a_space_created_later_is_picked_up_without_a_restart(backend, space):
    with adapter_for(backend, space_refresh_seconds=0) as ui:
        assert Role(ui, "insights").state()["pilot"]["space"]["space_id"] == space
        newer = As(backend, IPST).post("spaces", json={"name": "Brand Y 2027", "brand": "Brand Y"}).json()["space_id"]
        assert Role(ui, "insights").state()["pilot"]["space"]["space_id"] == newer


def test_without_a_space_the_state_says_to_create_one(ui):
    r = Role(ui, "ipst").get("/api/state")
    assert r.status_code == 409
    assert "Create one in the PSD UI" in r.json()["detail"]


def test_an_unknown_role_is_refused_by_our_api(ui, space):
    assert Role(ui, "someone").get("/api/state").status_code == 401


# --- state -----------------------------------------------------------------------------------------


def test_the_empty_state_keeps_their_keys_and_takes_our_status(ui, space):
    st = Role(ui, "ipst").state()
    steps = st["thread"]["steps"]
    assert steps["lsa"]["status"] == steps["amb"]["status"] == "released"
    assert steps["sog"]["status"] == "ready" and steps["sog"]["waiting_on"] == []
    assert steps["gaps"]["status"] == "waiting"
    assert steps["gaps"]["waiting_on"] == [steps["sog"]["label"]]
    assert st["workspace"]["gaps"]["status"] == "none" and st["runs"]["behavior_gap"] is None
    assert st["library"]["files"] is None and st["sources"] == []
    assert len(st["taxonomy"]["items"]) == 16
    assert {t["step"] for t in st["thread"]["tasks"]} == {"sog"}
    assert st["thread"]["tasks"][0]["screen"] == "c4"


def test_writing_and_releasing_sog_goes_to_our_step(ui, space):
    ipst = Role(ui, "ipst")
    assert ipst.put("/api/blocks/text:sog", json={"value": "Grow class B in Segment A."}).status_code == 200
    r = ipst.post("/api/blocks/sog/release", json={"rationale": "ok"})
    assert r.status_code == 200, r.text
    assert any("gaps" in u.lower() for u in r.json()["unblocked"])
    st = ipst.state()
    sog = next(b for b in st["thread"]["blocks"] if b["id"] == "sog")
    assert sog["text"] == "Grow class B in Segment A." and sog["release"]["released"] is True
    assert st["workspace"]["human"]["sog"]["released"] is True


def test_start_over_opens_a_new_space_at_sog_for_everyone_and_keeps_the_old_run(ui, backend, space):
    ipst, insights = Role(ui, "ipst"), Role(ui, "insights")
    ipst.put("/api/blocks/text:sog", json={"value": "Grow class B in Segment A."})
    ipst.post("/api/blocks/sog/release", json={"rationale": "ok"})
    assert insights.state()["pilot"]["space"]["space_id"] == space  # now cached for the refresh interval
    assert ipst.state()["reset_role"] == "ipst"
    assert insights.post("/api/reset").status_code == 403  # only the Strategy owner creates a space

    r = ipst.post("/api/reset")
    assert r.status_code == 200, r.text
    new = r.json()["space"]
    assert new["brand"] == "Brand X" and new["space_id"] != space
    st = insights.state()
    assert st["pilot"]["space"]["space_id"] == new["space_id"]
    assert st["thread"]["steps"]["sog"]["status"] == "ready" and st["thread"]["steps"]["lsa"]["status"] == "released"
    old = As(backend, IPST).get(f"spaces/{space}/state").json()
    assert next(s for s in old["steps"] if s["key"] == "sog")["status"] == "released"


def test_the_strategy_owner_creates_a_space_for_a_new_brand_and_everyone_moves_to_it(ui, space):
    ipst, insights = Role(ui, "ipst"), Role(ui, "insights")
    assert insights.state()["pilot"]["space"]["space_id"] == space  # now cached for the refresh interval
    assert insights.post("/api/wf1/spaces", json={"name": "Brand Y pilot", "brand": "Brand Y"}).status_code == 403
    assert ipst.post("/api/wf1/spaces", json={"name": " ", "brand": "Brand Y"}).status_code == 422

    r = ipst.post("/api/wf1/spaces", json={"name": "Brand Y pilot", "brand": "Brand Y"})
    assert r.status_code == 200, r.text
    new = r.json()["space"]
    assert new["brand"] == "Brand Y" and new["space_id"] != space
    assert insights.state()["pilot"]["space"]["space_id"] == new["space_id"]


def test_the_space_menu_lists_every_space_and_the_strategy_owner_opens_an_older_one(ui, space):
    ipst, insights = Role(ui, "ipst"), Role(ui, "insights")
    new = ipst.post("/api/wf1/spaces", json={"name": "Brand Y pilot", "brand": "Brand Y"}).json()["space"]["space_id"]
    listed = insights.get("/api/wf1/spaces").json()
    assert [s["space_id"] for s in listed["spaces"]] == [new, space] and listed["current"] == new

    assert insights.post(f"/api/wf1/spaces/{space}/open").status_code == 403
    assert ipst.post("/api/wf1/spaces/no-such-space/open").status_code == 404
    assert ipst.post(f"/api/wf1/spaces/{space}/open").status_code == 200
    assert insights.state()["pilot"]["space"]["space_id"] == space  # the whole team moves
    assert insights.get("/api/wf1/spaces").json()["current"] == space

    newer = ipst.post("/api/wf1/spaces", json={"name": "Brand Z pilot", "brand": "Brand Z"}).json()["space"]["space_id"]
    assert insights.state()["pilot"]["space"]["space_id"] == newer


def test_sources_can_never_be_removed_even_by_the_reset_role(ui, space):
    ipst = Role(ui, "ipst")
    ipst.post("/api/library", json={"filename": "sog_table.xlsx", "content_base64": b64("sog_table.xlsx"),
                                    "tags": {"label": "sog_table"}})
    assert [s["can_remove"] for s in ipst.state()["sources"]] == [False]


def test_blocks_we_do_not_have_are_switched_off(ui, space):
    r = Role(ui, "ipst").put("/api/blocks/brutal_truths", json={"value": []})
    assert r.status_code == 409 and "not part of the PSD pilot" in r.json()["detail"]


# --- Behavior Gap ----------------------------------------------------------------------------------


def test_a_behavior_gap_turn_runs_our_step_and_shows_the_draft_at_the_gate(ui, backend, space):
    release_sog(As(backend, IPST, space))
    insights, sid = draft_gaps(ui)

    progress = insights.get("/api/turns/tok-bg/progress").json()
    assert progress["state"] == "done" and progress["steps"][0]["label"]

    st = insights.state()
    run = st["runs"]["behavior_gap"]
    assert run["gate"]["status"] == "pending" and run["gate"]["kind"] == "sme_review"
    assert run["session_id"] == sid
    gap = run["output"]["gaps"][0]
    assert gap["n"] == 1 and gap["alternatives"] == [REWRITE]
    assert st["workspace"]["gaps"]["status"] == "pending"
    assert st["thread"]["steps"]["gaps"]["gate"]["id"] == run["gate"]["id"]

    sessions = insights.get("/api/agents/behavior_gap/sessions").json()
    assert sessions[0]["id"] == sid
    assert [m["role"] for m in sessions[0]["messages"]] == ["user", "assistant"]
    assert sessions[0]["messages"][1]["run"]["id"] == run["id"]
    assert insights.get(f"/api/runs/{run['id']}").json()["output"]["gaps"][0]["gap_id"] == gap["gap_id"]


def test_the_gaps_review_shows_on_their_red_team_handoff(ui, backend, space):
    release_sog(As(backend, IPST, space))
    insights, _ = draft_gaps(ui)
    st = insights.state()

    run = st["runs"]["red_team_by_scope"]["sog_di"]
    flags = run["output"]["flags"]
    # The fake gap cites no source and its SoG handoff lacks cluster size (BG-9). Both are checks in code; a
    # rule_risk flag shows as AI judgment all the same, since the review does not record which made it.
    assert [(f["type"], f["source"]) for f in flags] == [("Unsupported claim", "engine"), ("Rule risk", "model")]
    assert {f["severity"] for f in flags} == {"fix"}  # advisory: never their blocking "critical" (RT-1)
    assert all(f["checkpoint"] == "sog_di" and f["go"] == "c4" and "key" not in f for f in flags)
    assert flags[1]["fix"].startswith("Medium · ") and flags[1]["fix"].endswith("Basis: BG-9") and flags[0]["message"].startswith("G1")
    assert run["output"]["checkpoints"] == [{"key": "sog_di", "label": "Behavior gaps review", "status": "flag"}]
    assert "checks pass" in run["output"]["verdict"]

    checks = {c["key"]: c for c in st["red_team_checks"]}
    assert checks["sog_di"]["name"] == "Behavior gaps review" and checks["di_bt"]["name"] == "5 Whys review"
    assert [e["status"] for e in st["thread"]["edges"] if e["checkpoint"] == "sog_di"] == ["flag"]
    # No whole-thread check, and no 5 Whys draft yet.
    assert st["runs"]["red_team_by_scope"]["di_bt"] is None and st["runs"]["red_team_by_scope"]["end_to_end"] is None
    assert st["readiness"]["status"] == "none"


def test_every_run_is_listed_for_any_role_and_opens_with_its_red_team_review(ui, backend, space):
    release_sog(As(backend, IPST, space))
    insights, _ = draft_gaps(ui)
    sid = insights.post("/api/agents/behavior_gap/sessions", json={}).json()["id"]
    insights.post(f"/api/sessions/{sid}/turns", json={"text": "Draft again", "inputs": {"evidence_ids": ["library:all"]}})

    rows = Role(ui, "functional").get("/api/wf1/runs?step=gaps").json()["runs"]  # a reader sees them too
    assert [(r["status"], r["latest"]) for r in rows] == [("succeeded", True), ("succeeded", False)]
    assert rows[0]["created_at"] >= rows[1]["created_at"] and rows[0]["started_by"]
    assert rows[1]["red_team"]["status"] == "done" and rows[1]["red_team"]["flags"] == 2

    detail = Role(ui, "functional").get(f"/api/wf1/runs/{rows[1]['run_id']}").json()
    assert detail["run"]["id"] == rows[1]["run_id"] and detail["run"]["output"]["gaps"][0]["n"] == 1
    assert detail["red_team"]["output"]["checkpoints"][0]["key"] == "sog_di"
    assert insights.get("/api/wf1/runs?step=whys").json()["runs"] == []
    assert insights.get("/api/wf1/runs?step=brutal_truths").status_code == 409


def test_red_team_has_no_conversations_to_list(ui, space):
    # An error here makes their g1 ask again on every render.
    r = Role(ui, "insights").get("/api/agents/red_team/sessions")
    assert r.status_code == 200 and r.json() == []


def test_a_failed_review_says_so_on_its_handoff():
    app = create_app(make_services(FakeInvoker(rt_error="unreachable")), connect=False)
    with TestClient(app) as backend, adapter_for(backend) as ui:
        space = As(backend, IPST).post("spaces", json={"name": "S", "brand": "B"}).json()["space_id"]
        release_sog(As(backend, IPST, space))
        insights, _ = draft_gaps(ui)
        st = insights.state()
    assert st["runs"]["red_team_by_scope"]["sog_di"] is None
    assert {c["key"]: c["name"] for c in st["red_team_checks"]}["sog_di"] == \
        "Behavior gaps review · the review failed; run the step again"


def test_approving_gaps_with_rewrites_needs_the_wording_choice_our_gate_asks_for(ui, backend, space):
    release_sog(As(backend, IPST, space))
    insights, _ = draft_gaps(ui)
    gate = insights.state()["runs"]["behavior_gap"]["gate"]["id"]
    r = insights.post(f"/api/gates/{gate}/decision", json={"action": "approve", "rationale": "Good", "apply_rewrites": True})
    assert r.status_code == 422
    assert "Choose the wording for gap G1" in r.json()["detail"]


def test_approving_with_the_wording_panels_choices_releases_that_wording(ui, backend, space):
    release_sog(As(backend, IPST, space))
    insights, _ = draft_gaps(ui)
    run = insights.state()["runs"]["behavior_gap"]
    gap = run["output"]["gaps"][0]
    r = insights.post(f"/api/gates/{run['gate']['id']}/decision",
                      json={"action": "approve", "rationale": "Good", "choices": {gap["gap_id"]: "alternative_1"}})
    assert r.status_code == 200, r.text
    st = insights.state()
    assert st["workspace"]["gaps"]["status"] == "approved"
    assert st["workspace"]["gaps"]["gaps"][0]["statement"] == REWRITE


def test_requesting_changes_marks_the_run_rejected(ui, backend, space):
    release_sog(As(backend, IPST, space))
    insights, _ = draft_gaps(ui)
    gate = insights.state()["runs"]["behavior_gap"]["gate"]["id"]
    r = insights.post(f"/api/gates/{gate}/decision", json={"action": "reject", "rationale": "Sharpen G1"})
    assert r.status_code == 200, r.text
    st = insights.state()
    assert st["runs"]["behavior_gap"]["gate"]["status"] == "rejected"
    # The log reads in words: their decGate shortens it to "Behavior gaps · review".
    assert st["decisions"][0]["decision"] == "Changes requested"
    assert st["decisions"][0]["gate"] == "Behavior gaps · SME review"


def test_redrafting_after_changes_revises_the_reviewed_draft_in_its_own_conversation(ui, backend, space):
    # pilot.js sends "Redraft with Behavior Gap" from the page; their lv_redraft may have left a new, empty one.
    release_sog(As(backend, IPST, space))
    insights, _ = draft_gaps(ui)
    first = insights.state()["runs"]["behavior_gap"]
    insights.post(f"/api/gates/{first['gate']['id']}/decision", json={"action": "reject", "rationale": "Sharpen G1"})
    fresh = insights.post("/api/agents/behavior_gap/sessions", json={}).json()["id"]
    r = insights.post(f"/api/sessions/{fresh}/turns", json={"text": "Revise the behavior gaps. Reviewer comment: Sharpen G1"})
    assert r.status_code == 200, r.text
    run = insights.state()["runs"]["behavior_gap"]
    assert run["id"] != first["id"] and run["gate"]["status"] == "pending"
    sessions = As(backend, INSIGHTS, space).get(As(backend, INSIGHTS, space).s("steps/gaps/sessions")).json()["sessions"]
    assert len(sessions) == 1
    turns = As(backend, INSIGHTS, space).get(As(backend, INSIGHTS, space).s(f"sessions/{sessions[0]['session_id']}")).json()["turns"]
    assert [t["message"] for t in turns][-1] == "Revise the behavior gaps. Reviewer comment: Sharpen G1"
    assert turns[-1]["evidence_ids"] == turns[0]["evidence_ids"]


def test_approved_gaps_show_the_chosen_wording(ui, backend, space):
    release_sog(As(backend, IPST, space))
    draft_gaps(ui)
    approve_gaps(As(backend, INSIGHTS, space))
    st = Role(ui, "functional").state()
    assert st["workspace"]["gaps"]["status"] == "approved"
    assert st["workspace"]["gaps"]["gaps"][0]["statement"] == REWRITE
    assert st["runs"]["behavior_gap"]["gate"]["status"] == "approved"
    assert st["runs"]["behavior_gap"]["session_id"] is None  # not the viewer's conversation


# --- 5 Whys and the branch ---------------------------------------------------------------------------


def to_whys(ui, backend, space) -> tuple[Role, str]:
    release_sog(As(backend, IPST, space))
    draft_gaps(ui)
    approve_gaps(As(backend, INSIGHTS, space))
    pmr = As(backend, INSIGHTS, space).upload("findings.docx", evidence_type="transcript", study_id="S1")
    return Role(ui, "insights"), pmr


def test_a_review_stays_current_once_its_draft_is_approved(ui, backend, space):
    # Their page hides a review's flags as outdated when anything in the step is newer than the review.
    insights, _ = to_whys(ui, backend, space)
    st = insights.state()
    assert st["runs"]["red_team_by_scope"]["sog_di"]["created_at"] >= st["thread"]["steps"]["gaps"]["released_at"]


def test_their_build_button_asks_why_the_released_gap_happens(ui, backend, space):
    insights, pmr = to_whys(ui, backend, space)
    sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
    r = insights.post(f"/api/sessions/{sid}/turns", json={"text": "Build 5 Whys for gap 1.", "inputs": {"gap_n": 1, "source_ids": [pmr]}})
    assert r.status_code == 200, r.text
    ours = As(backend, INSIGHTS, space).get(f"spaces/{space}/steps/whys/sessions").json()["sessions"][0]["session_id"]
    turn = As(backend, INSIGHTS, space).get(f"spaces/{space}/sessions/{ours}").json()["turns"][0]
    assert turn["params"]["why_question"] == f"Why does this behavior happen: {REWRITE.rstrip('.')}?"


def test_a_5_whys_attachment_unticked_in_inputs_stays_out_of_the_run(ui, backend, space):
    insights, pmr = to_whys(ui, backend, space)
    sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
    att = insights.post(f"/api/sessions/{sid}/attachments",
                        json={"filename": "PMR_Transcript_S2_x.docx", "content_base64": b64("findings.docx")}).json()["id"]
    r = insights.post(f"/api/sessions/{sid}/turns", json={"text": "Build 5 Whys for gap 1.", "inputs": {"gap_n": 1, "source_ids": [pmr]}})
    assert r.status_code == 200, r.text
    ours = As(backend, INSIGHTS, space).get(f"spaces/{space}/steps/whys/sessions").json()["sessions"][0]["session_id"]
    turn = As(backend, INSIGHTS, space).get(f"spaces/{space}/sessions/{ours}").json()["turns"][0]
    assert turn["evidence_ids"] == [pmr] and att not in turn["evidence_ids"]


def test_the_whole_pilot_path_through_their_contract(ui, backend, space):
    insights, pmr = to_whys(ui, backend, space)
    sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
    r = insights.post(f"/api/sessions/{sid}/turns", json={
        "text": "Why do they prescribe drug A?", "inputs": {"gap_n": 1, "source_ids": [pmr], "behavior_gap_run_id": "x"},
        "progress_token": "tok-fw"})
    assert r.status_code == 200, r.text

    run = insights.state()["runs"]["five_whys"]
    assert run["output"]["gap_n"] == 1 and run["output"]["gap"] == REWRITE
    assert run["output"]["source_ids"] == [pmr] and run["output"]["branches"]
    assert run["session_id"] == sid
    # R-FL-5: the branch gate waits until the Insights lead releases the tree; nothing releases it on its own.
    assert run["gate"]["status"] == "waiting" and run["gate"]["id"] is None
    assert As(backend, INSIGHTS, space).step("whys")["status"] != "released"

    # Until then 5 Whys runs again (R-FL-3, Q10), and only the latest tree can be released.
    r = insights.post(f"/api/sessions/{sid}/turns", json={"text": "Build 5 Whys for gap 1.", "inputs": {"gap_n": 1, "source_ids": [pmr]}})
    assert r.status_code == 200, r.text
    older, run = run, insights.state()["runs"]["five_whys"]
    assert run["id"] != older["id"]
    ipst = Role(ui, "ipst")
    assert ipst.post("/api/wf1/steps/whys/release", json={"run_id": run["id"]}).status_code == 403  # owner only
    assert insights.post("/api/wf1/steps/whys/release", json={"run_id": older["id"]}).status_code == 409
    assert insights.post("/api/wf1/steps/whys/release", json={"run_id": run["id"]}).status_code == 200
    whys = As(backend, INSIGHTS, space).step("whys")
    assert whys["status"] == "released" and whys["release"]["content"]["revision_id"] == run["id"]
    assert whys["release"]["by"]["user_id"] == INSIGHTS
    assert insights.state()["runs"]["five_whys"]["gate"]["status"] == "pending"

    run = ipst.state()["runs"]["five_whys"]
    assert run["gate"]["status"] == "pending"
    branch = run["output"]["branches"][0]["id"]
    biases = ipst.state()["taxonomy"]["items"]

    two = {"action": "select", "selection": branch, "biases": [biases[0]["name"], biases[1]["name"]], "rationale": "Fits"}
    r = ipst.post(f"/api/gates/{run['gate']['id']}/decision", json=two)
    assert r.status_code == 422 and "exactly one bias" in r.json()["detail"]

    one = two | {"biases": [biases[0]["name"]]}
    r = ipst.post(f"/api/gates/{run['gate']['id']}/decision", json=one)
    assert r.status_code == 200, r.text
    st = ipst.state()
    assert st["workspace"]["branch"] == st["workspace"]["branch"] | {"status": "selected", "branch": branch, "bias": biases[0]["name"]}
    assert st["runs"]["five_whys"]["gate"]["status"] == "selected"
    assert st["runs"]["five_whys"]["gate"]["decision"]["biases"] == [biases[0]["name"]]
    # The Runs panel marks the 5 Whys run the branch was chosen from, though the choice is on the branch step.
    rows = Role(ui, "functional").get("/api/wf1/runs?step=whys").json()["runs"]
    assert [(r["run_id"], r["decision"], r["released"]) for r in rows] == [(run["id"], "select", True), (older["id"], None, False)]


def test_a_stale_step_is_re_checked_without_running_its_agent_again(ui, backend, space):
    # Strategy flow spec §5: released --> stale when an earlier step is released again, stale --> at_gate on
    # re-check; R-FL-5: 5 Whys has no gate, so its owner releases the same tree again.
    insights, pmr = to_whys(ui, backend, space)
    sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
    insights.post(f"/api/sessions/{sid}/turns", json={"text": "Build 5 Whys for gap 1.", "inputs": {"gap_n": 1, "source_ids": [pmr]}})
    gaps_run, whys_run = (insights.state()["runs"][a]["id"] for a in ("behavior_gap", "five_whys"))
    assert insights.post("/api/wf1/steps/whys/release", json={"run_id": whys_run}).status_code == 200
    ipst = Role(ui, "ipst")
    run = ipst.state()["runs"]["five_whys"]
    pick = {"action": "select", "selection": run["output"]["branches"][0]["id"], "rationale": "Fits",
            "biases": [ipst.state()["taxonomy"]["items"][0]["name"]]}
    assert ipst.post(f"/api/gates/{run['gate']['id']}/decision", json=pick).status_code == 200
    assert insights.post("/api/wf1/steps/gaps/recheck").status_code == 409  # not stale yet

    release_sog(As(backend, IPST, space), "Grow initiation of class B in Segment A and Segment C.")
    gaps = insights.state()["thread"]["steps"]["gaps"]
    assert gaps["status"] == "stale" and gaps["stale_because"] == [insights.state()["thread"]["steps"]["sog"]["label"]]
    assert ipst.post("/api/wf1/steps/gaps/recheck").status_code == 403  # owner only (R-FL-4)

    assert insights.post("/api/wf1/steps/gaps/recheck").status_code == 200
    st = insights.state()
    assert st["thread"]["steps"]["gaps"]["status"] == "at_gate"
    assert st["thread"]["steps"]["gaps"]["gate"]["run_id"] == gaps_run  # the same draft, no new run
    assert st["runs"]["behavior_gap"]["id"] == gaps_run and st["runs"]["behavior_gap"]["gate"]["status"] == "pending"
    gap = st["workspace"]["gaps"]["gaps"][0]["gap_id"]
    r = insights.post(f"/api/gates/{st['thread']['steps']['gaps']['gate']['id']}/decision",
                      json={"action": "approve", "rationale": "Still holds", "choices": {gap: "alternative_1"}})
    assert r.status_code == 200, r.text

    assert insights.state()["thread"]["steps"]["whys"]["status"] == "stale"
    assert insights.post("/api/wf1/steps/whys/recheck").status_code == 200
    st = insights.state()
    assert st["thread"]["steps"]["whys"]["status"] == "released" and st["runs"]["five_whys"]["id"] == whys_run
    assert st["runs"]["behavior_gap"]["id"] == gaps_run

    assert st["thread"]["steps"]["branch"]["status"] == "stale"
    assert ipst.post("/api/wf1/steps/branch/recheck").status_code == 200
    st = ipst.state()
    assert st["thread"]["steps"]["branch"]["status"] == "at_gate" and st["runs"]["five_whys"]["gate"]["status"] == "pending"
    assert ipst.post(f"/api/gates/{st['runs']['five_whys']['gate']['id']}/decision", json=pick).status_code == 200


def test_a_library_file_picked_for_5_whys_says_where_to_tag_it(ui, backend, space):
    insights, _ = to_whys(ui, backend, space)
    sog = next(s["id"] for s in insights.state()["sources"] if not s["pmr"])
    sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
    r = insights.post(f"/api/sessions/{sid}/turns", json={"text": "Why do they prescribe drug A?",
                                                          "inputs": {"gap_n": 1, "source_ids": [sog]}})
    assert r.status_code == 422
    assert "SoG material, not PMR" in r.json()["detail"] and "PMR_Transcript_S2_" in r.json()["detail"]


def test_a_library_upload_named_pmr_is_tagged_and_5_whys_can_cite_it(ui, backend, space):
    insights, _ = to_whys(ui, backend, space)
    r = insights.post("/api/library", json={"filename": "PMR_Transcript_S9_findings.docx", "content_base64": b64("findings.docx")})
    assert r.status_code == 200, r.text
    files = As(backend, INSIGHTS, space).get(f"spaces/{space}/files").json()["files"]
    tagged = next(f for f in files if f["file_id"] == r.json()["id"])
    assert (tagged["evidence_type"], tagged["study_id"]) == ("transcript", "S9")
    title = next(s["title"] for s in insights.state()["sources"] if s["id"] == r.json()["id"])
    assert title == "PMR_Transcript_S9_findings.docx (PMR, Transcript, study S9)"


def test_5_whys_attachments_named_pmr_need_no_configured_tags(ui, backend, space):
    insights, _ = to_whys(ui, backend, space)
    sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
    r = insights.post(f"/api/sessions/{sid}/attachments",
                      json={"filename": "pmr-findings-S3-wave2.docx", "content_base64": b64("findings.docx")})
    assert r.status_code == 200, r.text
    files = As(backend, INSIGHTS, space).get(f"spaces/{space}/files").json()["files"]
    assert next((f["evidence_type"], f["study_id"]) for f in files if f["file_id"] == r.json()["id"]) == ("main_findings", "S3")


@pytest.mark.parametrize("name,form", [
    ("PMR_Transcript_S2_interviews.docx", {"evidence_type": "transcript", "study_id": "S2"}),
    ("pmr main findings 2024-07 wave.pdf", {"evidence_type": "main_findings", "study_id": "2024"}),
    ("PMR_Analyst_ST-1_recs.pptx", {"evidence_type": "analyst_recommendation", "study_id": "ST"}),
    ("PMR_AnalystRecommendation_S4_x.pdf", {"evidence_type": "analyst_recommendation", "study_id": "S4"}),
    ("pmr_interviews.docx", {"label": "research"}),  # no type and study: SoG material
    ("market_map.docx", {"label": "market_map"}),
    ("Brand X Market Map v2.pptx", {"label": "market_map"}),
    ("sog_opportunities.docx", {"label": "sog_table"}),
    ("Sources of Growth table.xlsx", {"label": "sog_table"}),
    ("opportunity_slides.pptx", {"label": "opportunity_slides"}),
    ("hcp_interviews (1).docx", {"label": "research"}),
    ("quality_report.pdf", {"label": "other"}),
    ("notes.docx", {"label": "other"}),
])
def test_tags_from_the_file_name(name, form):
    assert mapping.tags_from_name(name) == form


@pytest.mark.parametrize("tags,form", [
    ({"evidence_type": "transcript", "study_id": " S7 "}, {"evidence_type": "transcript", "study_id": "S7"}),
    ({"label": "market_map"}, {"label": "market_map"}),
    ({"evidence_type": "", "label": "other"}, {"label": "other"}),
    ({}, None), (None, None), ("pmr", None),
])
def test_tags_chosen_in_the_dialog(tags, form):
    assert mapping.tags_chosen(tags) == form


def test_the_tag_dialog_starts_from_the_file_name(ui):
    r = ui.get("/api/wf1/tags", params={"name": "PMR_Transcript_S2_interviews.docx"})
    assert r.status_code == 200
    assert r.json()["tags"] == {"evidence_type": "transcript", "study_id": "S2"}
    assert r.json()["evidence_types"] == mapping.EVIDENCE_WORDS
    assert r.json()["labels"]["other"] == "Other" and r.json()["labels"]["market_map"] == "Market map"


@pytest.mark.parametrize("name,study", [
    ("pmr_interviews.docx", "pmr_interviews"), ("Wave 2 findings (final).pdf", "Wave_2_findings_final"),
    ("dir/a.b.pptx", "a_b"), (".docx", "study"),
])
def test_a_blank_study_id_comes_from_the_file_name(name, study):
    assert mapping.study_from_name(name) == study


def test_a_pmr_file_tagged_without_a_study_is_its_own_study(ui, backend, space):
    insights, _ = to_whys(ui, backend, space)
    r = insights.post("/api/library", json={"filename": "pmr_interviews.docx", "content_base64": b64("findings.docx"),
                                            "tags": {"evidence_type": "transcript", "study_id": "  "}})
    assert r.status_code == 200, r.text
    files = {f["file_id"]: f for f in As(backend, INSIGHTS, space).get(f"spaces/{space}/files").json()["files"]}
    assert (files[r.json()["id"]]["evidence_type"], files[r.json()["id"]]["study_id"]) == ("transcript", "pmr_interviews")


def test_tags_chosen_at_upload_win_over_the_file_name(ui, backend, space):
    insights, _ = to_whys(ui, backend, space)
    r = insights.post("/api/library", json={"filename": "notes.docx", "content_base64": b64("findings.docx"),
                                            "tags": {"evidence_type": "main_findings", "study_id": "S5"}})
    assert r.status_code == 200, r.text
    r2 = insights.post("/api/library", json={"filename": "PMR_Transcript_S2_x.docx", "content_base64": b64("findings.docx"),
                                             "tags": {"label": "market_map"}})
    assert r2.status_code == 200, r2.text
    files = {f["file_id"]: f for f in As(backend, INSIGHTS, space).get(f"spaces/{space}/files").json()["files"]}
    assert (files[r.json()["id"]]["evidence_type"], files[r.json()["id"]]["study_id"]) == ("main_findings", "S5")
    assert files[r2.json()["id"]]["evidence_type"] is None and files[r2.json()["id"]]["label"] == "market_map"


def test_the_strategy_owner_fills_sog_from_an_uploaded_files_text(ui, backend, space):
    owner = Role(ui, "ipst")
    r = owner.post("/api/library", json={"filename": "sog.docx", "content_base64": b64("findings.docx"),
                                         "tags": {"label": "sog_table"}})
    assert r.status_code == 200, r.text
    got = owner.get(f"/api/wf1/files/{r.json()['id']}/text").json()
    parsed = As(backend, IPST, space).get(f"spaces/{space}/files/{r.json()['id']}/parsed").json()
    assert got["status"] == "ready" and got["text"] and parsed["pages"][0]["text"].strip() in got["text"]
    files = As(backend, IPST, space).get(f"spaces/{space}/files").json()["files"]
    assert next(f for f in files if f["file_id"] == r.json()["id"])["label"] == "sog_table"
    assert owner.get("/api/wf1/files/00000000-0000-0000-0000-000000000000/text").status_code == 404


def test_a_5_whys_attachment_tagged_sog_is_refused(ui, backend, space):
    insights, _ = to_whys(ui, backend, space)
    sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
    r = insights.post(f"/api/sessions/{sid}/attachments", json={"filename": "PMR_Transcript_S2_x.docx",
                                                                "content_base64": b64("findings.docx"), "tags": {"label": "research"}})
    assert r.status_code == 422 and "Tag PMR_Transcript_S2_x.docx as PMR" in r.json()["detail"]


def test_each_source_says_whether_5_whys_can_cite_it(ui, backend, space):
    insights, pmr = to_whys(ui, backend, space)
    titles = {s["id"]: (s["title"], s["uploader_role"]) for s in insights.state()["sources"]}
    assert titles[pmr] == ("findings.docx (PMR, Transcript, study S1)", "Insights lead")
    assert ("sog_table.xlsx (SoG material, SoG table)", "Insights lead") in titles.values()  # labelled by its name


def test_5_whys_attachments_need_the_pmr_tags(ui, backend, space):
    insights, _ = to_whys(ui, backend, space)
    sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
    r = insights.post(f"/api/sessions/{sid}/attachments", json={"filename": "findings.docx", "content_base64": b64("findings.docx")})
    assert r.status_code == 422 and "PMR" in r.json()["detail"]


def test_5_whys_attachments_take_the_configured_tags(backend, space):
    release_sog(As(backend, IPST, space))
    with adapter_for(backend, pmr_evidence_type="transcript", pmr_study_id="S9") as ui:
        insights = Role(ui, "insights")
        sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
        r = insights.post(f"/api/sessions/{sid}/attachments", json={"filename": "findings.docx", "content_base64": b64("findings.docx")})
        assert r.status_code == 200, r.text
        assert r.json()["n"] == 1
        assert insights.get(f"/api/sessions/{sid}").json()["attachments"][0]["pending"] is True
        files = As(backend, INSIGHTS, space).get(f"spaces/{space}/files").json()["files"]
        assert (files[0]["evidence_type"], files[0]["study_id"]) == ("transcript", "S9")


# --- switched off ----------------------------------------------------------------------------------


@pytest.mark.parametrize("method,path", [("GET", "/api/nova/session?agent=nova"), ("POST", "/api/agents/red_team/runs"),
                                         ("GET", "/spaces/sandbox/api/state"),
                                         ("POST", "/api/agents/mob_rubric/sessions")])
def test_what_we_do_not_have_says_so(ui, space, method, path):
    r = Role(ui, "ipst").c.request(method, path, headers={"X-Demo-User": "ipst"}, json={})
    assert r.status_code == 409 and r.json()["detail"]


def test_an_unknown_progress_token_is_404(ui):
    assert Role(ui, "ipst").get("/api/turns/nope/progress").status_code == 404


# --- mapping ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("level,basis", [
    ({"evidence_origin": "pmr", "observation": {"quote": "q", "s3_uri": "s3://b/f"}, "citation_verified": True}, "cited"),
    ({"evidence_origin": "pmr", "observation": {"quote": "q", "s3_uri": "s3://b/f"}, "citation_verified": False}, "unverified"),
    ({"evidence_origin": "team_hypothesis", "observation": None}, "hypothesis"),
    ({"evidence_origin": "pmr", "observation": None}, "inferred"),
])
def test_why_basis(level, basis):
    assert mapping.why({"statement": "s", "confidence": "M"} | level, {})["basis"] == basis


def test_progress_words():
    running = mapping.progress({"phase": "5 Whys is drafting", "job": {"status": "running"}, "done": False, "elapsed_seconds": 3})
    assert running["state"] == "running" and running["steps"][0]["ms"] == 3000
    assert mapping.progress({"phase": "x", "job": {"status": "refused"}, "done": True})["state"] == "failed"
    assert mapping.progress({"phase": "Draft ready", "job": {"status": "succeeded"}, "done": True})["state"] == "done"


def test_citations_to_extracted_text_find_their_file():
    index = {"s3://b/psd/files/F1/original.docx": "F1"}
    assert mapping.file_of("s3://b/psd/files/F1/parsed.json", index) == "F1"
    assert mapping.file_of("s3://b/psd/files/F2/x", index) is None


def test_fixture_template_matches_the_clone():
    """The fixture is a copy of their state-empty.json; re-copy it when their contract moves."""
    clone = Path("/home/sagemaker-user/PSD_ankit/docs/frontend/examples/state-empty.json")
    if not clone.exists():
        pytest.skip("no clone of psd_engine_wf1")
    assert clone.read_text() == (UI / "docs/frontend/examples/state-empty.json").read_text()


def test_the_vendored_frontend_is_unchanged():
    """wf1_ui is a copy of their repo, never edited: each file matches the hash frontend/vendor/wf1_ui/SOURCE.md records."""
    root = Path(__file__).resolve().parents[3] / "frontend" / "vendor" / "wf1_ui"
    rows = re.findall(r"^\| `([^`]+)` \| `([0-9a-f]{64})` \|$", (root / "SOURCE.md").read_text(), re.M)
    assert len(rows) == 3
    for path, digest in rows:
        assert hashlib.sha256((root / path).read_bytes()).hexdigest() == digest, path
    assert Settings().web_dir == root / "app" / "web"


class TwoGaps(FakeInvoker):
    async def invoke(self, agent: str, payload: dict, session_id: str) -> dict:
        out = await super().invoke(agent, payload, session_id)
        if agent == "behavior_gap":
            gaps = out["result"]["output"]["gaps"]
            gaps.append(gaps[0] | {"gap_id": "22222222-2222-4222-8222-222222222222", "sog_label": "Cluster B", "alternatives": []})
        return out


def test_run_5_whys_for_another_gap_is_its_own_run_not_a_follow_up():
    # Spec Q10: one gap per run. Their "Run 5 Whys again" with another gap chosen in Inputs comes as a turn in
    # the conversation that holds the tree; it starts a new run for that gap, whose tree is then the draft.
    app = create_app(make_services(TwoGaps(gap_overrides={"alternatives": [REWRITE]})), connect=False)
    with TestClient(app) as backend, adapter_for(backend) as ui:
        space = As(backend, IPST).post("spaces", json={"name": "Brand X 2027", "brand": "Brand X"}).json()["space_id"]
        insights, pmr = to_whys(ui, backend, space)
        assert [g["n"] for g in insights.state()["workspace"]["gaps"]["gaps"]] == [1, 2]
        sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
        build = lambda n: insights.post(f"/api/sessions/{sid}/turns", json={  # noqa: E731
            "text": f"Build 5 Whys for gap {n}.", "inputs": {"gap_n": n, "source_ids": [pmr]}})
        assert build(1).status_code == 200
        assert insights.state()["runs"]["five_whys"]["output"]["gap_n"] == 1
        r = build(2)
        assert r.status_code == 200, r.text
        assert insights.state()["runs"]["five_whys"]["output"]["gap_n"] == 2
        sessions = As(backend, INSIGHTS, space).get(f"spaces/{space}/steps/whys/sessions").json()["sessions"]
        assert len(sessions) == 2
        # The same gap again stays a follow-up in the conversation that now holds gap 2's tree.
        assert build(2).status_code == 200
        assert len(As(backend, INSIGHTS, space).get(f"spaces/{space}/steps/whys/sessions").json()["sessions"]) == 2


def test_a_file_of_the_other_kind_ticked_beside_the_right_one_stays_out_of_the_run(ui, backend, space):
    # Change 45: each page lists only its agent's files; one ticked before it was hidden doesn't fail the run.
    insights, pmr = to_whys(ui, backend, space)
    sog = next(s["id"] for s in insights.state()["sources"] if not s["pmr"])
    sid = insights.post("/api/agents/five_whys/sessions", json={}).json()["id"]
    r = insights.post(f"/api/sessions/{sid}/turns", json={"text": "Build 5 Whys for gap 1.",
                                                          "inputs": {"gap_n": 1, "source_ids": [sog, pmr]}})
    assert r.status_code == 200, r.text
    ours = As(backend, INSIGHTS, space).get(f"spaces/{space}/steps/whys/sessions").json()["sessions"][0]["session_id"]
    assert As(backend, INSIGHTS, space).get(f"spaces/{space}/sessions/{ours}").json()["turns"][0]["evidence_ids"] == [pmr]
