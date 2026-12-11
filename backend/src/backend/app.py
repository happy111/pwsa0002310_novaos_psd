"""Workflow API (spec D11): health, the Reference Library, runs and uploads, the two agent steps with
their gates, plus the built UI.

Run with `uv run --project backend uvicorn --factory backend.app:create_app --port 8000`, beside the agents
(`PORT=8081 HOST=127.0.0.1 uv run --project agent python -m agent.behavior_gap.app`, and `agent.five_whys.app` on 8082).
"""

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

import boto3
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.behavior_gap.schemas import BehaviorGapResult, FileLabel
from agent.five_whys.schemas import EvidenceType, FiveWhysResult
from agent.tools.doc_extraction import REQUIRED_TOOLS, DocumentExtraction, ExtractionUnavailable
from agent.tools.doc_extraction_stub import STUB_COMPONENT, StubDocumentExtraction
from agent.tools.reference_library import SLOTS, SLOTS_BY_ID
from agent.tools.registry import ComponentUnavailable, ResolvedComponent, resolve_mcp_component
from backend import behavior_gap, five_whys
from backend.agent_runs import ACTIVE, JobStatus, Ledger, RequestError, execute, now
from backend.config import Settings
from backend.flow.routes import flow_router
from backend.flow.service import fail_interrupted
from backend.identity import PUBLIC_PATHS, Principal, current_principal, principal_for
from backend.ingest import FileRecord, Ingest, UnsupportedFile, check_pmr_type, file_type_for, run_files
from backend.invoke import AgentInvoker, LocalAgentInvoker
from backend.state import Agent, Decision, DecisionKind, TransitionError, check_decision
from backend.store import AlreadyExists, Store


class NewRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200, pattern=r"\S")
    brand: str = Field(min_length=1, max_length=200, pattern=r"\S")


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: DecisionKind
    # No SSO in the PoC: the reviewer types their name (spec NFR-2).
    approver_name: str
    comment: str = ""
    checklist: list[str] = Field(default_factory=list)


class RunRecord(BaseModel):
    """A run's run.json. Written once when the run is created."""

    run_id: uuid.UUID
    name: str
    brand: str
    created_at: datetime
    created_by: str


@dataclass
class Services:
    settings: Settings
    s3: Any
    store: Store
    control: Any = None  # bedrock-agentcore-control client
    extraction: DocumentExtraction | None = None
    component: ResolvedComponent | None = None
    unavailable_reason: str | None = "not checked yet"
    storage_error: str | None = None
    invoker: AgentInvoker = field(default_factory=LocalAgentInvoker)

    async def connect(self) -> None:
        """Resolve Document Extraction from the registry and check its gateway (D7, AC-13)."""
        s = self.settings
        if s.extraction_mode == "stub":
            # No DRA 66 gateway and no registry: stand in for both, and say so on /api/health.
            self.component = self.component or STUB_COMPONENT
            self.extraction = self.extraction or StubDocumentExtraction(s3_client=self.s3)
            self.unavailable_reason = None
            return
        try:
            self.control = self.control or boto3.client("bedrock-agentcore-control", region_name=s.region)
            self.component = await asyncio.to_thread(
                resolve_mcp_component, self.control, s.registry_name, s.extraction_record, REQUIRED_TOOLS
            )
            if self.extraction is None:
                self.extraction = await asyncio.to_thread(
                    DocumentExtraction.for_gateway,
                    s.extraction_gateway_id,
                    s.region,
                    control_client=self.control,
                    target=s.extraction_target,
                    s3_client=self.s3,
                )
            await self.extraction.check_tools()
            self.unavailable_reason = None
        except (ComponentUnavailable, ExtractionUnavailable) as exc:
            self.unavailable_reason = str(exc)
        except Exception as exc:
            self.unavailable_reason = f"could not check Document Extraction: {exc}"

    def check_storage(self) -> None:
        try:
            self.store.put_json(self.store.key("health", "workflow-api.json"), {"started_at": datetime.now(UTC)})
            self.storage_error = None
        except Exception as exc:
            self.storage_error = str(exc)

    def ingest(self) -> Ingest:
        if self.unavailable_reason or self.component is None or self.extraction is None:
            raise HTTPException(503, f"Document Extraction is unavailable: {self.unavailable_reason}")
        return Ingest(self.store, self.extraction, self.component)

    def fail_interrupted_jobs(self) -> None:
        """Jobs still queued or running at startup lost their worker when the API stopped; say so."""
        for run_id in self.store.list_dirs(self.store.key("runs")):
            ledger = Ledger(self.store, uuid.UUID(run_id))
            for job in ledger.history().jobs:
                if job.status in ACTIVE:
                    ledger.put_job(job.model_copy(update={
                        "status": JobStatus.FAILED, "finished_at": now(),
                        "error": "Interrupted: the Workflow API restarted while this run was in progress. Start it again.",
                    }))
        fail_interrupted(self.store)  # the same for spaces (spec v0.7 §4.1)


