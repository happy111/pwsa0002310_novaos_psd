"""The strategy flow's operations (spec v0.7 §4.1), with every check on the server.

Authorization is deny by default (strategy flow spec §10 rule 10): only a step's owner runs, saves,
releases or re-checks it; only its gate's decider decides; only a session's owner reads its
conversation. Later-phase steps accept no action (AC-17). Each check raises `FlowError`, which the routes
turn into its HTTP status: 403 for the wrong person, 404 for an unknown thing, 409 when the step's state
does not allow it, 422 when an input is missing or invalid (pre-flight).

Blocking S3 work: call these from a thread. `execute_turn` is the async background part.
"""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.behavior_gap.schemas import USER_REQUEST_MAX_CHARS, BehaviorGapInvocation, BehaviorGapResult, Gap
from agent.five_whys.schemas import FiveWhysInvocation, FiveWhysOutput, FiveWhysResult
from agent.red_team.schemas import RedTeamInvocation, RedTeamResult
from agent.tools.bias_taxonomy import APPROVED_BIASES, canonical_label
from backend.agent_runs import (
    ACTIVE,
    JobRecord,
    JobStatus,
    RevisionRecord,
    execute,
    latest_knowledge,
    validation_message,
)
from backend.flow.definitions import (
    AGENT_NAMES,
    COMPONENTS,
    LIVE_AGENTS,
    STEPS,
    STEPS_BY_KEY,
    StepDef,
    StepKind,
    component_of,
)
from backend.flow.drafts import draft_view
from backend.flow.records import (
    Actor,
    Block,
    FlowDecision,
    FlowStore,
    Recheck,
    Release,
    Review,
    Session,
    Snapshot,
    Space,
    Turn,
    now,
    stamp,
)
from backend.flow.status import Status, StepFacts, Task, TaskKind, component_states, names, step_states, tasks
from backend.identity import DEMO_USERS, DEMO_USERS_BY_ID, ROLE_LABELS, Principal, Role, describe
from backend.ingest import FileRecord, FileStatus
from backend.invoke import AgentInvoker
from backend.state import Agent
from backend.store import AlreadyExists, Store


class FlowError(Exception):
    def __init__(self, status: int, message: str, missing: list[str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.missing = missing or []


# --- Request bodies ----------------------------------------------------------------------------------


class NewSpace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200, pattern=r"\S")
    brand: str = Field(min_length=1, max_length=200, pattern=r"\S")


class SaveText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=20000)


class ReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # For an agent step: the draft being released, so a newer draft is never released unseen.
    revision_id: UUID | None = None


class StepInputs(BaseModel):
    """What an agent step is run with. Nothing has a default the agent could act on: evidence must be
    ticked explicitly (strategy flow spec §7.3)."""

    model_config = ConfigDict(extra="forbid")

    evidence_ids: list[str] = Field(default_factory=list)
    message: str = Field(default="", max_length=3000)
    # 5 Whys only.
    gap_id: UUID | None = None
    why_question: str | None = None
    customer_segment: str | None = None
    team_hypotheses: list[str] | None = None


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "request_changes", "select"]
    # The draft or re-check that was at the gate when the decider looked (from the state).
    gate_id: str
    rationale: str = Field(default="", max_length=4000)
    # Behavior gaps: per gap id, "drafted" or "alternative_<n>". No default (strategy flow spec §6).
    choices: dict[str, str] = Field(default_factory=dict)
    # Branch and bias.
    branch_id: str | None = None
    bias: str | None = None


# --- Facts --------------------------------------------------------------------------------------------


@dataclass
class StepInfo:
    """What the state needs beyond StepFacts: what is at the gate, the latest draft, the running job."""

    gate_id: str | None = None
    draft: RevisionRecord | None = None
    job: JobRecord | None = None
    decision: FlowDecision | None = None


def _newer(at: datetime | None, than: datetime | None) -> bool:
    return at is not None and (than is None or at > than)


def _agent_drafts(snap: Snapshot, agent: str) -> list[RevisionRecord]:
    return [r for r in snap.history.revisions if r.revision.agent == agent]


