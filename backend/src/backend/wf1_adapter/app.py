"""Serves Ankit's UI (psd_engine_wf1, app/web) and answers its /api/* from our Workflow API
(docs/wf1-frontend-adapter.md). Run: uv run --project backend uvicorn --factory backend.wf1_adapter.app:create_app --port 8090"""

import asyncio
import base64
import binascii
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.wf1_adapter import mapping
from backend.wf1_adapter.backend import Backend, BackendError, demo_user
from backend.wf1_adapter.config import Settings

log = logging.getLogger("uvicorn.error")
STATIC = Path(__file__).parent / "static"
ALL_LIB = "library:all"
MORE_BRANCHES = "Add more branches where the evidence supports them."
OFF = "This is not part of the PSD pilot backend yet."
ACTIVE = ("queued", "running")


def off(detail: str = OFF) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=409)


def why_question(gap: dict) -> str:
    """The why question for a released gap when none was typed: the gap's wording, unchanged."""
    return f"Why does this behavior happen: {str(gap.get('statement') or '').strip().rstrip('.')}?"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Memory:
    """What our backend has no record of (§1): conversations with no turn yet, attachments per
    conversation, progress tokens. A restart forgets it."""

    local: dict[str, dict] = field(default_factory=dict)  # local session id -> {agent, role, created_at, backend_id}
    alias: dict[str, str] = field(default_factory=dict)  # our session id -> local session id
    attachments: dict[str, list[dict]] = field(default_factory=dict)  # session id (either) -> attachments
    tokens: dict[str, dict] = field(default_factory=dict)  # progress token -> {user, space, job_id}
    whys_inputs: dict[str, dict] = field(default_factory=dict)  # 5 Whys revision id -> {gap_id, evidence_ids}
    spaces: dict[str, tuple[str, float]] = field(default_factory=dict)  # user -> (space id, when it was looked up)
    chosen: str | None = None  # the space the Strategy owner opened from the space menu; None is the newest
    drafts: dict[str, dict] = field(default_factory=dict)  # revision id -> draft view, once its review is over
    owners: dict[str, str] = field(default_factory=dict)  # revision id -> our session id that drafted it
    scanned: set[tuple[str | None, str]] = field(default_factory=set)  # (user, revision id) already looked for
    model: str | None = None  # our Behavior Gap model id, from /api/health

    def key(self, sid: str) -> str:
        return self.alias.get(sid, sid)


