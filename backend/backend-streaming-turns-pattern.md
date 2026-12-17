
# DRAFT for review: backend API pattern for streaming, turn-by-turn agents

| Field | Value |
|---|---|
| Status | Implementation pattern draft. Nothing in code changes until it is approved |
| Scope | The Workflow API side only. The agents are LangGraph graphs that stream each turn and record its status, final message and draft in the agent state table and S3 in parallel (§2); how they do it is in `specs/conversation-spec.md` §5.5 and `docs/langgraph-agent-pattern.md` |
| Follows | `specs/conversation-spec.md` v0.9 (C1, C1a, C1c, C2, C5, C9, C10), `specs/enterprise-spec.md` v0.7 (E3, E9, §6.1 step 7, §7.1), `docs/dynamodb-agent-state-draft.md` §11, `docs/backend-lambda-api.md` |
| Date | 2026-12-14; rewritten the same day for conversation spec v0.8 (no event log), then v0.9 (one streaming route, the agent's turn lifecycle in §6.6) |
| Basis | The enterprise setup in the specs, not the PoC code in `backend/` and `agent/` |

## 1. The pattern in one picture

```
Chat window ◄──SSE── Workflow API (streaming Lambda) ◄──stream── LangGraph agent ──ConverseStream──► Bedrock
    │                   │ checks, then one transaction:              │ beside the stream, the agent writes:
    │                   │ TURN#, JOB#, locks, HEAD                   │ HEAD (phase, state), MSG (final message),
    │                   ▼                                            │ REV# + S3 body (only after checks), JOB# outcome
    │             backend-state                                      ▼
    │             SESSION#, TURN#                               agent state table
    │                                                                ▲
    └─ stream lost: GET /jobs/{job_id}/progress (HTTP API Lambda) ───┘   phase while running, then message + revision

Workspace UI ◄── GET /spaces/{s}/state, /drafts/{id} (polling, E9) ◄── REV# (the saved draft)
```

Four rules:
1. **The stream is a live view; the table is the record.** Deltas and previews go only to the chat. The turn's status, final message and draft are written by the agent as the turn runs, so a dropped stream loses no outcome (conversation spec C1c).
2. **The agent is the only writer of a turn's outcome.** The API creates the turn, job, locks and status head, may request a stop, and fails turns past their deadline. Everything else is the agent's (E12).
3. **The API owns every decision before the turn.** Identity, role, session ownership, pre-flight, locks. It never decides the outcome.
4. **The workspace only sees saved revisions.** Nothing from the stream reaches it (conversation spec §5.6).

## 2. What the agents do (assumed by the API)

| # | Behavior | Why the API depends on it |
|---|---|---|
| A1 | Accept the invocation plus a turn context `{space_id, session_id, turn_id, job_id, kind}` | The agent builds every key from it, never from model output (rule 7) |
| A2 | Answer with a `text/event-stream` of the conversation spec §5.3 events, made by its adapter over `graph.astream` (§5.5.1), and finish the turn even if that stream is closed: the graph runs as a registered background task and the stream only reads a queue (§6.6) | The relay, or the client, can end at any time |
| A3 | Update `TURN#<t>#HEAD` with the latest phase (at most every 1 s), write `TURN#<t>#MSG` on `message.done`, and on the end write the job outcome, the head's final state, and (Revise, checks passed) the revision | A chat that lost its stream reads these |
| A4 | Make every head update conditional on `state = running` and no `stop_requested`; stop when the condition fails. The agent never reads the head | Stop works without the API reaching into the agent |
| A4a | End the turn `failed` at its `deadline` (a timeout around the graph), and always call `complete_async_task` | A turn with no reader still ends on time and frees its session |
| A5 | Never write `backend-state` | E12, AC-E16 |

## 3. Data

| Table | Item | Writer | Read by the API for |
|---|---|---|---|
| `backend-state` | `SESSION#<sid>` | API | Session ownership, the conversation |
| `backend-state` | `TURN#<tid>`: kind, owner's message, evidence ids, params, job id, agent | API | The conversation |
| agent state | `TURN#<tid>#HEAD`: state, phase, revision id, deadline, stop request | API creates; agent updates | Turn status (poll), reattach after reload |
| agent state | `TURN#<tid>#MSG`: final message, citations | Agent | The conversation, and a reconnecting chat |
| agent state | `JOB#`, `ACTIVE#<scope>`, `ACTIVE#session#<sid>`, `REV#`, `REVIEW#` | As `docs/dynamodb-agent-state-draft.md` §4 and §11 | Step state, drafts, the workspace |
| S3 | Draft body, review body | Agent, Red Team | `GET /drafts/{id}` |

Nothing stores deltas or previews.

## 4. Routes

Paths under `/api/spaces/{s}`. Request and error conventions as `docs/backend-lambda-api.md` §2.

| Route | Purpose | Lambda |
|---|---|---|
| `POST /steps/{key}/sessions` | Create the chat's session (plain JSON), after pre-flight. `{key}` must be an agent step | standard |
| `POST /sessions/{sid}/turns` | Start a turn, the first or any later one; answers `text/event-stream`. The only streaming route | streaming |
| `GET /jobs/{job_id}/progress?agent=` | Turn status (one turn is one job): the head's state and phase, and the final message and `revision_id` once ended | standard |
| `POST /jobs/{job_id}/stop` | Stop a running turn | standard |
| `GET /sessions/{sid}` | The conversation: each turn's message, final reply and outcome, plus `active_turn` (the running turn's ids, or null) to reattach after a reload | standard |
| `GET /state`, `GET /drafts/{id}` | Unchanged: the workspace reads the saved draft | standard |

