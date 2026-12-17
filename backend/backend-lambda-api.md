# DRAFT for review: the Workflow API on Lambda (target contract)

| Field | Value |
|---|---|
| Status | Draft for review. Nothing in code or `specs/` changes until it is approved |
| Decided | 2026-12-14: the **space flow** (`/api/spaces/{space_id}/*`, today's `backend/src/backend/flow/routes.py`) is the backend contract. No in-memory state: workflow state in **DynamoDB**, files and agent output in **S3**. The wf1 adapter and the legacy run API are not carried over |
| Builds on | `specs/enterprise-spec.md` §5 (identity), §6 (run execution), §7 (DynamoDB and S3), §8 (ingestion); `docs/dynamodb-agent-state-draft.md` (agent state table, final) |
| As built today | `docs/backend-api-inventory.md` |
| Date | 2026-12-14 |

## 1. Shape

```
browser (UI served separately)
   │  Authorization: Bearer <Entra access token>
   ▼
API Gateway HTTP API (JWT authorizer)
   ▼
Lambda: workflow-api      FastAPI + Mangum, stateless, any number of instances
   │   ├─ DynamoDB  backend-state   spaces, members, sessions, turns, blocks, rechecks, releases, decisions, files
   │   ├─ DynamoDB  agent-state     jobs, active-run locks, 5 Whys slots, revision summaries, Red Team reviews
   │   ├─ S3        presigned PUT for uploads; reads parsed text, draft and review bodies
   │   └─ AgentCore InvokeAgentRuntime (async: the agent accepts in ~1 s and saves its own result)
   ▼
S3 event ──► Lambda: ingest   Document Extraction gateway → parsed.json, FILE# status
```

Rules for the code:
1. **No process state.** Nothing is kept in memory between requests. Every read builds what it needs from DynamoDB (one `Query` on `backend-state` and three on `agent-state` per space, strongly consistent, in parallel).
2. **No background work in the API.** No `BackgroundTasks`, no threads that outlive the response. Agents save their own results (enterprise-spec §6.1 step 4); extraction runs in the ingest Lambda.
3. **Every request on this function finishes well under 29 s.** The one long request, a chat turn's stream, runs on the streaming function (conversation spec C1, C10).
4. **One service, one router.** `Flow` keeps every business rule (pre-flight, owner and decider checks, gates, R-FL-x). Only its storage layer (`FlowStore`, `Ledger`, `Store`) is replaced by DynamoDB and S3 repositories.
5. **Step state, roll-up and tasks are computed on read, never stored** (spec D14), as today.

## 2. Conventions

| Rule | Detail |
|---|---|
| Base path | `/api` |
| Identity | `Authorization: Bearer <token>`; API Gateway rejects a bad token with 401 before Lambda runs. `identity.py` builds the `Principal` from `oid`, `name`, `roles`. No known role: 403. `X-Demo-User` only when `PSD_AUTH_MODE=demo` (local) |
| Space access | Every `/spaces/{s}/*` route: `404` unknown space, `403` not allowed in. Role-only or membership: `[OPEN: Q-E5]` |
| Body | JSON only. No multipart (uploads are presigned, §3.2) |
| Errors | `{"detail": "<one sentence>"}`, or `{"detail": {"message", "missing": [..]}}` for pre-flight and gate checks, as today |
| Status codes | As today: `200/201`, `202` stop accepted, `401`, `403`, `404`, `409` conflict (waiting, running, lock held, slot cap, gate moved, decided), `413` file too large, `415` file type, `422` input or pre-flight |
| Concurrency | Every create is `attribute_not_exists`; every status move is conditional on the old status. Two instances racing on one start, decision or release: one wins, the other gets 409 |
| Response models | Every route declares a Pydantic response model, so `/openapi.json` is the contract (today most return `dict`) |

## 3. Routes

`{s}` is a space id, `{key}` a step key. **Change** says what differs from today's route; blank means the same request and response.

### 3.1 Identity, health, spaces, state

| Route | Who | Request | Response | Change | Reads / writes |
|---|---|---|---|---|---|
| `GET /health` | public | | `{ok, agents, extraction, storage, models}` | No startup check: computed per call, cheaply (no agent ping on every call; `?deep=true` for that) | none / none |
| `GET /me` | any user | | `UserView {id, name, initials, role, role_label}` | `id` is the Entra `oid` | |
| `GET /demo-users` | public | | `{users, note}` | **Demo mode only**; 404 otherwise | |
| `GET /spaces` | user | | `{spaces: [Space]}` | | `MEMBER#` index or all `META` (Q-E5) |
| `POST /spaces` | `ipst` | `{name, brand}` | `201 Space` | | Put `META` (+ `MEMBER#` items) |
| `GET /spaces/{s}/state` | member | | `State` as today, **plus** `running: [{agent, step, gap_id, phase, started_at, deadline, started_by_role}]` | Times out overdue jobs and claims Red Team reviews on read (enterprise-spec §6.1 step 5, §6.4) | Query both tables; conditional writes for timeouts and review claims |
| `GET /spaces/{s}/decisions` | member | | `{decisions: [..]}` newest first | | `DECISION#` |

### 3.2 Evidence

| Route | Who | Request | Response | Change | Reads / writes |
|---|---|---|---|---|---|
| `POST /spaces/{s}/uploads` | member | `{filename, size_bytes, content_type, label?}` or `{…, evidence_type, study_id}` (PMR) | `201 {file: FileRecord (status uploading), upload: {url, headers, expires_at}}` | **New.** Replaces multipart `POST /spaces/{s}/files`. Type, size and PMR tag checks answer here, before any bytes move | Put `FILE#` (`uploading`) |
| (browser) `PUT <url>` | | the bytes, with the returned headers (SSE-KMS, `If-None-Match: *`) | S3 `200` | New | S3 `files/<s>/<file_id>/source` |
| (S3 event → ingest Lambda) | | | | Moves the file `uploading → extracting → ready / partial / failed` | Update `FILE#`; S3 `parsed.json`, `pages/` |
| `GET /spaces/{s}/files` | member | | `{files: [FileRecord]}` | The UI polls it for extraction status, as today | `FILE#` |
| `GET /spaces/{s}/files/{file_id}` | member | | `FileRecord` | **New**, so the UI can poll one file | `FILE#` |
| `GET /spaces/{s}/files/{file_id}/parsed` | member | | `Parsed` | Large files: return a presigned GET to `parsed.json` instead of the body if it exceeds ~5 MB `[OPEN]` | S3 |
| `GET /samples` | user | | `{samples, texts}` | | none |
| `POST /spaces/{s}/files/samples/{sample_id}` | member | | `201 FileRecord` (`ready`) | Server-side S3 copy, no extraction | Put `FILE#`; S3 copy |

### 3.3 Human steps and gates

| Route | Who | Request | Response | Reads / writes |
|---|---|---|---|---|
| `PUT /spaces/{s}/steps/{key}/text` | step owner | `{text}` | `Block` | Put `BLOCK#<step>#<id>` |
| `POST /spaces/{s}/steps/{key}/release` | step owner, ungated | `{revision_id?}` | `201 {release, unlocks}` | Put `RELEASE#<step>#<id>` |
| `POST /spaces/{s}/steps/{key}/recheck` | step owner, gated | none | `201 Recheck` | Put `RECHECK#<step>#<id>` (see §5, gap 1) |
| `POST /spaces/{s}/steps/{key}/decision` | decider | `DecisionRequest` as today | `201 {decision, release, unlocks}` | One transaction: Put `DECISION#<gate_id>` (`attribute_not_exists`, so a second decision is 409) + Put `RELEASE#` |

No change to any request or response. Decisions record the `oid` and display name (enterprise-spec §5.2).

### 3.4 Agent steps (`gaps`, `whys`)

| Route | Who | Request | Response | Change | Reads / writes |
|---|---|---|---|---|---|
| `POST /spaces/{s}/steps/{key}/preflight` | member | `StepInputs` | `{ok, missing}` | | read only |
| `POST /spaces/{s}/steps/{key}/sessions` | step owner | `{evidence_ids?}` | `201 {session_id, step, agent}` | New, replaces `run` (conversation spec C10). `422` if `{key}` is not an agent step or pre-flight fails | Put `SESSION#` |
| `POST /spaces/{s}/sessions/{sid}/turns` | session owner | `TurnRequest`: `StepInputs` + `kind` (`message` required) | `200 text/event-stream`: first frame `turn.accepted {session_id, turn_id, job_id, agent}`, then the agent's events | Streams instead of 202, on the streaming Lambda (`streamBaseUrl`). Every turn, first or later, uses it. No `queued` status: the job is created `running` with a deadline | One transaction across both tables: Put `TURN#`, `JOB#`, `TURN#<t>#HEAD`, `ACTIVE#<scope>`, `ACTIVE#session#<sid>`; for 5 Whys `SLOTS#whys +1` below the cap |
| `GET /spaces/{s}/jobs/{job_id}/progress?agent=` | the run's starter | | `{job, turn_id, state, phase, agent, elapsed_seconds, done, message, revision_id, review_status}` | `agent` from `turn.accepted` locates the partition. Adds the head's state and phase, and the final message once ended. Times out an overdue turn on read, or ends it `stopped` if `stop_requested` is set | Get `JOB#`, `TURN#<t>#HEAD`, `TURN#<t>#MSG`, `REVIEW#` |
| `POST /spaces/{s}/jobs/{job_id}/stop?agent=` | the run's starter | | `202 {state: stopping}` | New | Update `TURN#<t>#HEAD` set `stop_requested` if `state = running` (W9); then `StopRuntimeSession` |
| `GET /spaces/{s}/steps/{key}/sessions` | caller's own | | `{sessions: [Session]}` | | `SESSION#` |
| `GET /spaces/{s}/sessions/{sid}` | session owner | | `{session, turns: [Turn + {job, message}], active_turn: {turn_id, job_id, agent} \| null}` | Adds each turn's final message and the running turn, to reattach after a reload | `SESSION#`, `TURN#`, `JOB#`, `TURN#<t>#MSG`, `ACTIVE#session#<sid>` |
| `GET /spaces/{s}/steps/{key}/runs` | member | | `{runs: [..]}` as today | | `JOB#`, `REV#`, `REVIEW#`, `DECISION#`, `RELEASE#` |
| `GET /spaces/{s}/drafts/{revision_id}` | member | | `DraftView` as today | Checks the body's sha256 against `REV#` before returning it (enterprise-spec §6.2) | Get `REV#`, `REVIEW#`; S3 revision and review bodies |

`StepInputs`, pre-flight rules and gate rules are unchanged from `docs/backend-api-inventory.md` §3.3.

**Chat turns** (conversation spec v0.9, C10): one streaming route, `POST /spaces/{s}/sessions/{sid}/turns`, on the streaming Lambda; every other route above sits on this one. There is no async 202 start: a client that cannot read a stream closes it after `turn.accepted` and polls progress. Pattern and contracts: `docs/backend-streaming-turns-pattern.md`.

### 3.5 Reference Library

| Route | Who | Request | Response | Change |
|---|---|---|---|---|
| `GET /reference` | user | | `{slots: [{…, versions: [FileRecord]}]}` | Reads `REFERENCE#<slot>` partitions |
| `POST /reference/{slot}/uploads` | **SME role** `[OPEN: which role]` | `{filename, size_bytes, content_type}` | `201 {file, upload}` | Presigned, as §3.2. Adds the role check today's route lacks |
| `GET /reference/{slot}/{version}/parsed` | user | | `Parsed` | |

### 3.6 Dropped

| Today | Why |
|---|---|
| `POST /spaces/{s}/files` (multipart) | Replaced by `POST /spaces/{s}/uploads` (Lambda body limit) |
| `POST /reference/{slot}` (multipart) | Replaced by `POST /reference/{slot}/uploads` |
| `/api/runs/*` (8 routes, the pre-v0.7 run API) | Superseded by the space flow. Any page of `frontend/` still calling it moves to the space flow or goes |
| The wf1 adapter (`backend/src/backend/wf1_adapter/`) | The space flow is the one contract |
| Static UI mount at `/` | The UI is served separately (E3) |
| Startup `lifespan`: extraction check, `fail_interrupted_jobs` | Overdue jobs are timed out on read instead (§6.4); stays for local dev only |

## 4. Code changes this implies

| Area | Today | Target |
|---|---|---|
| Entry point | `create_app()` under uvicorn | Same app, wrapped by `Mangum(create_app(...), lifespan="off")` in a `handler.py` |
| Storage | `Store` (S3 JSON), `FlowStore`, `Ledger`, listing prefixes | Repository interfaces with a DynamoDB + S3 implementation, and an in-memory fake for unit tests. `Flow` depends on the interface only |
| Agent runs | `execute()` in a background task waits for the agent and writes the result | `InvokeAgentRuntime` with `job_id`, `revision_id`, S3 key and `deadline`; the agent saves its own result (agent side: enterprise-spec §6.1 step 4) |
| Red Team | Run after the draft in the same background task | Claimed and invoked on read (§6.1 step 5) |
| Ingest | `Ingest.extract` in a background task | Same logic in the ingest Lambda, on the S3 event |
| Identity | `X-Demo-User` middleware | Claims from the API Gateway authorizer context; demo mode behind `PSD_AUTH_MODE=demo` |
| Responses | `dict` | Pydantic response models |

## 5. Gaps found while mapping

1. **`RECHECK#` has no item.** Neither enterprise-spec §7.1 nor `docs/dynamodb-agent-state-draft.md` §8 lists one, but `recheck` writes a record and step state reads it. Proposal: `RECHECK#<step>#<id>` in `backend-state`, create only.
2. **Enterprise-spec §7.1 omits `BLOCK#` and `MEMBER#`**, which the agent-state draft (§8) lists for `backend-state`. The `backend-state` table design itself is still "a separate draft" and needs writing before build.
3. **File status `uploading`.** Enterprise-spec §8 creates the `FILE#` item as `extracting`; a file whose PUT never happens would then show as extracting forever. Proposal: `uploading` until the S3 event, and files still `uploading` after the URL expires are shown as failed on read.
4. **`queued` job status goes away** (jobs are created `running`). The UI's phase text "Waiting to start" goes with it.
5. **Progress needs `?agent=`** to find the job's partition (enterprise-spec §6.1 step 6). The UI keeps it from `turn.accepted`, or reads it from the session's `active_turn`.
6. **Reference Library uploads have no role check today.** The target adds one; which role is the SME is open.

## 6. Still open before build
Q-E5 (space access), Q-E14 (5 Whys on several gaps: lock scope and release), Q-E2 (one host or CORS), Q-E3 (bucket and Object Lock), Q-E6 (late results), and the `backend-state` table design (§5, gap 2).