def create_app(settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    mem = Memory()
    template = json.loads(settings.state_template.read_text())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # trust_env off: the Studio proxy variables would send calls to our own API through the proxy.
        async with httpx.AsyncClient(base_url=settings.api_url, timeout=60, transport=transport, trust_env=False) as client:
            app.state.backend = Backend(client)
            yield

    app = FastAPI(title="PSD Engine: wf1 UI adapter", lifespan=lifespan)

    @app.exception_handler(BackendError)
    async def backend_error(request: Request, exc: BackendError) -> JSONResponse:
        log.warning("%s %s -> %s: %s", request.method, request.url.path, exc.status, exc.detail)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    def be(request: Request) -> Backend:
        return request.app.state.backend

    def who(request: Request) -> tuple[str | None, str]:
        role = request.headers.get("X-Demo-User", "")
        return demo_user(role), role

    async def space(request: Request, user: str | None) -> str:
        if settings.space_id:
            return settings.space_id
        # The space opened from the space menu, else the newest, looked up again now and then so a space created in our UI shows here without a restart.
        # Not on every poll: listing reads every space's record.
        known = mem.spaces.get(user)
        if known and time.monotonic() - known[1] < settings.space_refresh_seconds:
            return known[0]
        spaces = (await be(request).get("/api/spaces", user))["spaces"]
        if not spaces:
            raise BackendError(409, "There is no PSD space yet. Create one in the PSD UI first.")
        ids = [s["space_id"] for s in spaces]
        current = mem.chosen if mem.chosen in ids else max(spaces, key=lambda s: s["created_at"])["space_id"]
        mem.spaces[user] = (current, time.monotonic())
        return current

    async def draft(request: Request, user: str | None, sid: str, revision_id: str | None) -> dict | None:
        if not revision_id:
            return None
        if revision_id in mem.drafts:
            return mem.drafts[revision_id]
        view = await be(request).get(f"/api/spaces/{sid}/drafts/{revision_id}", user)
        if (view.get("review") or {}).get("status") not in (None, "running") and view.get("released"):
            mem.drafts[revision_id] = view
        return view

    async def context(request: Request, with_decisions: bool = False) -> dict:
        user, role = who(request)
        sid = await space(request, user)
        base = f"/api/spaces/{sid}"
        calls = [be(request).get(f"{base}/state", user), be(request).get(f"{base}/files", user)]
        if with_decisions:
            calls.append(be(request).get(f"{base}/decisions", user))
        got = await asyncio.gather(*calls)
        ours, files = got[0], got[1]["files"]
        steps = {s["key"]: s for s in ours["steps"]}
        rel = lambda k: ((steps[k].get("release") or {}).get("content") or {}).get("revision_id")  # noqa: E731
        ids = {"gaps": steps["gaps"]["latest_draft_id"], "gaps_released": rel("gaps"),
               "whys": steps["whys"]["latest_draft_id"]}
        views = await asyncio.gather(*(draft(request, user, sid, i) for i in ids.values()))
        return {"user": user, "role": role, "sid": sid, "ours": ours, "steps": steps, "files": files,
                "decisions": got[2]["decisions"] if with_decisions else [], "drafts": dict(zip(ids, views))}

    def index_of(ctx: dict) -> dict[str, str]:
        index = mapping.uri_index(ctx["files"])
        for d in ctx["drafts"].values():
            index |= mapping.uri_index([], d)
        return index

    def approved(ctx: dict) -> list[dict]:
        d = ctx["drafts"]
        return mapping.released_gaps(ctx["steps"]["gaps"], d["gaps_released"] or d["gaps"], index_of(ctx))

    async def whys_inputs(request: Request, ctx: dict) -> dict | None:
        """The gap and evidence the latest 5 Whys draft used. Known to the adapter if it started the run;
        otherwise read from the owner's conversation (only the owner may read it)."""
        rid = ctx["steps"]["whys"]["latest_draft_id"]
        if rid and rid not in mem.whys_inputs:
            await owning_session(request, ctx, "whys", rid)
        return mem.whys_inputs.get(rid)

    def remember_turns(detail: dict) -> None:
        backend_id = detail["session"]["session_id"]
        for t in detail["turns"]:
            rid = str(t["revision_id"])
            mem.owners[rid] = backend_id
            if detail["session"]["step"] == "whys":
                mem.whys_inputs[rid] = {"gap_id": (t.get("params") or {}).get("gap_id"),
                                        "evidence_ids": t.get("evidence_ids") or []}

    def run_of(ctx: dict, view: dict, inputs: dict | None) -> dict:
        index = index_of(ctx) | mapping.uri_index([], view)
        if view.get("agent") == "behavior_gap":
            return mapping.run_view(view, mapping.bg_output(view["output"], index), None)
        gap = mapping.whys_gap(approved(ctx), inputs)
        return mapping.run_view(view, mapping.fw_output(view["output"], index, gap, (inputs or {}).get("evidence_ids", [])),
                                None, {"behavior_gap_run_id": ((ctx["steps"]["gaps"].get("release") or {}).get("content") or {}).get("revision_id")})

    async def session_view(request: Request, ctx: dict, detail: dict) -> dict:
        remember_turns(detail)
        runs = {}
        for t in detail["turns"]:
            if (t.get("job") or {}).get("status") == "succeeded":
                view = await draft(request, ctx["user"], ctx["sid"], str(t["revision_id"]))
                runs[str(t["revision_id"])] = run_of(ctx, view, mem.whys_inputs.get(str(t["revision_id"])))
        backend_id = detail["session"]["session_id"]
        agent = mapping.STEP_AGENTS[detail["session"]["step"]]
        local = mem.alias.get(backend_id)
        out = mapping.session(agent, ctx["role"], detail, runs, mem.attachments.get(mem.key(backend_id), []), local)
        # Their UI asks "is this run mine?" by its session id.
        for m in out["messages"]:
            if m.get("run"):
                m["run"]["session_id"] = out["id"]
        return out

    # --- the page ----------------------------------------------------------------------------------

    def page() -> HTMLResponse:
        html = (settings.web_dir / "index.html").read_text()
        # Stamped with each file's change time, so a reload never runs an older pilot.js from the browser's cache.
        v = {n: int((STATIC / n).stat().st_mtime) for n in ("pilot.css", "pilot.js")}
        inject = (f'<link rel="stylesheet" href="wf1/pilot.css?v={v["pilot.css"]}">\n'
                  f'<script src="wf1/pilot.js?v={v["pilot.js"]}"></script>\n')
        html = html.replace('<script src="live.js"></script>', inject + '<script src="live.js"></script>', 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    app.get("/", include_in_schema=False)(page)
    app.get("/index.html", include_in_schema=False)(page)

    # --- read --------------------------------------------------------------------------------------

    @app.get("/api/health")
    async def health(request: Request) -> dict:
        return await be(request).get("/api/health", None)

    @app.get("/api/model")
    async def model(request: Request) -> dict:
        h = await be(request).get("/api/health", None)
        return {"provider": "bedrock", "model": (h.get("models") or {}).get("behavior_gap"), "models": h.get("models")}

    @app.get("/api/state")
    async def state(request: Request) -> dict:
        ctx = await context(request, with_decisions=True)
        st = mapping.state(template, ctx["ours"], ctx["files"], ctx["decisions"], ctx["drafts"],
                           await whys_inputs(request, ctx))
        if mem.model is None:  # read once: the model only changes with a restart of our API
            mem.model = ((await be(request).get("/api/health", None)).get("models") or {}).get("behavior_gap") or ""
        st["model"] = mem.model or None
        # Their UI asks "is this run mine?" by session id; ours carry none, so point them at the viewer's.
        for agent, run in st["runs"].items():
            if agent in mapping.AGENT_STEPS and isinstance(run, dict):
                run["session_id"] = await owning_session(request, ctx, mapping.AGENT_STEPS[agent], run["id"])
        return st

    async def owning_session(request: Request, ctx: dict, step: str, revision_id: str) -> str | None:
        """The viewer's conversation that drafted `revision_id`, as their UI knows it (local id if any). Only the
        step's owner can have one; their conversations are read once and remembered."""
        if ctx["role"] != ctx["steps"][step]["owner"]:
            return None
        if revision_id not in mem.owners and (ctx["user"], revision_id) not in mem.scanned:
            mem.scanned.add((ctx["user"], revision_id))
            for s in (await be(request).get(f"/api/spaces/{ctx['sid']}/steps/{step}/sessions", ctx["user"]))["sessions"]:
                remember_turns(await be(request).get(f"/api/spaces/{ctx['sid']}/sessions/{s['session_id']}", ctx["user"]))
        backend_id = mem.owners.get(revision_id)
        return mem.alias.get(backend_id, backend_id) if backend_id else None

    @app.get("/api/library")
    async def library(request: Request) -> dict:
        user, _ = who(request)
        sid = await space(request, user)
        return mapping.library((await be(request).get(f"/api/spaces/{sid}/files", user))["files"])

    @app.get("/api/runs/{run_id}")
    async def run(run_id: str, request: Request) -> dict:
        ctx = await context(request)
        view = await draft(request, ctx["user"], ctx["sid"], run_id)
        return run_of(ctx, view, mem.whys_inputs.get(run_id))

    @app.get("/api/validations/summary")
    async def validations() -> dict:
        return {"agents": {}, "total": 0}

    # --- conversations -----------------------------------------------------------------------------

    def agent_step(agent: str) -> str:
        if agent not in mapping.AGENT_STEPS:
            raise BackendError(409, f"{agent} is not part of the PSD pilot backend yet. Behavior Gap and 5 Whys are.")
        return mapping.AGENT_STEPS[agent]

    @app.get("/api/agents/{agent}/sessions")
    async def sessions(agent: str, request: Request) -> list[dict]:
        # Our Red Team reviews each draft on its own and has no conversations (spec §6A). Their g1 asks on every
        # render, and an error would make it ask again at once.
        if agent == "red_team":
            return []
        step = agent_step(agent)
        ctx = await context(request)
        ours = (await be(request).get(f"/api/spaces/{ctx['sid']}/steps/{step}/sessions", ctx["user"]))["sessions"]
        out = []
        for s in sorted(ours, key=lambda s: s["created_at"], reverse=True):
            detail = await be(request).get(f"/api/spaces/{ctx['sid']}/sessions/{s['session_id']}", ctx["user"])
            out.append(await session_view(request, ctx, detail))
        for lid, s in mem.local.items():
            if s["agent"] == agent and s["role"] == ctx["role"] and not s["backend_id"]:
                out.insert(0, mapping.local_session(lid, agent, ctx["role"], s["created_at"], mem.attachments.get(lid, [])))
        return out

    @app.post("/api/agents/{agent}/sessions")
    async def new_session(agent: str, request: Request) -> dict:
        agent_step(agent)
        user, role = who(request)
        await space(request, user)
        lid = f"new-{uuid.uuid4().hex[:12]}"
        mem.local[lid] = {"agent": agent, "role": role, "created_at": now(), "backend_id": None}
        return mapping.local_session(lid, agent, role, mem.local[lid]["created_at"], [])

    @app.get("/api/sessions/{sid}")
    async def get_session(sid: str, request: Request) -> dict:
        local = mem.local.get(sid)
        if local and not local["backend_id"]:
            return mapping.local_session(sid, local["agent"], local["role"], local["created_at"], mem.attachments.get(sid, []))
        ctx = await context(request)
        backend_id = local["backend_id"] if local else sid
        detail = await be(request).get(f"/api/spaces/{ctx['sid']}/sessions/{backend_id}", ctx["user"])
        return await session_view(request, ctx, detail)

    @app.post("/api/sessions/{sid}/attachments")
    async def attach(sid: str, request: Request) -> dict:
        body = await request.json()
        agent = await session_agent(request, sid)
        record = await upload(request, body, agent)
        if body.get("scope") != "space":
            mem.attachments.setdefault(mem.key(sid) if sid not in mem.local else sid, []).append(
                {"id": record["id"], "filename": record["filename"], "chars": 0, "pending": True, "n": record["n"]})
        return record

    @app.delete("/api/sessions/{sid}/attachments/{att}")
    async def detach(sid: str, att: str) -> dict:
        """Takes a pending file out of the next turn. The file stays in the space's evidence."""
        key = sid if sid in mem.local else mem.key(sid)
        mem.attachments[key] = [a for a in mem.attachments.get(key, []) if a["id"] != att or not a["pending"]]
        return {"ok": True}

    async def session_agent(request: Request, sid: str) -> str:
        if sid in mem.local:
            return mem.local[sid]["agent"]
        user, _ = who(request)
        detail = await be(request).get(f"/api/spaces/{await space(request, user)}/sessions/{sid}", user)
        return mapping.STEP_AGENTS[detail["session"]["step"]]

    def untagged_pmr(e: BackendError, agent: str) -> BackendError:
        """Their library uploads every file untagged, so our pre-flight calls a PMR file "SoG material" and says to
        untick it. Their UI cannot tag a file, so say where to (doc §5, item 3)."""
        if agent != "five_whys" or "SoG material, not PMR" not in e.detail:
            return e
        return BackendError(422, e.detail + ". 5 Whys cites only files uploaded as PMR, with an evidence type and a "
                                 "study id. Upload it again named PMR_<type>_<study>_<name>, for example "
                                 "PMR_Transcript_S2_interviews.docx, then tick that copy here.")

    async def upload(request: Request, body: dict, agent: str | None) -> dict:
        user, _ = who(request)
        sid = await space(request, user)
        name = str(body.get("filename") or "upload")
        try:
            data = base64.b64decode(body.get("content_base64") or "", validate=True)
        except (binascii.Error, ValueError):
            raise BackendError(422, f"{name} could not be read; try uploading it again") from None
        # doc §4.6: the tags chosen in the tag dialog, else from the name (a PMR_<type>_<study>_ prefix, or a label)
        chosen = mapping.tags_chosen(body.get("tags"))
        form = chosen or mapping.tags_from_name(name)
        if "evidence_type" in form and not form.get("study_id"):
            # Study id left blank in the tag dialog: the file is its own study (change 6, doc §4.6).
            form = form | {"study_id": mapping.study_from_name(name)}
        if agent == "five_whys" and "evidence_type" not in form and chosen:
            raise BackendError(422, f"5 Whys reads PMR files only. Tag {name} as PMR, with its evidence type and study id.")
        if agent == "five_whys" and "evidence_type" not in form:
            if not (settings.pmr_evidence_type and settings.pmr_study_id):
                raise BackendError(422, f"5 Whys reads PMR files, each tagged with an evidence type and a study id. "
                                        f"Rename {name} to start with PMR_<type>_<study>_, for example "
                                        f"PMR_Transcript_S2_{name}, where the type is Transcript, Findings or "
                                        f"Analyst, then attach it again.")
            form = {"evidence_type": settings.pmr_evidence_type, "study_id": settings.pmr_study_id}
        record = await be(request).post(f"/api/spaces/{sid}/files", user, data=form, files={"file": (name, data)})
        files = (await be(request).get(f"/api/spaces/{sid}/files", user))["files"]
        n = next(s["n"] for s in mapping.sources(files) if s["id"] == record["file_id"])
        return {"id": record["file_id"], "n": n, "filename": record["filename"], "status": record["status"],
                "scope": body.get("scope") or "conversation"}

    @app.get("/api/wf1/tags")
    async def suggested_tags(name: str) -> dict:
        """What the tag dialog starts from: the tags the file name gives (doc §4.6), and the choices."""
        return {"tags": mapping.tags_from_name(name), "evidence_types": mapping.EVIDENCE_WORDS,
                "labels": mapping.LABEL_WORDS | {"other": "Other"}}

    @app.get("/api/wf1/files/{file_id}/text")
    async def file_text(file_id: str, request: Request) -> dict:
        """Ours, for pilot.js's "Fill from a file" in the Sources of growth editor (change 25): a space file's
        extraction status and, once extracted, its text, page by page."""
        user, _ = who(request)
        sid = await space(request, user)
        files = (await be(request).get(f"/api/spaces/{sid}/files", user))["files"]
        record = next((f for f in files if f["file_id"] == file_id), None)
        if record is None:
            raise BackendError(404, "That file is not in this space.")
        if record["status"] not in ("ready", "partial"):
            return {"status": record["status"], "error": record.get("error"), "text": None}
        parsed = await be(request).get(f"/api/spaces/{sid}/files/{file_id}/parsed", user)
        text = "\n\n".join(p["text"].strip() for p in parsed["pages"] if p["text"].strip())
        return {"status": record["status"], "error": None, "text": text}

    @app.get("/api/wf1/runs")
    async def run_history(step: str, request: Request) -> dict:
        """Ours, for the Runs panel pilot.js adds to 03 and 04 (conversations are out of the pilot's scope):
        every Behavior Gap (gaps) or 5 Whys (whys) run in the space, newest first, with its Red Team review.
        Any role may read them; never the messages that started them."""
        if step not in mapping.STEP_AGENTS:
            return off(f"{step} has no agent in the PSD pilot backend.")
        user, _ = who(request)
        sid = await space(request, user)
        ours = (await be(request).get(f"/api/spaces/{sid}/steps/{step}/runs", user))["runs"]
        if step == "whys":
            # The branch choice is recorded on the branch step, against the 5 Whys draft it chose from.
            decided = (await be(request).get(f"/api/spaces/{sid}/decisions", user))["decisions"]
            chosen = {d["revision_id"] for d in decided if d["step"] == "branch" and d["decision"] == "select"}
            ours = [r | {"decision": "select"} if not r.get("decision") and r.get("revision_id") in chosen else r
                    for r in ours]
        return {"step": step, "runs": [mapping.history_row(r) for r in ours]}

    @app.get("/api/wf1/runs/{run_id}")
    async def run_detail(run_id: str, request: Request) -> dict:
        """One run of the Runs panel, read-only: its output in their shape and its Red Team review."""
        ctx = await context(request)
        view = await draft(request, ctx["user"], ctx["sid"], run_id)
        step = mapping.AGENT_STEPS.get(view.get("agent"))
        review = view.get("review") or {}
        return {"run": run_of(ctx, view, mem.whys_inputs.get(run_id)),
                "red_team": mapping.rt_run(step, view) if step else None,
                "review": {"status": review.get("status"), "error": review.get("error")} if review else None}

    @app.post("/api/library")
    async def add_to_library(request: Request) -> dict:
        return await upload(request, await request.json(), None) | {"scope": "space"}

    # --- runs --------------------------------------------------------------------------------------

    async def sent_back(request: Request, ctx: dict) -> bool:
        """Whether the latest gap draft had changes requested, so the step is back with its owner (R-FL-9)."""
        step = ctx["steps"]["gaps"]
        if not step["latest_draft_id"] or step["status"] == "at_gate":
            return False
        decided = (await be(request).get(f"/api/spaces/{ctx['sid']}/decisions", ctx["user"]))["decisions"]
        d = mapping.decision_of(decided, "gaps", step["latest_draft_id"])
        return bool(d and d["decision"] == "request_changes")

    @app.post("/api/sessions/{sid}/turns")
    async def turn(sid: str, request: Request) -> dict:
        body = await request.json()
        ctx = await context(request)
        local = mem.local.get(sid)
        backend_id = (local or {}).get("backend_id") if local else sid
        agent = local["agent"] if local else await session_agent(request, sid)
        step = agent_step(agent)
        key = sid if local else mem.key(sid)
        inputs = body.get("inputs") or {}
        text = str(body.get("text") or "").strip()
        pending = [a["id"] for a in mem.attachments.get(key, []) if a.get("pending")]
        files = {f["file_id"]: f for f in ctx["files"]}

        if agent == "five_whys" and inputs.get("more_branches") and not backend_id:
            # "More branches" from a new conversation continues the one that drafted the tree.
            backend_id = await owning_session(request, ctx, "whys", ctx["steps"]["whys"]["latest_draft_id"] or "")
            backend_id = mem.local.get(backend_id, {}).get("backend_id") or backend_id

        new_gap = False
        if agent == "five_whys" and backend_id and inputs.get("gap_n") and not inputs.get("more_branches"):
            # "Run 5 Whys" for another gap than the conversation's tree: each further gap is its own run (spec Q10),
            # not a follow-up on that tree. Its tree becomes the draft Release sends on (change 41).
            gap = next((g for g in approved(ctx) if g["n"] == _int(inputs.get("gap_n"))), None)
            detail = await be(request).get(f"/api/spaces/{ctx['sid']}/sessions/{backend_id}", ctx["user"])
            last_gap = ((detail["turns"][-1].get("params") or {}).get("gap_id")) if detail["turns"] else None
            if gap and last_gap and gap["gap_id"] != last_gap:
                backend_id, new_gap = None, True

        if agent == "behavior_gap" and not backend_id and await sent_back(request, ctx):
            # "Redraft with Behavior Gap" after Request changes (pilot.js sends it from the page): it continues
            # the conversation that drafted the reviewed gaps, so the agent revises them with the comment.
            backend_id = await owning_session(request, ctx, "gaps", ctx["steps"]["gaps"]["latest_draft_id"])
            backend_id = mem.local.get(backend_id, {}).get("backend_id") or backend_id

        if agent == "behavior_gap":
            picked = []
            for i in inputs.get("evidence_ids") or []:
                if i == ALL_LIB:
                    picked += [f for f, rec in files.items() if not mapping.is_pmr(rec)]
                elif i in files:
                    picked.append(i)
        else:
            picked = [i for i in inputs.get("source_ids") or [] if i in files]
        # Each page lists only its module's files (change 45): Behavior Gap reads SoG material, 5 Whys cites PMR.
        # A file of the other kind ticked before it was hidden stays out of the run. With nothing else ticked it
        # goes on, so the pre-flight says what is wrong with it (and untagged_pmr how to tag it).
        right = [i for i in picked if mapping.is_pmr(files[i]) == (agent == "five_whys")]
        picked = right or picked
        # Their 5 Whys sources already hold the attached files still ticked in Inputs, so an unticked one
        # (one that failed extraction, say) stays out. Behavior Gap's ticks never include attachments.
        evidence = list(dict.fromkeys(picked + ([] if agent == "five_whys" and inputs.get("source_ids") is not None else pending)))
        if not evidence and backend_id:
            # A follow-up with nothing ticked keeps the evidence the conversation already uses.
            detail = await be(request).get(f"/api/spaces/{ctx['sid']}/sessions/{backend_id}", ctx["user"])
            evidence = detail["turns"][-1]["evidence_ids"] if detail["turns"] else []

        payload: dict[str, Any] = {"evidence_ids": evidence}
        if backend_id:
            payload["message"] = text or (MORE_BRANCHES if inputs.get("more_branches") else "")
        elif agent == "five_whys":
            gaps = approved(ctx)
            gap = next((g for g in gaps if g["n"] == _int(inputs.get("gap_n"))), None)
            if gap is None:
                raise BackendError(422, "Choose which released behavior gap 5 Whys should work on.")
            # Their Build button sends "Build 5 Whys for gap n." and the chat is greyed out (§6.1), so unless
            # a question was typed, 5 Whys asks why the released gap happens, in the gap's own words.
            question = text if text.endswith("?") else why_question(gap)
            payload |= {"gap_id": gap["gap_id"], "why_question": question, "customer_segment": gap.get("hcp_segment") or ""}
        else:
            payload["message"] = text

        path = (f"/api/spaces/{ctx['sid']}/sessions/{backend_id}/turns" if backend_id
                else f"/api/spaces/{ctx['sid']}/steps/{step}/run")
        try:
            started = await be(request).post(path, ctx["user"], json=payload)
        except BackendError as e:
            raise untagged_pmr(e, agent) from None
        ours_id = started["session"]["session_id"]
        if local and (new_gap or not local["backend_id"]):
            # A run for another gap moves their conversation onto it; the earlier tree's shows under its own id.
            mem.alias.pop(local["backend_id"], None)
            local["backend_id"] = ours_id
            mem.alias[ours_id] = sid
        mem.owners[str(started["turn"]["revision_id"])] = ours_id
        for a in mem.attachments.get(key, []):
            a["pending"] = False
        if agent == "five_whys":
            params = started["turn"].get("params") or {}
            mem.whys_inputs[str(started["turn"]["revision_id"])] = {"gap_id": params.get("gap_id"), "evidence_ids": evidence}
        job = await follow(request, ctx, started["job"]["job_id"], body.get("progress_token"))
        return {"consistency": None, "session_id": sid, "run_id": started["turn"]["revision_id"], "job": job}

    @app.post("/api/steps/{step}/run")
    async def step_run(step: str, request: Request) -> dict:
        """Their "run again" buttons, with no conversation. Ours always runs in one, so this starts one; our
        pre-flight says what is missing."""
        body = await request.json()
        ctx = await context(request)
        if step not in mapping.STEP_AGENTS:
            return off(f"{step} has no agent in the PSD pilot backend yet.")
        payload: dict[str, Any] = {}
        n = _int((body.get("inputs") or {}).get("gap_n"))
        if step == "whys" and n:
            gap = next((g for g in approved(ctx) if g["n"] == n), None)
            if gap:
                payload["gap_id"] = gap["gap_id"]
        started = await be(request).post(f"/api/spaces/{ctx['sid']}/steps/{step}/run", ctx["user"], json=payload)
        register(ctx, started["job"]["job_id"], body.get("progress_token"))
        return {"ok": True, "run_id": started["turn"]["revision_id"]}

    def register(ctx: dict, job_id: str, token: str | None) -> None:
        if token:
            mem.tokens[str(token)] = {"user": ctx["user"], "space": ctx["sid"], "job_id": job_id}

    async def follow(request: Request, ctx: dict, job_id: str, token: str | None) -> dict | None:
        """Their turns are synchronous: wait for our job, up to the turn limit."""
        register(ctx, job_id, token)
        deadline = time.monotonic() + settings.turn_wait_seconds
        job = None
        while time.monotonic() < deadline:
            job = (await be(request).get(f"/api/spaces/{ctx['sid']}/jobs/{job_id}/progress", ctx["user"])).get("job")
            if job and job.get("status") not in ACTIVE:
                break
            await asyncio.sleep(settings.poll_seconds)
        return job

    @app.get("/api/turns/{token}/progress")
    async def turn_progress(token: str, request: Request):
        t = mem.tokens.get(token)
        if t is None:
            return JSONResponse({"detail": "no turn with that token"}, status_code=404)
        return mapping.progress(await be(request).get(f"/api/spaces/{t['space']}/jobs/{t['job_id']}/progress", t["user"]))

    # --- gates and releases ------------------------------------------------------------------------

    @app.post("/api/gates/{gate_id}/decision")
    async def decide(gate_id: str, request: Request) -> dict:
        body = await request.json()
        ctx = await context(request)
        step = next((s for s in ctx["ours"]["steps"] if s.get("gate_id") == gate_id), None)
        if step is None:
            raise BackendError(409, "This gate has moved on since the page loaded. Refresh to see where it is now.")
        action = body.get("action")
        payload: dict[str, Any] = {"gate_id": gate_id, "rationale": str(body.get("rationale") or "")}
        if action == "approve":
            payload["decision"] = "approve"
            # Per gap id, "drafted" or "alternative_<n>", from the wording panel pilot.js adds (§5, item 1).
            choices = body.get("choices") or {}
            if step["key"] == "gaps" and isinstance(choices, dict):
                payload["choices"] = {str(k): str(v) for k, v in choices.items()}
        elif action == "reject":
            payload["decision"] = "request_changes"
        elif action == "select" and step["key"] == "branch":
            biases = body.get("biases") or ([body["bias"]] if body.get("bias") else [])
            if len(biases) != 1:
                raise BackendError(422, "Choose exactly one bias for the branch. The pilot records one bias per branch.")
            payload |= {"decision": "select", "branch_id": body.get("selection"), "bias": biases[0]}
        else:
            return off("That decision is not part of the PSD pilot backend yet.")
        result = await be(request).post(f"/api/spaces/{ctx['sid']}/steps/{step['key']}/decision", ctx["user"], json=payload)
        return {"ok": True, "decision": result, "handoffs": []}

    @app.put("/api/blocks/{block}")
    async def put_block(block: str, request: Request):
        if not block.startswith("text:"):
            return off()
        user, _ = who(request)
        sid = await space(request, user)
        body = await request.json()
        return await be(request).put(f"/api/spaces/{sid}/steps/{block[5:]}/text", user, json={"text": str(body.get("value") or "")})

    @app.post("/api/blocks/{block}/release")
    async def release(block: str, request: Request) -> dict:
        ctx = await context(request)
        if block not in ctx["steps"] or ctx["steps"][block]["kind"] != "human":
            return off(f"Releasing {block} is not part of the PSD pilot backend yet.")
        result = await be(request).post(f"/api/spaces/{ctx['sid']}/steps/{block}/release", ctx["user"], json={})
        return {"ok": True, "release": result, "unblocked": [u["name"] for u in ctx["steps"][block].get("unlocks") or []]}

    @app.post("/api/reset")
    async def reset(request: Request) -> dict:
        """Their "Clear workspace": our backend never deletes a run, so this starts a new space for the same
        brand (it opens at 03 Sources of growth, 01 and 02 being seeded) and keeps the old one as it was."""
        if settings.space_id:
            return off("The pilot is pinned to one space (WF1_SPACE_ID), so it cannot start a new one.")
        user, _ = who(request)
        old = (await be(request).get(f"/api/spaces/{await space(request, user)}/state", user))["space"]
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        new = await be(request).post("/api/spaces", user, json={"name": f"{old['brand']} pilot, restarted {stamp} UTC",
                                                                 "brand": old["brand"]})
        # Every role moves to the new space now, not after the refresh interval.
        mem.chosen = new["space_id"]
        mem.spaces.clear()
        return {"ok": True, "space": new}

    @app.post("/api/wf1/spaces")
    async def new_space(request: Request) -> dict:
        """The Strategy owner's "New space" (pilot.js): a space for a name and brand. Our backend checks the role."""
        if settings.space_id:
            return off("The pilot is pinned to one space (WF1_SPACE_ID), so it cannot start a new one.")
        user, _ = who(request)
        body = await request.json()
        new = await be(request).post("/api/spaces", user, json={"name": str(body.get("name") or "").strip(),
                                                                 "brand": str(body.get("brand") or "").strip()})
        mem.chosen = new["space_id"]
        mem.spaces.clear()
        return {"ok": True, "space": new}

    @app.get("/api/wf1/spaces")
    async def list_spaces(request: Request) -> dict:
        """Every space the viewer is a member of, newest first, for the space menu (pilot.js)."""
        user, _ = who(request)
        spaces = (await be(request).get("/api/spaces", user))["spaces"]
        keep = ("space_id", "name", "brand", "created_at")
        return {"spaces": [{k: s.get(k) for k in keep} for s in sorted(spaces, key=lambda s: s["created_at"], reverse=True)],
                "current": await space(request, user) if spaces else None, "pinned": bool(settings.space_id)}

    @app.post("/api/wf1/spaces/{space_id}/open")
    async def open_space(space_id: str, request: Request) -> dict:
        """The Strategy owner opens another space from the space menu; like a new space, every role moves to it.
        Nothing is deleted. A restart of the adapter goes back to the newest space."""
        if settings.space_id:
            return off("The pilot is pinned to one space (WF1_SPACE_ID), so it cannot open another.")
        user, role = who(request)
        if role != "ipst":
            raise BackendError(403, "Only the Strategy owner can switch spaces. It moves the whole team.")
        spaces = (await be(request).get("/api/spaces", user))["spaces"]
        if space_id not in [s["space_id"] for s in spaces]:
            raise BackendError(404, "There is no such space, or you are not a member of it.")
        mem.chosen = space_id
        mem.spaces.clear()
        return {"ok": True, "space_id": space_id}

    @app.post("/api/wf1/steps/{step}/recheck")
    async def recheck(step: str, request: Request) -> dict:
        """The owner's "Re-check" on a stale step (strategy flow spec §5, `stale --> at_gate`), from pilot.js;
        their page has no such action. A gated step goes back to its gate with its draft unchanged. 5 Whys has
        no gate (R-FL-5), so its owner releases the same draft again, as our backend asks of an ungated step."""
        ctx = await context(request)
        if step not in ("gaps", "whys", "branch"):
            return off(f"Re-checking {step} is not part of the PSD pilot backend yet.")
        if step == "whys":
            rid = ctx["steps"]["whys"]["latest_draft_id"]
            if ctx["steps"]["whys"]["status"] != "stale" or not rid:
                raise BackendError(409, "5 Whys is not stale")
            result = await be(request).post(f"/api/spaces/{ctx['sid']}/steps/whys/release", ctx["user"], json={"revision_id": rid})
            return {"ok": True, "released": result["release"]}
        result = await be(request).post(f"/api/spaces/{ctx['sid']}/steps/{step}/recheck", ctx["user"])
        return {"ok": True, "recheck": result}

    @app.post("/api/wf1/steps/whys/release")
    async def release_tree(request: Request) -> dict:
        """The Insights lead's "Release the tree" (spec R-FL-5), from pilot.js; their page has no release action.
        Until then 5 Whys can run again, for the same gap or another (R-FL-3, Q10). It names the draft on the
        page, so a newer one is never released unseen."""
        body = await request.json()
        ctx = await context(request)
        rid = str(body.get("run_id") or "")
        if rid != str(ctx["steps"]["whys"]["latest_draft_id"] or ""):
            raise BackendError(409, "5 Whys drafted a newer tree since the page loaded. Refresh to see it.")
        if not ((ctx["drafts"]["whys"] or {}).get("output") or {}).get("branches"):
            raise BackendError(422, "This tree has no branches to choose from. Run 5 Whys again.")
        result = await be(request).post(f"/api/spaces/{ctx['sid']}/steps/whys/release", ctx["user"], json={"revision_id": rid})
        return {"ok": True, "released": result["release"]}

    # --- everything else is switched off (§6) --------------------------------------------------------

    @app.api_route("/spaces/{rest:path}", methods=["GET", "POST", "PUT", "DELETE"], include_in_schema=False)
    async def other_spaces(rest: str):
        return off("Only the PSD pilot space is connected. The Sandbox and Demo spaces are not.")

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "DELETE"], include_in_schema=False)
    async def not_here(rest: str):
        return off()

    app.mount("/wf1", StaticFiles(directory=STATIC), name="wf1")
    app.mount("/", StaticFiles(directory=settings.web_dir, html=True), name="ui")
    return app


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