def build_facts(snap: Snapshot) -> tuple[dict[str, StepFacts], dict[str, StepInfo]]:
    facts: dict[str, StepFacts] = {}
    info: dict[str, StepInfo] = {}
    for step in STEPS:
        release = snap.latest_release(step.key)
        released_at = release.at if release else None
        if not step.pilot:
            facts[step.key] = StepFacts(released_at=released_at)
            info[step.key] = StepInfo()
            continue
        si = StepInfo()
        work, needs_run, awaiting = None, False, False
        if step.kind is StepKind.HUMAN:
            block = snap.latest_block(step.key)
            if block and _newer(block.saved_at, released_at):
                work = Status.IN_PROGRESS
        elif step.agent in LIVE_AGENTS:
            drafts = _agent_drafts(snap, step.agent)
            si.draft = drafts[-1] if drafts else None
            si.job = snap.history.active_job(Agent(step.agent))
            recheck = snap.latest_recheck(step.key)
            draft_at = si.draft.revision.created_at if si.draft else None
            if step.gated and recheck and _newer(recheck.at, released_at) and not _newer(draft_at, recheck.at):
                si.gate_id = recheck.recheck_id
            elif si.draft and _newer(draft_at, released_at):
                si.gate_id = str(si.draft.revision.revision_id)
            if si.gate_id and step.gated:
                si.decision = snap.decision_on(si.gate_id)
                if si.decision and si.decision.decision == "request_changes":
                    work, needs_run = Status.IN_PROGRESS, True
                else:
                    work = Status.AT_GATE
            elif si.gate_id:  # no gate: its owner releases it (R-FL-5)
                work, awaiting = Status.IN_PROGRESS, True
        elif step.kind is StepKind.CHOICE:
            upstream = snap.latest_release(step.requires[0])
            recheck = snap.latest_recheck(step.key)
            if release is None and upstream:
                si.gate_id = upstream.release_id
            elif recheck and _newer(recheck.at, released_at):
                si.gate_id = recheck.recheck_id
            if si.gate_id:
                work = Status.AT_GATE
        facts[step.key] = StepFacts(released_at=released_at, work=work, running=si.job is not None,
                                    needs_run=needs_run, awaiting_release=awaiting)
        info[step.key] = si
    return facts, info


# --- The service ----------------------------------------------------------------------------------------

_VERBS = {TaskKind.RUN: "runs", TaskKind.WRITE: "writes and releases", TaskKind.DECIDE: "decides",
          TaskKind.REFRESH: "re-checks", TaskKind.RELEASE: "reviews and releases"}


def _actor(principal: Principal) -> Actor:
    return Actor(user_id=principal.id, user_name=principal.display_name, role=principal.role)


def _job_view(job: JobRecord | None) -> dict | None:
    return job.model_dump(mode="json") if job else None


def unlocks(step_key: str) -> list[dict[str, str]]:
    """The pilot steps a release of `step_key` unlocks, and whose task they become."""
    return [{"key": s.key, "name": s.name, "owner": s.owner, "owner_label": ROLE_LABELS[s.owner]}
            for s in STEPS if step_key in s.requires and s.pilot]