def default_services() -> Services:
    settings = Settings.from_env()
    s3 = boto3.client("s3", region_name=settings.region)
    return Services(settings=settings, s3=s3, store=Store(s3, settings.bucket, settings.prefix))


def _new_version() -> str:
    """Sortable, unique version id for a Reference Library upload."""
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ") + "-" + uuid.uuid4().hex[:6]


def create_app(services: Services | None = None, connect: bool = True) -> FastAPI:
    services = services or default_services()
    store = services.store

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if connect:
            await asyncio.gather(
                services.connect(),
                asyncio.to_thread(services.check_storage),
                asyncio.to_thread(services.fail_interrupted_jobs),
            )
        yield

    app = FastAPI(title="PSD Engine Workflow API", lifespan=lifespan)
    app.state.services = services

    @app.middleware("http")
    async def require_identity(request: Request, call_next):
        """Deny by default (spec D17, AC-15): every /api route except the public ones needs a demo user."""
        path = request.url.path
        if path.startswith("/api/") and path not in PUBLIC_PATHS:
            principal = principal_for(request)
            if principal is None:
                return JSONResponse({"detail": "No identity: sign in as a demo user first"}, status_code=401)
            request.state.principal = principal
        return await call_next(request)

    async def save(folder: str, file_id: str, upload: UploadFile, who: Principal, **meta) -> FileRecord:
        ingest = services.ingest()
        try:
            file_type_for(upload.filename or "")
            if meta.get("evidence_type"):
                check_pmr_type(upload.filename or "")
        except UnsupportedFile as exc:
            raise HTTPException(415, str(exc)) from exc
        return await asyncio.to_thread(
            ingest.save_upload, folder, file_id, upload.filename, upload.file, upload.size or 0, who.display_name, **meta
        )

    def run_or_404(run_id: uuid.UUID) -> dict:
        run = store.get_json(store.key("runs", str(run_id), "run.json"))
        if run is None:
            raise HTTPException(404, f"no run {run_id}")
        return run

    def parsed_or_404(folder: str) -> dict:
        parsed = store.get_json(f"{folder}/parsed.json")
        if parsed is None:
            meta = store.get_json(f"{folder}/meta.json")
            if meta is None:
                raise HTTPException(404, "no such file")
            raise HTTPException(404, f"no parsed text: the file is {meta['status']}")
        return parsed

    @app.get("/api/health")
    async def health(refresh: bool = False) -> dict:
        if refresh:
            await asyncio.gather(services.connect(), asyncio.to_thread(services.check_storage))
        s = services.settings
        agents = ("behavior_gap", "five_whys", "red_team")
        reachable = await asyncio.gather(*(services.invoker.ping(a) for a in agents))
        return {
            "ok": services.unavailable_reason is None and services.storage_error is None,
            "agents": {agent: {"reachable": up} for agent, up in zip(agents, reachable)},
            "extraction": {
                "available": services.unavailable_reason is None,
                "mode": s.extraction_mode,
                "reason": services.unavailable_reason,
                "component": asdict(services.component) if services.component else None,
                "gateway_url": services.extraction.gateway_url if services.extraction else None,
            },
            "storage": {"bucket": s.bucket, "prefix": s.prefix, "writable": services.storage_error is None,
                        "error": services.storage_error},
            "models": {"behavior_gap": s.bg_model_id, "five_whys": s.fw_model_id, "red_team": s.rt_model_id},
            "identity": "demo identity: not authenticated, roles assigned by the server (spec D17)",
        }

    @app.get("/api/reference")
    async def list_reference() -> dict:
        def load() -> list[dict]:
            slots = []
            for slot in SLOTS:
                versions = sorted(store.list_dirs(store.key("reference", slot.slot)), reverse=True)
                records = [store.get_json(store.key("reference", slot.slot, v, "meta.json")) for v in versions]
                slots.append(asdict(slot) | {"versions": [r for r in records if r]})
            return slots

        return {"slots": await asyncio.to_thread(load)}

    @app.post("/api/reference/{slot}", status_code=201)
    async def upload_reference(
        slot: str, background: BackgroundTasks, file: UploadFile = File(...),
        who: Principal = Depends(current_principal),
    ) -> FileRecord:
        if slot not in SLOTS_BY_ID:
            raise HTTPException(404, f"no Reference Library slot {slot}")
        version = _new_version()
        folder = store.key("reference", slot, version)
        record = await save(folder, str(uuid.uuid4()), file, who, slot=slot, version=version)
        background.add_task(services.ingest().extract, folder, record)
        return record

    @app.get("/api/reference/{slot}/{version}/parsed")
    async def reference_parsed(slot: str, version: str) -> dict:
        return await asyncio.to_thread(parsed_or_404, store.key("reference", slot, version))

    @app.post("/api/runs", status_code=201)
    async def create_run(new: NewRun, who: Principal = Depends(current_principal)) -> RunRecord:
        run = RunRecord(run_id=uuid.uuid4(), name=new.name.strip(), brand=new.brand.strip(),
                        created_at=datetime.now(UTC), created_by=who.display_name)
        await asyncio.to_thread(store.put_json, store.key("runs", str(run.run_id), "run.json"), run, create_only=True)
        return run

    @app.get("/api/runs")
    async def list_runs() -> dict:
        def load() -> list[dict]:
            runs = [store.get_json(store.key("runs", run_id, "run.json")) for run_id in store.list_dirs(store.key("runs"))]
            return sorted((r for r in runs if r), key=lambda r: r["created_at"], reverse=True)

        return {"runs": await asyncio.to_thread(load)}

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: uuid.UUID) -> dict:
        def load() -> dict:
            run = run_or_404(run_id)
            history = Ledger(store, run_id).history()
            decisions = {d.revision_id: d for d in history.decisions}
            revisions = [
                r.model_dump(mode="json") | {"decision": decisions[r.revision.revision_id].model_dump(mode="json")
                                             if r.revision.revision_id in decisions else None}
                for r in history.revisions
            ]
            return {
                "run": run,
                "state": history.state,
                "files": [f.model_dump(mode="json") for f in run_files(store, str(run_id))],
                "jobs": [j.model_dump(mode="json") for j in history.jobs],
                "revisions": revisions,
            }

        return await asyncio.to_thread(load)

    async def prepared(prepare, run: dict, start):
        try:
            return await asyncio.to_thread(prepare, store, run, start)
        except RequestError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except TransitionError as exc:  # spec §4: a gate must decide first, or the step is locked (AC-4)
            raise HTTPException(409, str(exc)) from exc

    async def start_behavior_gap(run: dict, start: behavior_gap.StartBehaviorGap, background: BackgroundTasks):
        job, invocation = await prepared(behavior_gap.prepare, run, start)
        background.add_task(execute, store, services.invoker, job, invocation, BehaviorGapResult)
        return job

    async def start_five_whys(run: dict, start: five_whys.StartFiveWhys, background: BackgroundTasks):
        job, invocation = await prepared(five_whys.prepare, run, start)
        background.add_task(execute, store, services.invoker, job, invocation, FiveWhysResult,
                            invocation.input.gap_revision_id)
        return job

    @app.post("/api/runs/{run_id}/behavior-gap", status_code=202)
    async def run_behavior_gap(run_id: uuid.UUID, start: behavior_gap.StartBehaviorGap, background: BackgroundTasks):
        run = await asyncio.to_thread(run_or_404, run_id)
        return await start_behavior_gap(run, start, background)

    @app.post("/api/runs/{run_id}/five-whys", status_code=202)
    async def run_five_whys(run_id: uuid.UUID, start: five_whys.StartFiveWhys, background: BackgroundTasks):
        run = await asyncio.to_thread(run_or_404, run_id)
        return await start_five_whys(run, start, background)

    @app.post("/api/runs/{run_id}/revisions/{revision_id}/decision", status_code=201)
    async def decide(run_id: uuid.UUID, revision_id: uuid.UUID, body: DecisionRequest, background: BackgroundTasks):
        """A gate decision (R-LC-3, AC-8). Written once; `request_changes` starts the next revision (§4), and
        approving a 5 Whys revision ends the run (R-LC-4): nothing downstream is called."""
        run = await asyncio.to_thread(run_or_404, run_id)
        ledger = Ledger(store, run_id)
        history = await asyncio.to_thread(ledger.history)
        try:
            check_decision(history.refs, history.decisions, revision_id)
        except TransitionError as exc:
            raise HTTPException(404 if exc.code == "unknown_revision" else 409, str(exc)) from exc
        try:
            decision = Decision(revision_id=revision_id, decision=body.decision, approver_id=body.approver_name.strip(),
                                timestamp=now(), comment=body.comment.strip(), checklist=body.checklist)
        except ValidationError as exc:
            raise HTTPException(422, "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())) from exc
        try:
            await asyncio.to_thread(ledger.put_decision, decision)
        except AlreadyExists as exc:
            raise HTTPException(409, "this revision already has a decision") from exc

        job, job_error = None, None
        revision = history.revision(revision_id)
        if decision.decision is DecisionKind.REQUEST_CHANGES:
            try:
                if revision.revision.agent is Agent.BEHAVIOR_GAP:
                    job = await start_behavior_gap(run, behavior_gap.follow_up(revision, decision.comment), background)
                else:
                    job = await start_five_whys(run, five_whys.follow_up(revision, decision.comment), background)
            except HTTPException as exc:  # the decision stands; the next revision can be started by hand
                job_error = exc.detail
        return {"decision": decision, "job": job, "job_error": job_error}

    @app.post("/api/runs/{run_id}/files", status_code=201)
    async def upload_run_file(
        run_id: uuid.UUID, background: BackgroundTasks, file: UploadFile = File(...),
        label: FileLabel = Form(FileLabel.OTHER), evidence_type: EvidenceType | None = Form(None),
        study_id: str | None = Form(None), who: Principal = Depends(current_principal),
    ) -> FileRecord:
        """SoG material carries a label; PMR for the 5 Whys carries an evidence type and a study (spec §6.2)."""
        await asyncio.to_thread(run_or_404, run_id)
        if evidence_type and not (study_id or "").strip():
            raise HTTPException(422, "a PMR file needs its study id")
        file_id = str(uuid.uuid4())
        folder = store.key("runs", str(run_id), "files", file_id)
        meta = {"evidence_type": evidence_type, "study_id": study_id.strip()} if evidence_type else {"label": label}
        record = await save(folder, file_id, file, who, **meta)
        background.add_task(services.ingest().extract, folder, record)
        return record

    @app.get("/api/runs/{run_id}/files/{file_id}/parsed")
    async def run_file_parsed(run_id: uuid.UUID, file_id: uuid.UUID) -> dict:
        return await asyncio.to_thread(parsed_or_404, store.key("runs", str(run_id), "files", str(file_id)))

    app.include_router(flow_router(services))

    if services.settings.web_dist.is_dir():
        app.mount("/", StaticFiles(directory=services.settings.web_dist, html=True), name="web")
    return app
