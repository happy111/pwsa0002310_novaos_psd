"""Agent runs and gate decisions for one run (spec §4).

Layout under runs/<run_id>/ (plan §3.4):
    jobs/<job_id>.json                      queued -> running -> succeeded | failed (updated as it runs)
    revisions/<revision_id>/revision.json   write-once: the agent's input, output and run metadata
    revisions/<revision_id>/decision.json   write-once: the gate decision on that revision

A job becomes a revision only when the agent returns a valid output, so a failed or refused job leaves
the run's state exactly as it was and the step can simply be started again.
"""

import asyncio
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from agent.common import KnowledgeRef, RunMetadata
from agent.tools.reference_library import knowledge_slots
from agent.tools.telemetry import span
from backend.invoke import AgentInvoker
from backend.state import Agent, Decision, Revision, RunState, derive_state
from backend.store import Store


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # The agent declined the request with a fixed reply (FW-9); kept in `message`.
    REFUSED = "refused"


ACTIVE = (JobStatus.QUEUED, JobStatus.RUNNING)


class JobRecord(BaseModel):
    job_id: UUID
    agent: Agent
    status: JobStatus
    # The revision this job creates when it succeeds, and the revision it follows.
    revision_id: UUID
    parent_revision_id: UUID | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    message: str | None = None


class RevisionRecord(BaseModel):
    revision: Revision
    input: dict[str, Any]
    output: dict[str, Any]
    metadata: RunMetadata


class History(BaseModel):
    revisions: list[RevisionRecord]
    decisions: list[Decision]
    jobs: list[JobRecord]

    @property
    def refs(self) -> list[Revision]:
        return [r.revision for r in self.revisions]

    @property
    def state(self) -> RunState | None:
        return derive_state(self.refs, self.decisions)

    def active_job(self, agent: Agent) -> JobRecord | None:
        return next((j for j in self.jobs if j.agent is agent and j.status in ACTIVE), None)

    def revision(self, revision_id: UUID) -> RevisionRecord | None:
        return next((r for r in self.revisions if r.revision.revision_id == revision_id), None)


def now() -> datetime:
    return datetime.now(UTC)


class Ledger:
    """Reads and writes one run's jobs, revisions and decisions. Blocking: call from a thread.

    `base` stores them somewhere other than runs/<run_id>; a space keeps its agent drafts under
    spaces/<space_id>/ this way (spec D18).
    """

    def __init__(self, store: Store, run_id: UUID, base: str | None = None) -> None:
        self.store = store
        self.base = base or store.key("runs", str(run_id))

    def history(self) -> History:
        revisions, decisions = [], []
        for rid in self.store.list_dirs(f"{self.base}/revisions"):
            record = self.store.get_json(f"{self.base}/revisions/{rid}/revision.json")
            if record:
                revisions.append(RevisionRecord.model_validate(record))
            decision = self.store.get_json(f"{self.base}/revisions/{rid}/decision.json")
            if decision:
                decisions.append(Decision.model_validate(decision))
        jobs = [self.store.get_json(k) for k in self.store.list_keys(f"{self.base}/jobs/") if k.endswith(".json")]
        return History(
            revisions=sorted(revisions, key=lambda r: r.revision.created_at),
            decisions=decisions,
            jobs=sorted((JobRecord.model_validate(j) for j in jobs if j), key=lambda j: j.created_at),
        )

    def put_job(self, job: JobRecord) -> None:
        self.store.put_json(f"{self.base}/jobs/{job.job_id}.json", job)

    def put_revision(self, record: RevisionRecord) -> None:
        self.store.put_json(f"{self.base}/revisions/{record.revision.revision_id}/revision.json", record, create_only=True)

    def put_decision(self, decision: Decision) -> None:
        self.store.put_json(f"{self.base}/revisions/{decision.revision_id}/decision.json", decision, create_only=True)


class RequestError(Exception):
    """The request cannot start a run. `status` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def validation_message(exc) -> str:
    return "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())


def latest_knowledge(store: Store, agent: str) -> list[KnowledgeRef]:
    """The newest usable version of each of the agent's knowledge sources; missing ones are skipped."""
    refs = []
    for slot in knowledge_slots(agent):
        for version in sorted(store.list_dirs(store.key("reference", slot.slot)), reverse=True):
            folder = store.key("reference", slot.slot, version)
            meta = store.get_json(f"{folder}/meta.json")
            if meta and meta["status"] in ("ready", "partial"):
                refs.append(KnowledgeRef(slot=slot.slot, title=slot.title, version=version,
                                         parsed_s3_uri=store.uri(f"{folder}/parsed.json")))
                break
    return refs


async def execute(
    store: Store, invoker: AgentInvoker, job: JobRecord, invocation: BaseModel, result_model: type[BaseModel],
    gap_revision_id: UUID | None = None,
    base: str | None = None,
) -> None:
    """Run the agent for a prepared job and record the outcome. Never raises: failures land on the job.
    `base` is where the run's records live, as for `Ledger`."""
    run_id = invocation.input.run_id
    ledger = Ledger(store, run_id, base)
    job = job.model_copy(update={"status": JobStatus.RUNNING, "started_at": now()})
    await asyncio.to_thread(ledger.put_job, job)
    payload = invocation.model_dump(mode="json")
    with span(f"workflow.{job.agent}", run_id=str(run_id), revision_id=str(job.revision_id)):
        try:
            response = await invoker.invoke(job.agent, payload, session_id=f"{run_id}-{job.agent}")
            if "refusal" in response:
                job = job.model_copy(update={"status": JobStatus.REFUSED, "finished_at": now(),
                                             "message": response["refusal"]})
            elif "error" in response:
                raise RuntimeError(f"{response['error'].get('code')}: {response['error'].get('message')}")
            else:
                result = result_model.model_validate(response["result"])
                record = RevisionRecord(
                    revision=Revision(revision_id=job.revision_id, agent=job.agent, created_at=now(),
                                      parent_revision_id=job.parent_revision_id, gap_revision_id=gap_revision_id),
                    input=payload,
                    output=result.output.model_dump(mode="json"),
                    metadata=result.metadata,
                )
                await asyncio.to_thread(ledger.put_revision, record)
                job = job.model_copy(update={"status": JobStatus.SUCCEEDED, "finished_at": now()})
        except Exception as exc:
            job = job.model_copy(update={"status": JobStatus.FAILED, "finished_at": now(),
                                         "error": f"{type(exc).__name__}: {exc}"[:2000]})
    await asyncio.to_thread(ledger.put_job, job)