class Flow:
    def __init__(self, store: Store, invoker: AgentInvoker) -> None:
        self.store = store
        self.records = FlowStore(store)
        self.invoker = invoker

    # --- lookups and checks ----------------------------------------------------------------------

    def snapshot(self, space_id: UUID, principal: Principal) -> Snapshot:
        snap = self.records.snapshot(space_id)
        if snap is None:
            raise FlowError(404, f"no space {space_id}")
        if principal.id not in snap.space.members:
            raise FlowError(403, "You are not a member of this space")
        return snap

    @staticmethod
    def step(key: str) -> StepDef:
        if key not in STEPS_BY_KEY:
            raise FlowError(404, f"no step {key}")
        return STEPS_BY_KEY[key]

    @staticmethod
    def live(step: StepDef) -> None:
        if not step.pilot:
            raise FlowError(409, f"{step.name} is in a later phase and not part of this demo")

    @staticmethod
    def owner(step: StepDef, principal: Principal, action: str) -> None:
        if principal.role is not step.owner:
            raise FlowError(403, f"Only the {ROLE_LABELS[step.owner]} can {action} {step.name}")

    @staticmethod
    def status_of(snap: Snapshot, key: str) -> tuple[Status, StepFacts, StepInfo, dict]:
        facts, info = build_facts(snap)
        states = step_states(facts)
        return states[key].status, facts[key], info[key], states

    # --- spaces and state ------------------------------------------------------------------------

    def create_space(self, new: NewSpace, principal: Principal) -> Space:
        if principal.role is not Role.IPST:
            raise FlowError(403, "Only the Strategy owner can create a space")
        space = Space(space_id=uuid.uuid4(), name=new.name.strip(), brand=new.brand.strip(), created_at=now(),
                      created_by=principal.id, members=[u.id for u in DEMO_USERS])
        self.records.put_space(space)
        return space

    def list_spaces(self, principal: Principal) -> list[Space]:
        return [s for s in self.records.list_spaces() if principal.id in s.members]

    def state(self, space_id: UUID, principal: Principal) -> dict[str, Any]:
        snap = self.snapshot(space_id, principal)
        facts, info = build_facts(snap)
        states = step_states(facts)
        comp_states = component_states(states)
        all_tasks = tasks(states, facts)
        steps = []
        for step in STEPS:
            st, si = states[step.key], info[step.key]
            release = snap.latest_release(step.key)
            block = snap.latest_block(step.key) if step.kind is StepKind.HUMAN else None
            draft_id = str(si.draft.revision.revision_id) if si.draft else None
            review = snap.reviews.get(draft_id) if draft_id else None
            steps.append({
                "key": step.key, "label": step.label, "name": step.name, "component": step.component,
                "kind": step.kind, "owner": step.owner, "owner_label": ROLE_LABELS[step.owner],
                "agent": step.agent, "agent_name": AGENT_NAMES.get(step.agent or ""),
                "decider": step.decider, "decider_label": ROLE_LABELS[step.decider] if step.decider else None,
                "gate": step.gate, "rationale": step.rationale,
                "status": st.status, "waiting_on": names(st.waiting_on), "stale_because": names(st.stale_because),
                "released_at": st.released_at, "running": st.running, "later": st.later,
                "requires": names(step.requires), "unlocks": unlocks(step.key),
                "can_act": step.pilot and principal.role is step.owner,
                "can_decide": step.pilot and step.decider is not None and principal.role is step.decider
                              and st.status is Status.AT_GATE,
                "gate_id": si.gate_id, "latest_draft_id": draft_id, "job": _job_view(si.job),
                "decision": si.decision.model_dump(mode="json") if si.decision else None,
                "review_status": review.status if review else None,
                "release": release.model_dump(mode="json") if release else None,
                "text": {"text": block.text, "saved_at": block.saved_at, "by": block.by.user_name} if block else None,
            })
        components = [{
            "id": c.id, "number": c.number, "name": c.name, "workflow": c.workflow, "owner": c.owner,
            "owner_label": ROLE_LABELS[c.owner], "agents": [AGENT_NAMES[a] for a in c.agents], "steps": list(c.steps),
            "status": comp_states[c.id], "later": all(states[k].later for k in c.steps),
            "soft": list(c.soft),
        } for c in COMPONENTS]
        released = sum(1 for c in COMPONENTS if comp_states[c.id] is Status.RELEASED)
        return {
            "space": snap.space.model_dump(mode="json"),
            "me": describe(principal),
            "progress": {"released": released, "total": len(COMPONENTS)},
            "components": components,
            "steps": steps,
            "tasks": [self._task_view(t, principal) for t in all_tasks],
            "my_task_count": sum(1 for t in all_tasks if t.role is principal.role),
            "next": self._next(all_tasks, states),
            # The closed set the Branch and bias gate chooses from (spec §6.5), in the spec's order.
            "biases": list(APPROVED_BIASES),
        }

    @staticmethod
    def _task_view(task: Task, principal: Principal) -> dict[str, Any]:
        return {"kind": task.kind, "step": task.step, "title": task.title, "role": task.role,
                "role_label": ROLE_LABELS[task.role], "component": STEPS_BY_KEY[task.step].component,
                "mine": task.role is principal.role}

    @staticmethod
    def _next(all_tasks: list[Task], states: dict) -> str:
        running = [STEPS_BY_KEY[k] for k, s in states.items() if s.running]
        if running:
            return f"{AGENT_NAMES[running[0].agent]} is drafting {running[0].name}."
        if all_tasks:
            t = all_tasks[0]
            return f"Next: the {ROLE_LABELS[t.role]} {_VERBS[t.kind]} {STEPS_BY_KEY[t.step].name}."
        if states["branch"].status is Status.RELEASED:
            return "The pilot path is complete: the branch and bias are chosen. The next steps are in a later phase."
        return "Nothing needs anyone right now."

    # --- human steps -----------------------------------------------------------------------------

    def save_text(self, space_id: UUID, key: str, body: SaveText, principal: Principal) -> Block:
        snap = self.snapshot(space_id, principal)
        step = self.step(key)
        self.live(step)
        if step.kind is not StepKind.HUMAN:
            raise FlowError(409, f"{step.name} is drafted by an agent, not written")
        self.owner(step, principal, "write")
        status, *_ = self.status_of(snap, key)
        if status is Status.WAITING:
            raise FlowError(409, f"{step.name} is waiting on an earlier step")
        if not body.text.strip():
            raise FlowError(422, "Write something before saving", ["text"])
        block = Block(block_id=stamp(), step=key, text=body.text.strip(), saved_at=now(), by=_actor(principal))
        self.records.put_block(space_id, block)
        return block

    def release(self, space_id: UUID, key: str, body: ReleaseRequest, principal: Principal) -> dict[str, Any]:
        """Release a human step, or a 5 Whys draft (no gate; its owner releases it, R-FL-5)."""
        snap = self.snapshot(space_id, principal)
        step = self.step(key)
        self.live(step)
        if step.gated:
            raise FlowError(409, f"{step.name} is released by a decision at its gate")
        self.owner(step, principal, "release")
        status, facts, info, _ = self.status_of(snap, key)
        if status is Status.WAITING:
            raise FlowError(409, f"{step.name} is waiting on an earlier step")
        if step.kind is StepKind.HUMAN:
            block = snap.latest_block(key)
            if block is None:
                raise FlowError(422, f"Write and save {step.name} before releasing it", ["text"])
            if status is Status.RELEASED:
                raise FlowError(409, f"{step.name} has no changes since its last release")
            content = {"text": block.text, "block_id": block.block_id}
        else:
            if info.job is not None:
                raise FlowError(409, f"{AGENT_NAMES[step.agent]} is still drafting {step.name}")
            draft = info.draft
            if draft is None:
                raise FlowError(422, f"Run {AGENT_NAMES[step.agent]} before releasing {step.name}", ["draft"])
            if body.revision_id != draft.revision.revision_id:
                raise FlowError(409, "A newer draft exists; review it before releasing")
            if not (facts.awaiting_release or status is Status.STALE):
                raise FlowError(409, f"This draft of {step.name} is already released")
            content = {"revision_id": str(draft.revision.revision_id)}
        release = Release(release_id=stamp(), step=key, at=now(), by=_actor(principal), content=content)
        self.records.put_release(space_id, release)
        return {"release": release, "unlocks": unlocks(key)}

    def recheck(self, space_id: UUID, key: str, principal: Principal) -> Recheck:
        """A stale gated step goes back to its gate (strategy flow spec §5, `stale --> at_gate`)."""
        snap = self.snapshot(space_id, principal)
        step = self.step(key)
        self.live(step)
        self.owner(step, principal, "re-check")
        status, _, _, states = self.status_of(snap, key)
        if status is not Status.STALE:
            raise FlowError(409, f"{step.name} is not stale")
        if not step.gated:
            raise FlowError(409, f"Release {step.name} again, or run it again, to re-check it")
        recheck = Recheck(recheck_id=stamp(), step=key, at=now(), by=_actor(principal),
                          because=list(states[key].stale_because))
        self.records.put_recheck(space_id, recheck)
        return recheck

    # --- agent steps ----------------------------------------------------------------------------------

    def preflight(self, snap: Snapshot, step: StepDef, body: StepInputs, follow_up: bool) -> list[str]:
        """What a run lacks (strategy flow spec §7.3, §10 rule 3). Empty means it may run."""
        missing = []
        pmr = step.key == "whys"
        if not body.evidence_ids:
            missing.append("Tick at least one PMR file for the agent to use" if pmr
                           else "Tick at least one SoG evidence file for the agent to use")
        for file_id in body.evidence_ids:
            f = snap.file(file_id)
            if f is None:
                missing.append(f"Unknown file {file_id}")
            elif pmr and f.evidence_type is None:
                missing.append(f"{f.filename} is SoG material, not PMR; untick it")
            elif not pmr and f.evidence_type is not None:
                missing.append(f"{f.filename} is PMR, which the Behavior Gap Agent does not use; untick it")
            elif f.status is FileStatus.EXTRACTING:
                missing.append(f"{f.filename} is still being extracted; wait for it to finish")
            elif f.status is FileStatus.FAILED:
                missing.append(f"{f.filename} could not be extracted; untick it or upload it again")
        if follow_up and not body.message.strip():
            missing.append("Write what should change in the next draft")
        if step.key == "gaps":
            sog = snap.latest_release("sog")
            if sog is None or not sog.content.get("text", "").strip():
                missing.append("Released Sources of growth")
        if pmr:
            gaps = snap.latest_release("gaps")
            if gaps is None:
                missing.append("Released behavior gaps")
            elif not follow_up:
                if body.gap_id is None:
                    missing.append("Choose the behavior gap to analyse")
                elif str(body.gap_id) not in {g["gap_id"] for g in gaps.content["gaps"]}:
                    missing.append("The chosen gap is not in the released behavior gaps")
                if not (body.why_question or "").strip():
                    missing.append("A why question")
                if not (body.customer_segment or "").strip():
                    missing.append("A customer segment")
        return missing

    def check_inputs(self, space_id: UUID, key: str, body: StepInputs, principal: Principal,
                     session_id: str | None = None) -> list[str]:
        snap = self.snapshot(space_id, principal)
        return self.preflight(snap, self.step(key), body, follow_up=session_id is not None)

    def start(self, space_id: UUID, key: str, body: StepInputs, principal: Principal,
              session_id: str | None = None) -> tuple[Session, Turn, JobRecord, BaseModel]:
        """Run an agent step: a new session (`session_id` None) or a follow-up turn in one. Writes the job
        and the turn; the caller runs `execute_turn` in the background."""
        snap = self.snapshot(space_id, principal)
        step = self.step(key)
        self.live(step)
        if step.agent not in LIVE_AGENTS:
            raise FlowError(409, f"{step.name} has no agent to run")
        self.owner(step, principal, "run")
        session = None
        if session_id is not None:
            session = next((s for s in snap.sessions if s.session_id == session_id), None)
            if session is None:
                raise FlowError(404, f"no session {session_id}")
            if session.user_id != principal.id or session.step != key:
                raise FlowError(403, "Only the person who started this conversation can continue it")
        status, _, info, states = self.status_of(snap, key)
        if status is Status.WAITING:
            waiting = ", ".join(n["name"] for n in names(states[key].waiting_on))
            raise FlowError(409, f"{step.name} is waiting on {waiting}")
        if status is Status.RELEASED:
            raise FlowError(409, f"{step.name} is released; it changes only after an earlier step changes")
        if info.job is not None:
            raise FlowError(409, f"{AGENT_NAMES[step.agent]} is already drafting {step.name}")
        missing = self.preflight(snap, step, body, follow_up=session is not None)
        if missing:
            raise FlowError(422, "Pre-flight: " + "; ".join(missing), missing)

        previous = [t for t in snap.turns if session and t.session_id == session.session_id]
        files = [snap.file(i) for i in body.evidence_ids]
        revision_id = uuid.uuid4()
        if key == "gaps":
            invocation = self._gaps_invocation(snap, files, body, revision_id, info.draft if session else None)
            params: dict[str, Any] = {}
        else:
            invocation, params = self._whys_invocation(snap, files, body, revision_id,
                                                       previous[-1].params if previous else None,
                                                       info.draft if session else None)
        session = session or Session(session_id=stamp(), step=key, user_id=principal.id, created_at=now())
        job = JobRecord(job_id=uuid.uuid4(), agent=Agent(step.agent), status=JobStatus.QUEUED, revision_id=revision_id,
                        parent_revision_id=info.draft.revision.revision_id if info.draft and previous else None,
                        created_at=now())
        turn = Turn(turn_id=stamp(), session_id=session.session_id, at=now(), message=body.message.strip(),
                    evidence_ids=list(body.evidence_ids), job_id=job.job_id, revision_id=revision_id, params=params)
        if not previous:
            self.records.put_session(space_id, session)
        self.records.ledger(space_id).put_job(job)
        self.records.put_turn(space_id, turn)
        return session, turn, job, invocation

    def _gaps_invocation(self, snap: Snapshot, files: list[FileRecord], body: StepInputs, revision_id: UUID,
                         previous: RevisionRecord | None) -> BehaviorGapInvocation:
        sog = snap.latest_release("sog").content["text"]
        ask = body.message.strip() or "Write behavior gaps for the prioritized clusters."
        existing: list[str] = []
        if previous is not None:  # a follow-up turn refines the latest draft
            existing = [g["gap_statement"] for g in previous.output["gaps"]]
            questions = previous.output.get("clarifying_questions") or []
            ask = f"Follow-up on the previous draft:\n{ask}"
            if questions:
                ask += "\n\nThe previous draft asked:\n" + "\n".join(f"- {q}" for q in questions)
        head = "Sources of growth, as released by the Strategy owner:\n"
        room = USER_REQUEST_MAX_CHARS - len(head) - len(ask) - 4
        if len(sog) > room:
            sog = sog[: max(room - 60, 0)] + "\n[shortened: the full text is in the released Sources of growth]"
        try:
            return BehaviorGapInvocation(
                input={"run_id": snap.space.space_id, "mode": "refine" if existing else "write",
                       "brand": snap.space.brand, "user_request": f"{head}{sog}\n\n{ask}"[:USER_REQUEST_MAX_CHARS],
                       "files": [{"s3_uri": f.s3_uri, "file_type": f.file_type, "label": f.label or "other"} for f in files],
                       "existing_gaps": existing, "sog_handoff": None},
                revision_id=revision_id,
                knowledge=latest_knowledge(self.store, "behavior_gap"),
            )
        except ValidationError as exc:
            raise FlowError(422, validation_message(exc)) from exc

    def _whys_invocation(self, snap: Snapshot, files: list[FileRecord], body: StepInputs, revision_id: UUID,
                         last: dict | None, previous: RevisionRecord | None) -> tuple[FiveWhysInvocation, dict]:
        released = snap.latest_release("gaps").content
        params = dict(last or {})
        for name in ("why_question", "customer_segment", "team_hypotheses"):
            value = getattr(body, name)
            if value is not None:
                params[name] = value
        if body.gap_id is not None:
            params["gap_id"] = str(body.gap_id)
        chosen = next((g for g in released["gaps"] if g["gap_id"] == params.get("gap_id")), None)
        if chosen is None:
            raise FlowError(422, "Choose the behavior gap to analyse", ["Choose the behavior gap to analyse"])
        gaps_revision = snap.history.revision(UUID(released["revision_id"]))
        gap = next(g for g in gaps_revision.output["gaps"] if g["gap_id"] == chosen["gap_id"])
        hypotheses = [h.strip() for h in params.get("team_hypotheses") or [] if h.strip()]
        try:
            invocation = FiveWhysInvocation(
                input={"run_id": snap.space.space_id, "gap_revision_id": released["revision_id"],
                       "gap_id": chosen["gap_id"], "why_question": params.get("why_question", "").strip(),
                       "customer_segment": params.get("customer_segment", "").strip(),
                       "pmr_files": [{"s3_uri": f.s3_uri, "study_id": f.study_id or "", "file_type": f.file_type,
                                      "evidence_type": f.evidence_type} for f in files],
                       "team_hypotheses": hypotheses,
                       "iteration_instruction": body.message.strip() if previous is not None else (body.message.strip() or None),
                       "prior_revision_id": previous.revision.revision_id if previous is not None else None},
                revision_id=revision_id,
                knowledge=latest_knowledge(self.store, "five_whys"),
                # The gap in the wording its gate approved.
                gap=Gap.model_validate(gap | {"gap_statement": chosen["statement"]}),
                prior_output=FiveWhysOutput.model_validate(previous.output) if previous is not None else None,
            )
        except ValidationError as exc:
            raise FlowError(422, validation_message(exc)) from exc
        params["team_hypotheses"] = hypotheses
        return invocation, params

    async def execute_turn(self, space_id: UUID, job: JobRecord, invocation: BaseModel) -> None:
        """Run the agent, then have Red Team review the draft (spec §6A.2). Never raises."""
        base = self.records.base(space_id)
        if job.agent is Agent.BEHAVIOR_GAP:
            await execute(self.store, self.invoker, job, invocation, BehaviorGapResult, base=base)
        else:
            await execute(self.store, self.invoker, job, invocation, FiveWhysResult,
                          invocation.input.gap_revision_id, base=base)
        await self.review(space_id, job.revision_id)

    # --- Red Team ---------------------------------------------------------------------------------------

    async def review(self, space_id: UUID, revision_id: UUID) -> None:
        """Advisory (RT-1): failures are recorded on the review and nothing waits on it (RT-4)."""
        snap = await asyncio.to_thread(self.records.snapshot, space_id)
        record = snap.history.revision(revision_id) if snap else None
        if record is None:  # the agent did not produce a draft
            return
        review = Review(revision_id=revision_id, step="gaps" if record.revision.agent == "behavior_gap" else "whys",
                        status="running", started_at=now())
        await asyncio.to_thread(self.records.put_review, space_id, review)
        try:
            payload = RedTeamInvocation(input=self._review_input(snap, record, review.step)).model_dump(mode="json")
            response = await self.invoker.invoke("red_team", payload, session_id=f"{space_id}-red_team")
            if "error" in response:
                raise RuntimeError(f"{response['error'].get('code')}: {response['error'].get('message')}")
            result = RedTeamResult.model_validate(response["result"])
            review = review.model_copy(update={"status": "done", "finished_at": now(),
                                               "result": result.output.model_dump(mode="json")})
        except Exception as exc:
            review = review.model_copy(update={"status": "failed", "finished_at": now(),
                                               "error": f"The Red Team review is not available: {type(exc).__name__}: {exc}"[:1000]})
        await asyncio.to_thread(self.records.put_review, space_id, review)

    @staticmethod
    def _review_input(snap: Snapshot, record: RevisionRecord, step: str) -> dict[str, Any]:
        """The draft, its sources and its released upstream input, never the conversation (RT-3)."""
        request = record.input["input"]
        used = [f["s3_uri"] for f in request.get("files") or request.get("pmr_files") or []]
        by_uri = {f.s3_uri: f for f in snap.files}
        sources = [{"s3_uri": uri, "label": by_uri[uri].filename, "uploaded_at": by_uri[uri].uploaded_at}
                   for uri in used if uri in by_uri]
        created = record.revision.created_at
        upstream_step = "sog" if step == "gaps" else "gaps"
        releases = [r for r in snap.releases if r.step == upstream_step and r.at <= created]
        upstream_release = releases[-1] if releases else None
        if step == "gaps":
            upstream = {"sog": upstream_release.content.get("text", "")} if upstream_release else {}
        else:
            gap = next((g for g in (upstream_release.content["gaps"] if upstream_release else [])
                        if g["gap_id"] == request["gap_id"]), None)
            upstream = {"gap": gap["statement"]} if gap else {}
        return {"space_id": snap.space.space_id, "step": step, "draft_revision_id": record.revision.revision_id,
                "draft": record.output, "draft_created_at": created, "sources": sources, "upstream": upstream,
                "upstream_released_at": upstream_release.at if upstream_release else None}

    # --- gates ----------------------------------------------------------------------------------------

    def decide(self, space_id: UUID, key: str, body: DecisionRequest, principal: Principal) -> dict[str, Any]:
        snap = self.snapshot(space_id, principal)
        step = self.step(key)
        self.live(step)
        if not step.gated:
            raise FlowError(409, f"{step.name} has no gate")
        if principal.role is not step.decider:
            raise FlowError(403, f"Only the {ROLE_LABELS[step.decider]} decides {step.gate}")
        status, _, info, _ = self.status_of(snap, key)
        if status is not Status.AT_GATE or info.gate_id is None:
            raise FlowError(409, f"Nothing is at the {step.gate} gate")
        if body.gate_id != info.gate_id:
            raise FlowError(409, "What is at the gate has changed; reload and review it again")
        rationale = body.rationale.strip()
        if key == "gaps":
            return self._decide_gaps(snap, step, info, body, rationale, principal)
        return self._decide_branch(snap, step, info, body, rationale, principal)

    def _record(self, snap: Snapshot, step: StepDef, gate_id: str, decision: str, rationale: str,
                principal: Principal, revision_id: UUID | None, details: dict) -> FlowDecision:
        entry = FlowDecision(decision_id=stamp(), gate_id=gate_id, space_id=snap.space.space_id, step=step.key,
                             gate=step.gate, decision=decision, role=principal.role, user_id=principal.id,
                             user_name=principal.display_name, rationale=rationale, at=now(),
                             revision_id=revision_id, details=details)
        try:
            self.records.put_decision(snap.space.space_id, entry)
        except AlreadyExists as exc:
            raise FlowError(409, "This draft already has a decision") from exc
        return entry

    def _release_from(self, snap: Snapshot, step: StepDef, entry: FlowDecision, principal: Principal,
                      content: dict) -> dict[str, Any]:
        release = Release(release_id=stamp(), step=step.key, at=now(), by=_actor(principal), content=content,
                          decision_id=entry.decision_id)
        self.records.put_release(snap.space.space_id, release)
        return {"decision": entry, "release": release, "unlocks": unlocks(step.key)}

    def _decide_gaps(self, snap, step, info, body, rationale, principal) -> dict[str, Any]:
        if body.decision not in ("approve", "request_changes"):
            raise FlowError(422, "The Behavior gaps gate takes approve or request_changes")
        draft = info.draft
        if body.decision == "request_changes":
            if not rationale:
                raise FlowError(422, "Say what should change: a rationale is required to request changes", ["rationale"])
            entry = self._record(snap, step, info.gate_id, "request_changes", rationale, principal,
                                 draft.revision.revision_id, {})
            return {"decision": entry, "release": None, "unlocks": []}
        gaps = draft.output["gaps"]
        if not gaps:
            raise FlowError(422, "This draft has no gaps to approve; request changes instead")
        known = {g["gap_id"] for g in gaps}
        unknown = sorted(set(body.choices) - known)
        if unknown:
            raise FlowError(422, f"Unknown gap ids in choices: {', '.join(unknown)}")
        chosen, missing = [], []
        for n, gap in enumerate(gaps, start=1):
            options = ["drafted"] + [f"alternative_{i}" for i in range(1, len(gap["alternatives"]) + 1)]
            choice = body.choices.get(gap["gap_id"])
            if choice is None and len(options) > 1:
                missing.append(f"Choose the wording for gap G{n}: as drafted or one of its "
                               f"{len(options) - 1} suggested rewrites")
                continue
            choice = choice or "drafted"
            if choice not in options:
                missing.append(f"G{n}: {choice} is not one of {', '.join(options)}")
                continue
            statement = gap["gap_statement"] if choice == "drafted" else gap["alternatives"][int(choice.rsplit("_", 1)[1]) - 1]
            chosen.append({"gap_id": gap["gap_id"], "statement": statement, "choice": choice})
        if missing:
            raise FlowError(422, "; ".join(missing), missing)
        entry = self._record(snap, step, info.gate_id, "approve", rationale, principal, draft.revision.revision_id,
                             {"choices": {c["gap_id"]: c["choice"] for c in chosen}})
        return self._release_from(snap, step, entry, principal,
                                  {"revision_id": str(draft.revision.revision_id), "gaps": chosen})

    def _decide_branch(self, snap, step, info, body, rationale, principal) -> dict[str, Any]:
        if body.decision != "select":
            raise FlowError(422, "The Branch and bias gate takes select: one branch and one bias")
        missing = []
        whys_release = snap.latest_release("whys")
        tree = snap.history.revision(UUID(whys_release.content["revision_id"])).output
        branch = next((b for b in tree["branches"] if b["branch_id"] == body.branch_id), None)
        if body.branch_id is None:
            missing.append("Choose one branch")
        elif branch is None:
            missing.append(f"{body.branch_id} is not a branch of the released tree")
        bias = canonical_label(body.bias or "") if body.bias else None
        if body.bias is None:
            missing.append("Choose one bias")
        elif bias not in APPROVED_BIASES:
            missing.append(f"{body.bias} is not one of the 16 approved biases")
        if not rationale:
            missing.append("A rationale is required")
        if missing:
            raise FlowError(422, "; ".join(missing), missing)
        details = {"branch_id": branch["branch_id"], "bias": bias, "suggested_bias": branch["terminal_bias"],
                   "followed_suggestion": bias == branch["terminal_bias"]}
        entry = self._record(snap, step, info.gate_id, "select", rationale, principal,
                             UUID(whys_release.content["revision_id"]), details)
        return self._release_from(snap, step, entry, principal,
                                  {"whys_revision_id": whys_release.content["revision_id"], **details,
                                   "rationale": rationale})

    # --- reading ---------------------------------------------------------------------------------------

    def decisions(self, space_id: UUID, principal: Principal) -> list[dict[str, Any]]:
        snap = self.snapshot(space_id, principal)
        return [d.model_dump(mode="json") | {"step_name": STEPS_BY_KEY[d.step].name,
                                             "component": component_of(d.step).name,
                                             "role_label": ROLE_LABELS[d.role]}
                for d in reversed(snap.decisions)]

    def draft(self, space_id: UUID, revision_id: UUID, principal: Principal) -> dict[str, Any]:
        """Any member may open a draft: the output and sources, never the conversation (rule 6)."""
        snap = self.snapshot(space_id, principal)
        record = snap.history.revision(revision_id)
        if record is None:
            raise FlowError(404, f"no draft {revision_id} in this space")
        step = "gaps" if record.revision.agent == "behavior_gap" else "whys"
        release = snap.latest_release(step)
        released = release is not None and release.content.get("revision_id") == str(revision_id)
        return draft_view(record, snap.files, snap.reviews.get(str(revision_id)), released)

    def runs(self, space_id: UUID, key: str, principal: Principal) -> list[dict[str, Any]]:
        """Every run of an agent step, newest first, for any member: status, timing, the Red Team review and
        whether its draft is released. Never the messages that started it (rule 6)."""
        step = self.step(key)
        if step.kind is not StepKind.AGENT:
            raise FlowError(409, f"{step.name} is not an agent step")
        snap = self.snapshot(space_id, principal)
        release = snap.latest_release(key)
        released_id = release.content.get("revision_id") if release else None
        _, info = build_facts(snap)
        draft = info[key].draft
        latest_id = str(draft.revision.revision_id) if draft else None
        starters = {t.job_id: t.session_id for t in snap.turns}
        users = {s.session_id: s.user_id for s in snap.sessions}
        decisions = {str(d.revision_id): d for d in snap.decisions if d.step == key and d.revision_id}
        out = []
        for job in sorted((j for j in snap.history.jobs if j.agent == step.agent), key=lambda j: j.created_at,
                          reverse=True):
            rid = str(job.revision_id)
            record = snap.history.revision(job.revision_id)
            review = snap.reviews.get(rid)
            result = (review.result or {}) if review else {}
            user = DEMO_USERS_BY_ID.get(users.get(starters.get(job.job_id, ""), ""))
            end = job.finished_at or (now() if job.status in ACTIVE else None)
            decision = decisions.get(rid)
            out.append({
                "job_id": str(job.job_id), "agent": job.agent, "agent_name": AGENT_NAMES[job.agent],
                "status": job.status, "created_at": job.created_at, "started_at": job.started_at,
                "finished_at": job.finished_at,
                "duration_seconds": int((end - (job.started_at or job.created_at)).total_seconds()) if end else None,
                "error": job.error, "message": job.message, "started_by": user.display_name if user else None,
                "revision_id": rid if record else None,
                "parent_revision_id": str(job.parent_revision_id) if job.parent_revision_id else None,
                "released": rid == released_id, "latest": rid == latest_id,
                "decision": decision.decision if decision else None,
                "model_id": record.metadata.model_id if record else None,
                "review": {"status": review.status, "error": review.error,
                           "readiness": result.get("readiness"), "flags": len(result.get("flags", []))}
                          if review else None,
            })
        return out

    def session(self, space_id: UUID, session_id: str, principal: Principal) -> dict[str, Any]:
        snap = self.snapshot(space_id, principal)
        session = next((s for s in snap.sessions if s.session_id == session_id), None)
        if session is None:
            raise FlowError(404, f"no session {session_id}")
        if session.user_id != principal.id:
            raise FlowError(403, "Reviewers see the draft, not the conversation that produced it")
        jobs = {j.job_id: j for j in snap.history.jobs}
        turns = [t for t in snap.turns if t.session_id == session_id]
        return {"session": session, "turns": [t.model_dump(mode="json") | {"job": _job_view(jobs.get(t.job_id))}
                                              for t in turns]}

    def my_sessions(self, space_id: UUID, key: str, principal: Principal) -> list[Session]:
        snap = self.snapshot(space_id, principal)
        return [s for s in snap.sessions if s.user_id == principal.id and s.step == key]

    def progress(self, space_id: UUID, job_id: UUID, principal: Principal) -> dict[str, Any]:
        snap = self.snapshot(space_id, principal)
        turn = next((t for t in snap.turns if t.job_id == job_id), None)
        job = next((j for j in snap.history.jobs if j.job_id == job_id), None)
        if turn is None or job is None:
            raise FlowError(404, f"no run {job_id} in this space")
        session = next(s for s in snap.sessions if s.session_id == turn.session_id)
        if session.user_id != principal.id:
            raise FlowError(403, "Only the person who started this run can follow its progress")
        review = snap.reviews.get(str(job.revision_id))
        agent = AGENT_NAMES[job.agent]
        if job.status is JobStatus.QUEUED:
            phase = "Waiting to start"
        elif job.status is JobStatus.RUNNING:
            phase = f"{agent} is drafting"
        elif job.status is JobStatus.SUCCEEDED:
            phase = "Red Team is reviewing the draft" if review is None or review.status == "running" else "Draft ready"
        elif job.status is JobStatus.REFUSED:
            phase = "The agent declined the request"
        else:
            phase = "The run failed"
        end = job.finished_at or now()
        start_at = job.started_at or job.created_at
        return {"job": job.model_dump(mode="json"), "phase": phase, "agent": agent,
                "elapsed_seconds": max(0, int((end - start_at).total_seconds())),
                "done": job.status not in ACTIVE, "revision_id": str(job.revision_id),
                "review_status": review.status if review else None}


def fail_interrupted(store: Store) -> None:
    """At startup: a space's runs and reviews still marked active lost their worker when the API stopped."""
    records = FlowStore(store)
    for space_id in store.list_dirs(store.key("spaces")):
        ledger = records.ledger(space_id)
        for job in ledger.history().jobs:
            if job.status in ACTIVE:
                ledger.put_job(job.model_copy(update={
                    "status": JobStatus.FAILED, "finished_at": now(),
                    "error": "Interrupted: the Workflow API restarted while this run was in progress. Run it again."}))
        for key in store.list_keys(f"{records.base(space_id)}/reviews/"):
            data = store.get_json(key)
            if data and data.get("status") == "running":
                review = Review.model_validate(data)
                records.put_review(UUID(space_id), review.model_copy(update={
                    "status": "failed", "finished_at": now(),
                    "error": "Interrupted: the Workflow API restarted during the Red Team review."}))
