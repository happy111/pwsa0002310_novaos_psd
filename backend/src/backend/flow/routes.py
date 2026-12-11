"""HTTP routes for the strategy flow (strategy flow spec §12, adapted to spaces).

Every route needs a demo user (the middleware in backend/src/backend/app.py answers 401 first) and checks the
caller's role in `Flow` (403). Paths are per space, so nothing crosses spaces (§10 rule 7).

| Purpose                               | Route                                                          | Who            |
|---------------------------------------|----------------------------------------------------------------|----------------|
| Demo users (sign-in screen)           | GET  /api/demo-users                                           | public         |
| Who am I                              | GET  /api/me                                                   | any demo user  |
| Spaces                                | GET, POST /api/spaces                                          | members; ipst  |
| Thread state: components, steps, tasks | GET  /api/spaces/{id}/state                                    | members        |
| Space evidence                        | GET, POST /api/spaces/{id}/files, GET .../files/{fid}/parsed   | members        |
| Save a human step                     | PUT  /api/spaces/{id}/steps/{key}/text                         | step owner     |
| Release a human step or 5 Whys draft  | POST /api/spaces/{id}/steps/{key}/release                      | step owner     |
| Re-check a stale gated step           | POST /api/spaces/{id}/steps/{key}/recheck                      | step owner     |
| Pre-flight                            | POST /api/spaces/{id}/steps/{key}/preflight                    | members        |
| Run an agent step                     | POST /api/spaces/{id}/steps/{key}/run                          | step owner     |
| My conversations on a step            | GET  /api/spaces/{id}/steps/{key}/sessions                     | step owner     |
| A conversation / a follow-up turn     | GET, POST /api/spaces/{id}/sessions/{sid}[/turns]              | session owner  |
| Live progress of a run                | GET  /api/spaces/{id}/jobs/{job_id}/progress                   | session owner  |
| A draft (output and sources only)     | GET  /api/spaces/{id}/drafts/{revision_id}                     | members        |
| Gate decision                         | POST /api/spaces/{id}/steps/{key}/decision                     | gate decider   |
| Decision log                          | GET  /api/spaces/{id}/decisions                                | members        |
"""

import asyncio
import uuid
from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile

from agent.behavior_gap.schemas import FileLabel
from agent.five_whys.schemas import EvidenceType
from backend.flow.service import DecisionRequest, Flow, FlowError, NewSpace, ReleaseRequest, SaveText, StepInputs
from backend.identity import DEMO_USERS, Principal, current_principal, describe
from backend.ingest import FileRecord, UnsupportedFile, check_pmr_type, file_type_for
from backend.samples import SAMPLES, TEXT_SAMPLES, add_sample