All but the workspace routes are for the session owner only (rule 6).

Why one streaming route (conversation spec C10): the first and later turns differ only in whether a session exists. Creating it first with a JSON call means every stream opens with a known session id, so a dropped stream recovers the same way on every turn, the session lock always sits on a real session, and the streaming Lambda serves one route. Empty sessions (created, never used) are left out of session lists until their first turn.

No async 202 start. A client that cannot read a stream calls `POST /sessions/{sid}/turns`, reads `turn.accepted`, closes, and polls progress; the agent finishes the turn without a reader (§6.6). Add a 202 route only if a real caller needs one; the data model would not change.

### 4.0 Create the session

`POST /steps/{key}/sessions` with `{"evidence_ids": ["f1", "f2"]}` (optional, the inputs ticked so far) → `201 {"session_id": "…", "step": "gaps", "agent": "behavior_gap"}`. Errors: `403` (not the step owner), `409` (step waiting or released), `422` (not an agent step, or pre-flight `{message, missing}`).

### 4.1 Start a turn

Request (`TurnRequest`: today's `StepInputs` plus `kind`):
```json
{"kind": "revise", "message": "Tighten gap 2 to the newly diagnosed segment", "evidence_ids": ["f1", "f2"]}
```

Response: `200 text/event-stream`. The first frame is the API's own, then the agent's events as they come:
```
event: turn.accepted
data: {"session_id": "…", "turn_id": "…", "job_id": "…", "agent": "behavior_gap"}

id: 1
event: turn.started
data: {"turn_id": "…", "seq": 1, "type": "turn.started", "data": {"agent": "behavior_gap", "kind": "revise"}}

id: 2
event: status
data: {… "data": {"text": "Reading 2 sources"}}
…
event: draft.ready
data: {… "data": {"revision_id": "…"}}

event: turn.done
```

Errors come before the stream opens, as JSON: `409` (step waiting or released, a turn already running in the session or step, 5 Whys cap), `403` (not the owner), `422` (pre-flight `{message, missing}`, or `kind: ask` before phase S2).

### 4.2 Turn status (after a lost stream, or a reload)

`GET /api/spaces/{s}/jobs/{job_id}/progress?agent=behavior_gap` (the job id and agent from `turn.accepted`, or from the session's `active_turn` after a reload)
```json
{
  "job_id": "…", "turn_id": "…", "session_id": "…", "kind": "revise",
  "state": "running", "phase": "Checking citations",
  "elapsed_seconds": 18, "deadline": "…",
  "message": null, "revision_id": null
}
```
Once ended: `state` is `succeeded`, `refused`, `failed` or `stopped`; `message` holds `{text, citations, stopped}` from `MSG`; `revision_id` is set if a draft was saved. The chat polls every 1 to 2 s while `running`, then shows the message and draft card.

### 4.3 Stop

`POST /jobs/{job_id}/stop?agent=` → `202 {"state": "stopping"}`. The API sets `stop_requested` on the head (only while `running`, W9) and calls `StopRuntimeSession` for `<job_id>-<agent>`. The agent learns of it when its next status write fails its condition (W7), ends with `turn.stopped`, keeps the partial message as the final one (marked stopped), and writes no revision. If the hard stop wins the race, nothing writes `stopped`; progress then reports a `running` head with `stop_requested` as `stopped` (§6.5).

## 5. Module layout

```
backend/src/backend/
  conversation/
    routes.py        §4: thin, calls the service
    service.py       ConversationService: create_session, start, status, stop, session
    models.py        TurnRequest, TurnAccepted, TurnStatus, SessionView (response models)
    relay.py         agent stream → SSE frames, keep-alive
  repositories/
    backend_state.py SessionRepo, TurnRepo                  DynamoDB; in-memory fakes for tests
    agent_state.py   TurnHeadRepo, TurnMessageRepo, JobRepo, LockRepo
  agents/
    runtime.py       AgentRuntime: start_stream(), stop(); AgentCore and local implementations
  flow/service.py    unchanged rules: owner, pre-flight, gates
```

## 6. Code pattern (sketches)

### 6.1 Ports
```python
class TurnHeadRepo(Protocol):
    def get(self, space_id: UUID, agent: str, turn_id: str) -> TurnHead | None: ...
    def request_stop(self, space_id: UUID, agent: str, turn_id: str) -> bool: ...        # if state = running

class TurnMessageRepo(Protocol):
    def get(self, space_id: UUID, agent: str, turn_id: str) -> TurnMessage | None: ...

class AgentRuntime(Protocol):
    def start_stream(self, agent: str, payload: dict, session_id: str) -> AsyncIterator[dict]: ...
    async def stop(self, agent: str, session_id: str) -> None: ...
```

### 6.2 Start: checks, one transaction, invoke
```python
async def start_turn(self, space_id, session_id: str, body: TurnRequest, who: Principal):
    snap = await self.flow.snapshot(space_id, who)                     # membership, role
    plan = self.flow.plan_turn(snap, session_id, body, who)             # session owner, its step, pre-flight; no writes
    turn_id, job_id = new_id(), uuid4()
    await self.tx.write([                                               # one TransactWriteItems, both tables
        put(turn_item(turn_id, job_id, body, plan), if_absent=True),
        put(job_item(job_id, turn_id, plan, status="running"), if_absent=True),
        put(lock(f"ACTIVE#{plan.scope}", job_id), if_absent=True),               # 409 on conflict
        put(lock(f"ACTIVE#session#{plan.session_id}", job_id), if_absent=True),
        put(head_item(turn_id, job_id, plan, state="running"), if_absent=True),
        slots_increment(plan) if plan.agent == "five_whys" else None,
    ])
    payload = plan.invocation | {"stream": {"space_id": str(space_id), "session_id": plan.session_id,
                                            "turn_id": turn_id, "job_id": str(job_id), "kind": body.kind}}
    stream = self.runtime.start_stream(plan.agent, payload, session_id=f"{job_id}-{plan.agent}")
    return TurnAccepted(session_id=plan.session_id, turn_id=turn_id, job_id=job_id, agent=plan.agent), stream
```
A lock conflict fails the whole transaction (409), so there is nothing to undo. If the agent never accepts the invocation, the API fails the job and head and frees the locks: the one case where the API ends a turn.

### 6.3 Route and relay
```python
@router.post("/spaces/{space_id}/sessions/{sid}/turns")
async def next_turn(space_id: UUID, sid: str, body: TurnRequest, who: Principal = Depends(current_principal)):
    accepted, stream = await svc.start_turn(space_id, sid, body, who)
    return StreamingResponse(relay.frames(accepted, stream), media_type="text/event-stream")

async def frames(accepted, stream):
    yield sse(event="turn.accepted", data=accepted)
    async for ev in with_keepalive(stream, every=15):           # NFR-C3
        if ev is KEEPALIVE:
            yield b": keep-alive\n\n"
            continue
        yield sse(id=ev["seq"], event=ev["type"], data=ev)
        if ev["type"] == "turn.done":
            return
    # The agent's stream ended without turn.done: the turn may still be running.
    yield sse(event="relay.lost", data={"job_id": accepted.job_id})     # the chat switches to polling progress
```

### 6.4 Turn status
```python
async def status(self, space_id, job_id, agent, who) -> TurnStatus:
    job = await self.jobs.get(space_id, agent, job_id)           # agent state
    turn = await self.turns.get(space_id, job.turn_id)           # backend-state
    session = await self.sessions.get(space_id, turn.session_id)
    if session.owner_oid != who.id:
        raise FlowError(403, "Reviewers see the draft, not the conversation")
    head = await self.heads.get(space_id, agent, turn.turn_id)
    head = await self.fail_if_overdue(space_id, turn, head)      # enterprise §6.4, W4c
    message = await self.messages.get(space_id, agent, turn.turn_id) if head.state != "running" else None
    return TurnStatus.of(turn, head, message)
```

### 6.5 Timeouts on read
On every status, session or space read, a head still `running` with `stop_requested` set, once the agent has had a short grace period to write `stopped`, is ended as `stopped` (the hard stop won the race). Otherwise, a head still `running` past its `deadline` is failed in one transaction conditioned on `state = running AND deadline < now` (head and `JOB#` to `failed`, both locks deleted, the 5 Whys slot freed), then `StopRuntimeSession` (enterprise §6.4, `docs/dynamodb-agent-state-draft.md` W4c). Two instances racing: one wins, the other reads the result.

### 6.6 The agent side: a turn that survives a lost reader (sketch)
Not the API's code, but the API depends on it (A2, A4, A4a). Conversation spec §5.4. To be proven in the S0 spike.

```python
app = BedrockAgentCoreApp()
graph = build_graph()                       # load_context → respond → draft → check → save
QUEUE_MAX, _END = 512, object()
_running: set[asyncio.Task] = set()         # strong refs to running turns

@app.entrypoint
async def invoke(payload, context):
    turn = payload["stream"]                # space_id, session_id, turn_id, job_id, kind, deadline
    queue = asyncio.Queue(maxsize=QUEUE_MAX)
    task_id = app.add_async_task("turn", {"turn_id": turn["turn_id"]})   # /ping: HealthyBusy
    runner = asyncio.create_task(run_turn(turn, payload, queue, task_id))
    _running.add(runner); runner.add_done_callback(_running.discard)
    while (event := await queue.get()) is not _END:   # only a reader: if cancelled, runner carries on
        yield event

async def run_turn(turn, payload, queue, task_id):
    emit, text = emitter(queue), Partial()            # emit drops live events when full, never _END
    try:
        emit(started(turn))
        async with asyncio.timeout(seconds_until(turn["deadline"])):
            async for event in adapter(graph.astream(state_of(payload), stream_mode=["messages", "custom", "updates"]), turn, text):
                if event["type"] == "status":
                    await heads.status(turn, event["data"]["text"])   # W7, throttled to 1 s; raises StopRequested
                emit(event)                                           # message.done → MSG, save → REV#, in the graph
        emit(done(turn))
    except StopRequested:
        await messages.put(turn, text.value, stopped=True)
        await heads.end(turn, "stopped")                              # if state = running
        emit(stopped(turn))
    except TimeoutError:
        await heads.end(turn, "failed", reason="deadline")
        emit(failed(turn, "deadline"))
    except Exception:
        await heads.end(turn, "failed", reason="error")               # content-free log (rule 11)
        emit(failed(turn, "error"))
    finally:
        emit(_END)
        app.complete_async_task(task_id)
```

```python
async def status(self, turn, phase):        # W7: progress and the stop check in one write, no read
    try:
        await self.update(turn, "HEAD", set={"phase": phase, "updated_at": now()},
                          condition="#s = :running AND attribute_not_exists(stop_requested)")
    except ConditionalCheckFailed:
        raise StopRequested
```

| Ending | Who writes it |
|---|---|
| Completes | The agent: `MSG`, `REV#` (Revise, checks passed), `HEAD` `succeeded`, job, locks |
| Deadline | The agent: `HEAD` `failed / deadline` |
| Stop | The agent at its next status write; if the hard stop won, the API on read (§6.5) |
| Runtime dies | The API on read, past the deadline (§6.5) |

Limits: Stop takes effect at the next status write, so a long model call runs to its end unless the hard stop ends the session. A slow reader can lose live text once the queue fills; the outcome is unaffected.

## 7. Lambda

| Concern | Pattern |
|---|---|
| Two functions, one package | `workflow-api` (HTTP API, Mangum): every route except the turn start. `workflow-api-stream` (REST API with response streaming, Lambda Web Adapter running uvicorn, `RESPONSE_STREAM`): only `POST /sessions/{sid}/turns` (C1, C1a, C10). The UI calls it on a second base URL (`streamBaseUrl` in `config.json`) |
| Invoking the agent | `invoke_agent_runtime` with `runtimeSessionId = <job_id>-<agent>`; the streaming function reads its event-stream body |
| Time budget | Standard function: under 2 s per route. Streaming function: up to the turn's deadline (≤ 5 min, NFR-5) |
| No background work | Nothing runs after a response. The agent finishes the turn; reads clean up overdue turns |
| Logs | Turn id, event counts, timings, status. Never deltas, messages or previews (rule 11) |
| Local dev | The same router under uvicorn; `LocalAgentRuntime` posts to the agent's `/invocations` and reads its SSE; DynamoDB Local or a dev table |

## 8. The UI

| UI | Source |
|---|---|
| Chat: streaming text, phase line, Stop | `message.delta`, `status` on the stream |
| Chat: greyed preview "Checking, may change" | `draft.preview`; cleared by `draft.ready` or `draft.discarded` |
| Chat: draft card | `draft.ready` → `GET /drafts/{revision_id}` |
| Chat: reconnecting | `relay.lost` or a dropped connection → poll `GET /jobs/{job_id}/progress` until it ends, then the message and draft card. Text streamed meanwhile is not replayed |
| Chat after a reload, or a stream lost before `turn.accepted` | `GET /sessions/{sid}`: its `active_turn` gives the job id and agent, then poll as above |
| **Workspace** | On `draft.ready` the owner's app refetches `GET /state` and the draft. Other members see it on their next state poll. Each Revise turn that passes its checks replaces the workspace draft with the new revision; other turns change nothing there (conversation spec §5.6) |

## 9. Points to settle
1. `HEAD` lifetime: TTL 24 h after the turn ends, or kept with the job (`docs/dynamodb-agent-state-draft.md` §11.4).
2. Red Team progress: the workspace reads `REVIEW#.phase` with the space state; the chat shows nothing after `turn.done` (conversation spec §6).
3. `kind` default in the composer (conversation spec §4.2 `[OPEN]`).
4. Poll cadence for a lost stream: 1 s, backing off to 2 s; confirm the pilot's DynamoDB read budget.
5. S0 spike for §6.6, on a test agent and prefix: (a) start a turn, read `turn.accepted`, kill the client: `HEAD` reaches `succeeded` and `MSG`/`REV#` are written; (b) the same by closing the browser through the streaming Lambda; (c) `/ping` reports `HealthyBusy` while the orphaned turn runs; (d) Stop and the deadline each end it as in the endings table; (e) a killed runtime is failed on read.
