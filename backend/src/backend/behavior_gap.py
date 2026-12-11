"""Starting Behavior Gap runs and the run that follows a Gate 1 change request (spec §4, §5).

The Workflow API, not the agent, decides whether a run may start (D2). A start request becomes a job;
`agent_runs.execute` calls the agent and, only on a valid output, writes the revision.
"""

import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.behavior_gap.schemas import USER_REQUEST_MAX_CHARS, BehaviorGapInvocation
from backend.agent_runs import JobRecord, JobStatus, Ledger, RequestError, RevisionRecord, latest_knowledge, now, validation_message
from backend.ingest import FileRecord, FileStatus, run_files
from backend.state import Agent, check_start_behavior_gap
from backend.store import Store


class StartBehaviorGap(BaseModel):
    """What the UI sends to start a Behavior Gap run. Brand and file details come from the run itself."""

    model_config = ConfigDict(extra="forbid")

    mode: str
    user_request: str = ""
    # Which SoG material files to use; default every one that extracted.
    file_ids: list[str] | None = None
    existing_gaps: list[str] = Field(default_factory=list)
    sog_handoff: dict[str, Any] | None = None


def usable(files: list[FileRecord], wanted: list[str] | None) -> list[FileRecord]:
    """The files to give an agent: the ones asked for (default all), once every one has extracted."""
    if wanted is not None:
        by_id = {f.file_id: f for f in files}
        unknown = [i for i in wanted if i not in by_id]
        if unknown:
            raise RequestError(422, f"unknown file ids: {', '.join(unknown)}")
        files = [by_id[i] for i in wanted]
    if any(f.status is FileStatus.EXTRACTING for f in files):
        raise RequestError(409, "some files are still being extracted; start the run when they are ready")
    return [f for f in files if f.status in (FileStatus.READY, FileStatus.PARTIAL)]


def prepare(store: Store, run: dict, start: StartBehaviorGap) -> tuple[JobRecord, BehaviorGapInvocation]:
    """Check the lifecycle and build the job and the agent payload. Blocking: call from a thread."""
    ledger = Ledger(store, uuid.UUID(run["run_id"]))
    history = ledger.history()
    if history.active_job(Agent.BEHAVIOR_GAP):
        raise RequestError(409, "a Behavior Gap run is already in progress")
    parent = check_start_behavior_gap(history.refs, history.decisions)  # TransitionError -> 409
    sog_material = [f for f in run_files(store, run["run_id"]) if f.evidence_type is None]
    files = usable(sog_material, start.file_ids)
    try:
        invocation = BehaviorGapInvocation(
            input={
                "run_id": run["run_id"],
                "mode": start.mode,
                "brand": run["brand"],
                "user_request": start.user_request,
                "files": [{"s3_uri": f.s3_uri, "file_type": f.file_type, "label": f.label or "other"} for f in files],
                "existing_gaps": start.existing_gaps,
                "sog_handoff": start.sog_handoff,
            },
            revision_id=uuid.uuid4(),
            knowledge=latest_knowledge(store, "behavior_gap"),
        )
    except ValidationError as exc:  # e.g. mode `refresh` (AC-12), or no inputs at all
        raise RequestError(422, validation_message(exc)) from exc
    job = JobRecord(job_id=uuid.uuid4(), agent=Agent.BEHAVIOR_GAP, status=JobStatus.QUEUED,
                    revision_id=invocation.revision_id, parent_revision_id=parent, created_at=now())
    ledger.put_job(job)
    return job, invocation


def follow_up(previous: RevisionRecord, comment: str) -> StartBehaviorGap:
    """The next run after Gate 1 asks for changes (spec §4): refine the previous gaps with the comment.

    The comment often answers the previous draft's clarifying questions, so those go along with it.
    It uses the run's extracted files as they are now, so a file uploaded since then is included.
    """
    gaps = [g["gap_statement"] for g in previous.output["gaps"]]
    questions = previous.output.get("clarifying_questions") or []
    request = f"Reviewer feedback on the previous draft (Gate 1 asked for changes):\n{comment.strip()}"
    if questions:
        request += "\n\nThe previous draft asked:\n" + "\n".join(f"- {q}" for q in questions)
    return StartBehaviorGap(
        mode="refine" if gaps else "write",
        user_request=request[:USER_REQUEST_MAX_CHARS],
        file_ids=None,
        existing_gaps=gaps,
        sog_handoff=previous.input["input"].get("sog_handoff"),
    )