def flow_router(services) -> APIRouter:
    """`services` is the app's Services: its store, invoker and Document Extraction."""
    flow = Flow(services.store, services.invoker)
    router = APIRouter(prefix="/api")

    async def call(fn: Callable, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except FlowError as exc:
            raise HTTPException(exc.status, {"message": str(exc), "missing": exc.missing} if exc.missing
                                else str(exc)) from exc

    @router.get("/demo-users")
    async def demo_users() -> dict:
        return {"users": [describe(u) for u in DEMO_USERS],
                "note": "Demo identity: not authenticated. Roles are assigned by the server."}

    @router.get("/me")
    async def me(who: Principal = Depends(current_principal)) -> dict:
        return describe(who)

    @router.get("/spaces")
    async def list_spaces(who: Principal = Depends(current_principal)) -> dict:
        return {"spaces": await call(flow.list_spaces, who)}

    @router.post("/spaces", status_code=201)
    async def create_space(new: NewSpace, who: Principal = Depends(current_principal)):
        return await call(flow.create_space, new, who)

    @router.get("/spaces/{space_id}/state")
    async def state(space_id: UUID, who: Principal = Depends(current_principal)) -> dict:
        return await call(flow.state, space_id, who)

    # --- evidence ----------------------------------------------------------------------------------

    @router.get("/spaces/{space_id}/files")
    async def list_files(space_id: UUID, who: Principal = Depends(current_principal)) -> dict:
        await call(flow.snapshot, space_id, who)
        return {"files": await asyncio.to_thread(flow.records.files, space_id)}

    @router.post("/spaces/{space_id}/files", status_code=201)
    async def upload(
        space_id: UUID, background: BackgroundTasks, file: UploadFile = File(...),
        label: FileLabel = Form(FileLabel.OTHER), evidence_type: EvidenceType | None = Form(None),
        study_id: str | None = Form(None), who: Principal = Depends(current_principal),
    ) -> FileRecord:
        """SoG evidence carries a label; PMR carries an evidence type and a study (spec §6.2)."""
        await call(flow.snapshot, space_id, who)
        ingest = services.ingest()
        try:
            file_type_for(file.filename or "")
            if evidence_type:
                check_pmr_type(file.filename or "")
        except UnsupportedFile as exc:
            raise HTTPException(415, str(exc)) from exc
        if evidence_type and not (study_id or "").strip():
            raise HTTPException(422, "a PMR file needs its study id")
        file_id = str(uuid.uuid4())
        folder = f"{flow.records.base(space_id)}/files/{file_id}"
        meta = {"evidence_type": evidence_type, "study_id": study_id.strip()} if evidence_type else {"label": label}
        record = await asyncio.to_thread(ingest.save_upload, folder, file_id, file.filename, file.file,
                                         file.size or 0, who.display_name, **meta)
        background.add_task(ingest.extract, folder, record)
        return record

    @router.get("/samples")
    async def samples(who: Principal = Depends(current_principal)) -> dict:
        """Sample evidence a space can add without Document Extraction, and sample text for written steps
        (backend/src/backend/samples.py)."""
        return {"samples": [s.describe() for s in SAMPLES.values()], "texts": [t.describe() for t in TEXT_SAMPLES]}

    @router.post("/spaces/{space_id}/files/samples/{sample_id}", status_code=201)
    async def add_sample_file(space_id: UUID, sample_id: str, who: Principal = Depends(current_principal)) -> FileRecord:
        """Add a sample as a ready file. Adding one the space already has returns that file."""
        await call(flow.snapshot, space_id, who)
        sample = SAMPLES.get(sample_id)
        if sample is None:
            raise HTTPException(404, f"no sample named {sample_id}")
        existing = next((f for f in await asyncio.to_thread(flow.records.files, space_id)
                         if f.filename == sample.filename), None)
        if existing is not None:
            return existing
        file_id = str(uuid.uuid4())
        folder = f"{flow.records.base(space_id)}/files/{file_id}"
        return await asyncio.to_thread(add_sample, services.store, folder, file_id, sample, who.display_name)

    @router.get("/spaces/{space_id}/files/{file_id}/parsed")
    async def parsed(space_id: UUID, file_id: UUID, who: Principal = Depends(current_principal)) -> dict:
        await call(flow.snapshot, space_id, who)
        data = await asyncio.to_thread(services.store.get_json, f"{flow.records.base(space_id)}/files/{file_id}/parsed.json")
        if data is None:
            raise HTTPException(404, "no parsed text for this file")
        return data

    # --- steps -------------------------------------------------------------------------------------

    @router.put("/spaces/{space_id}/steps/{key}/text")
    async def save_text(space_id: UUID, key: str, body: SaveText, who: Principal = Depends(current_principal)):
        return await call(flow.save_text, space_id, key, body, who)

    @router.post("/spaces/{space_id}/steps/{key}/release", status_code=201)
    async def release(space_id: UUID, key: str, body: ReleaseRequest, who: Principal = Depends(current_principal)):
        return await call(flow.release, space_id, key, body, who)

    @router.post("/spaces/{space_id}/steps/{key}/recheck", status_code=201)
    async def recheck(space_id: UUID, key: str, who: Principal = Depends(current_principal)):
        return await call(flow.recheck, space_id, key, who)

    @router.post("/spaces/{space_id}/steps/{key}/preflight")
    async def preflight(space_id: UUID, key: str, body: StepInputs, session_id: str | None = None,
                        who: Principal = Depends(current_principal)) -> dict:
        missing = await call(flow.check_inputs, space_id, key, body, who, session_id)
        return {"ok": not missing, "missing": missing}

    @router.post("/spaces/{space_id}/steps/{key}/run", status_code=202)
    async def run(space_id: UUID, key: str, body: StepInputs, background: BackgroundTasks,
                  who: Principal = Depends(current_principal)) -> dict:
        session, turn, job, invocation = await call(flow.start, space_id, key, body, who, None)
        background.add_task(flow.execute_turn, space_id, job, invocation)
        return {"session": session, "turn": turn, "job": job}

    @router.get("/spaces/{space_id}/steps/{key}/sessions")
    async def step_sessions(space_id: UUID, key: str, who: Principal = Depends(current_principal)) -> dict:
        return {"sessions": await call(flow.my_sessions, space_id, key, who)}

    @router.get("/spaces/{space_id}/steps/{key}/runs")
    async def step_runs(space_id: UUID, key: str, who: Principal = Depends(current_principal)) -> dict:
        return {"runs": await call(flow.runs, space_id, key, who)}

    @router.get("/spaces/{space_id}/sessions/{session_id}")
    async def session(space_id: UUID, session_id: str, who: Principal = Depends(current_principal)) -> dict:
        return await call(flow.session, space_id, session_id, who)

    @router.post("/spaces/{space_id}/sessions/{session_id}/turns", status_code=202)
    async def turn(space_id: UUID, session_id: str, body: StepInputs, background: BackgroundTasks,
                   who: Principal = Depends(current_principal)) -> dict:
        snap = await call(flow.snapshot, space_id, who)
        own = next((s for s in snap.sessions if s.session_id == session_id), None)
        if own is None:
            raise HTTPException(404, f"no session {session_id}")
        session, turn, job, invocation = await call(flow.start, space_id, own.step, body, who, session_id)
        background.add_task(flow.execute_turn, space_id, job, invocation)
        return {"session": session, "turn": turn, "job": job}

    @router.get("/spaces/{space_id}/jobs/{job_id}/progress")
    async def progress(space_id: UUID, job_id: UUID, who: Principal = Depends(current_principal)) -> dict:
        return await call(flow.progress, space_id, job_id, who)

    @router.get("/spaces/{space_id}/drafts/{revision_id}")
    async def draft(space_id: UUID, revision_id: UUID, who: Principal = Depends(current_principal)) -> dict:
        return await call(flow.draft, space_id, revision_id, who)

    @router.post("/spaces/{space_id}/steps/{key}/decision", status_code=201)
    async def decide(space_id: UUID, key: str, body: DecisionRequest, who: Principal = Depends(current_principal)):
        return await call(flow.decide, space_id, key, body, who)

    @router.get("/spaces/{space_id}/decisions")
    async def decisions(space_id: UUID, who: Principal = Depends(current_principal)) -> dict:
        return {"decisions": await call(flow.decisions, space_id, who)}

    return router
