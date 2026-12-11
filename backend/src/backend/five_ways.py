"""Starting 5 Whys runs and the run that follows a Gate 2 change request (spec §4, §6).

A 5 Whys run analyses one gap of the revision Gate 1 approved (R-LC-1; `gap_id`, spec §6.2). The
check that the revision is approved is the state machine's (AC-4); this module adds the rest: the gap
exists, the PMR has extracted, and an iteration carries the previous tree.
"""

import uuid
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.behavior_gap.schemas import Gap
from agent.five_whys.schemas import FiveWhysInvocation, FiveWhysOutput
from backend.agent_runs import JobRecord, JobStatus, Ledger, RequestError, RevisionRecord, latest_knowledge, now, validation_message
from backend.behavior_gap import usable
from backend.ingest import run_files
from backend.state import Agent, check_start_five_whys
from backend.store import Store


class StartFiveWhys(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gap_revision_id: UUID
    gap_id: UUID
    why_question: str
    customer_segment: str
    # Which PMR files to use; default every PMR file that extracted.
    pmr_file_ids: list[str] | None = None
    team_hypotheses: list[str] = Field(default_factory=list)
    iteration_instruction: str | None = None


def prepare(store: Store, run: dict, start: StartFiveWhys) -> tuple[JobRecord, FiveWhysInvocation]:
    """Check the lifecycle and build the job and the agent payload. Blocking: call from a thread."""
    ledger = Ledger(store, uuid.UUID(run["run_id"]))
    history = ledger.history()
    if history.active_job(Agent.FIVE_WHYS):
        raise RequestError(409, "a 5 Whys run is already in progress")
    prior = check_start_five_whys(history.refs, history.decisions, start.gap_revision_id)  # 409, AC-4
    gaps = history.revision(start.gap_revision_id).output["gaps"]
    gap = next((g for g in gaps if g["gap_id"] == str(start.gap_id)), None)
    if gap is None:
        raise RequestError(422, f"no gap {start.gap_id} in the approved revision")
    pmr = [f for f in run_files(store, run["run_id"]) if f.evidence_type is not None]
    files = usable(pmr, start.pmr_file_ids)
    try:
        invocation = FiveWhysInvocation(
            input={
                "run_id": run["run_id"],
                "gap_revision_id": start.gap_revision_id,
                "gap_id": start.gap_id,
                "why_question": start.why_question,
                "customer_segment": start.customer_segment,
                "pmr_files": [{"s3_uri": f.s3_uri, "study_id": f.study_id, "file_type": f.file_type,
                               "evidence_type": f.evidence_type} for f in files],
                "team_hypotheses": [h.strip() for h in start.team_hypotheses if h.strip()],
                "iteration_instruction": start.iteration_instruction,
                "prior_revision_id": prior,
            },
            revision_id=uuid.uuid4(),
            knowledge=latest_knowledge(store, "five_whys"),
            gap=Gap.model_validate(gap),
            prior_output=FiveWhysOutput.model_validate(history.revision(prior).output) if prior else None,
        )
    except ValidationError as exc:  # e.g. no PMR file yet
        raise RequestError(422, validation_message(exc)) from exc
    job = JobRecord(job_id=uuid.uuid4(), agent=Agent.FIVE_WHYS, status=JobStatus.QUEUED,
                    revision_id=invocation.revision_id, parent_revision_id=prior, created_at=now())
    ledger.put_job(job)
    return job, invocation


def follow_up(previous: RevisionRecord, comment: str) -> StartFiveWhys:
    """The next run after Gate 2 asks for changes (spec §4): the same gap and evidence, iterating on the
    previous tree with the comment as the instruction. PMR files uploaded since are included."""
    request = previous.input["input"]
    return StartFiveWhys(
        gap_revision_id=request["gap_revision_id"],
        gap_id=request["gap_id"],
        why_question=request["why_question"],
        customer_segment=request["customer_segment"],
        pmr_file_ids=None,
        team_hypotheses=request["team_hypotheses"],
        iteration_instruction=comment.strip(),
    )
