# DRAFT for review: backend API inventory and contracts (as built)

| Field | Value |
|---|---|
| Status | Draft for review. Describes the code as it is on `develop` (after `1c9bcc1`); changes nothing |
| Purpose | The starting point for a straightforward FastAPI backend on Lambda: what exists, what each call takes and returns, and what blocks it from running on Lambda as is |
| Sources | `backend/src/backend/app.py`, `flow/routes.py`, `flow/service.py`, `flow/records.py`, `flow/drafts.py`, `ingest.py`, `agent_runs.py`, `identity.py`, `wf1_adapter/app.py`, `wf1_adapter/backend.py` |
| Related | `specs/enterprise-spec.md` (E3 to E11: Lambda, DynamoDB, presigned uploads, async agents), `docs/wf1-native-backend-draft.md` (the adapter folded into the backend), `docs/wf1-api-contract.md` (the wf1 UI's shapes in full) |
| Date | 2026-12-13 |
| Decided (2026-12-14) | The space flow (§3.3) is the backend contract. State in DynamoDB, files in S3, no in-memory state. The wf1 adapter (§4) and the legacy run API (§3.4) are not carried to Lambda. Target contract: `docs/backend-lambda-api.md`. §7 questions 1 to 3 are answered by this |

## 1. What runs today

```
browser: our UI (frontend/)            browser: wf1 UI (frontend/vendor/wf1_ui/) + pilot.js
   │  /api/*                               │  /api/*  (their contract)
   │                                       ▼
   │                                 wf1 adapter   FastAPI, :8090   backend/src/backend/wf1_adapter/
   │                                       │  /api/spaces/{id}/*  over HTTP, stateful in memory
   ▼                                       ▼
Workflow API   FastAPI, :8000   backend/src/backend/app.py + flow/routes.py
   │  S3 (s3://novos-agents/psd-engine/…, SSE-KMS)   Document Extraction gateway (MCP)
   ▼
agents on AgentCore: Behavior Gap :8081, 5 Whys :8082, Red Team :8083
```

| App | Routes | Role |
|---|---|---|
| Workflow API | 35 (12 in `app.py`, 23 in `flow/routes.py`) | The system of record. Four groups: platform (§3.1), Reference Library (§3.2), the space flow (§3.3, the current product contract), the legacy run API (§3.4, pre-v0.7 Gate 1/Gate 2) |
| wf1 adapter | 28 + 2 catch-alls | Translator for the vendored wf1 UI. Calls only the Workflow API. Holds conversations, attachments, progress tokens and the "current space" in memory (§4) |

Storage is S3 only: every record is a JSON object under `psd-engine/<prefix>/`, and reads list prefixes (`Store.list_dirs`, `FlowStore.snapshot`). Agents are called by `AgentInvoker` (local HTTP today).

## 2. Conventions shared by every Workflow API call

| Rule | Detail |
|---|---|
| Identity | Header `X-Demo-User: demo-ipst \| demo-insights \| demo-functional`. Middleware (`app.py:161`) answers `401 {"detail": "No identity: sign in as a demo user first"}` for any `/api/*` path except `/api/health` and `/api/demo-users`. Not authentication (spec D17); `identity.py` is the only module to change for Entra ID |
| Roles | `ipst` Strategy owner, `insights` Insights lead, `functional` Functional strategy owner. The server assigns the role from the user id; the client never sends it |
| Space membership | Every `/api/spaces/{space_id}/*` call loads the space and answers `404 no space …` or `403 You are not a member of this space` |
| Body | JSON, except uploads (`multipart/form-data`) |
| Errors | `{"detail": <x>}` where `<x>` is a string, or `{"message", "missing": [..]}` for pre-flight and gate failures (`FlowError` with `missing`), or Pydantic's list for `422` body validation |
| Async | Agent work returns `202` with a `job`; the client polls `GET …/jobs/{job_id}/progress`. The agent call and the Red Team review run in FastAPI `BackgroundTasks` in the same process |
| Status codes | `200/201` done, `202` accepted (agent run), `401` no identity, `403` wrong role or not a member, `404` unknown id, `409` lifecycle conflict (step waiting, already running, gate moved, already decided), `415` unsupported file type, `422` bad input or pre-flight, `503` Document Extraction unavailable |

### 2.1 Enumerations

| Name | Values |
|---|---|
| Step keys | `lsa amb sog gaps whys branch insight bt mob pfs met`. Pilot (live) steps: `sog` (human, ipst), `gaps` (agent `behavior_gap`, owner and decider `insights`), `whys` (agent `five_whys`, owner `insights`, no gate), `branch` (choice, decider `ipst`). The rest answer `409 … is in a later phase` |
| Step kind | `human`, `agent`, `choice` |
| Step status | `waiting ready in_progress at_gate released stale` |
| Job status | `queued running succeeded failed refused` (`refused`: the agent declined with a fixed reply, FW-9) |
| File status | `extracting ready partial failed` |
| File label (SoG) | from `agent.behavior_gap.schemas.FileLabel`; default `other` |
| Evidence type (PMR) | from `agent.five_whys.schemas.EvidenceType` |
| Gate decision | `approve`, `request_changes` (gaps gate); `select` (branch gate) |
| Review status | `running done failed` |

## 3. Workflow API

Legend for the **Lambda** column: **OK** runs as is behind API Gateway + Mangum; **BG** relies on an in-process background task; **UP** multipart upload through the API (API Gateway/Lambda cap bodies at about 10 MB / 6 MB); **SCAN** reads by listing S3 prefixes (slow and racy at scale, enterprise-spec E7); **LEGACY** candidate to drop.

### 3.1 Platform

| Method and path | Auth | Request | Response | Lambda |
|---|---|---|---|---|
| `GET /api/health?refresh=bool` | public | `refresh=true` re-resolves Document Extraction and re-checks storage | `{ok, agents: {behavior_gap\|five_whys\|red_team: {reachable}}, extraction: {available, mode, reason, component, gateway_url}, storage: {bucket, prefix, writable, error}, models: {behavior_gap, five_whys, red_team}, identity}` | OK, but pings all three agents on every call and depends on the startup `lifespan` check |
| `GET /api/demo-users` | public | | `{users: [UserView], note}` | OK |
| `GET /api/me` | any user | | `UserView` | OK |

`UserView` = `{id, name, initials, role, role_label}`.

### 3.2 Reference Library (SME documents per slot)

| Method and path | Auth | Request | Response | Lambda |
|---|---|---|---|---|
| `GET /api/reference` | any user | | `{slots: [{…slot definition, versions: [FileRecord]}]}`, versions newest first | SCAN |
| `POST /api/reference/{slot}` | any user | multipart `file` | `201 FileRecord` (`status: extracting`, `slot`, `version`); extraction continues in the background. `404` unknown slot, `415` type, `503` extraction down | UP, BG |
| `GET /api/reference/{slot}/{version}/parsed` | any user | | `Parsed` (the extracted text, page by page). `404` while not extracted, with the file's status | OK |

Note: no role check on uploads here; any demo user can replace an SME reference document.

### 3.3 Space flow (current product contract, `flow/routes.py`)

Paths are relative to `/api`. `{s}` is a space UUID, `{key}` a step key.

#### Spaces and state

| Method and path | Who | Request | Response | Lambda |
|---|---|---|---|---|
| `GET /spaces` | member | | `{spaces: [Space]}` (only spaces the caller is a member of) | SCAN |
| `POST /spaces` | `ipst` only | `NewSpace {name (1..200), brand (1..200)}`, extra fields forbidden | `201 Space`; every demo user is made a member | OK |
| `GET /spaces/{s}/state` | member | | `State` (§5.6): the space, the caller, progress, components, steps with status and permissions, tasks, `next`, `biases` | SCAN (full snapshot of the space on every poll) |
| `GET /spaces/{s}/decisions` | member | | `{decisions: [FlowDecision + {step_name, component, role_label}]}`, newest first | SCAN |

#### Evidence

| Method and path | Who | Request | Response | Lambda |
|---|---|---|---|---|
| `GET /spaces/{s}/files` | member | | `{files: [FileRecord]}` | SCAN |
| `POST /spaces/{s}/files` | member | multipart: `file`; either `label` (SoG, default `other`) or `evidence_type` + `study_id` (PMR, `study_id` required) | `201 FileRecord` (`extracting`); extraction in the background. `415` type (PMR has its own allowed types), `422` PMR without study, `503` extraction down | UP, BG |
| `GET /spaces/{s}/files/{file_id}/parsed` | member | | `Parsed`, `404` until extracted | OK |
| `GET /samples` | any user | | `{samples: [..], texts: [..]}`: sample evidence and sample text for written steps | OK |
| `POST /spaces/{s}/files/samples/{sample_id}` | member | | `201 FileRecord`, already `ready` (no extraction). Idempotent by filename | OK |

#### Human steps and gates

| Method and path | Who | Request | Response | Lambda |
|---|---|---|---|---|
| `PUT /spaces/{s}/steps/{key}/text` | step owner, human step | `SaveText {text (≤20000)}` | `Block {block_id, step, text, saved_at, by: Actor}`. `409` agent step or waiting, `422` empty | OK |
| `POST /spaces/{s}/steps/{key}/release` | step owner, ungated step | `ReleaseRequest {revision_id?}` (required for `whys`: the draft being released) | `201 {release: Release, unlocks: [{key, name, owner, owner_label}]}`. `409` gated step, waiting, still drafting, newer draft exists, nothing new | OK |
| `POST /spaces/{s}/steps/{key}/recheck` | step owner, gated step | none | `201 Recheck {recheck_id, step, at, by, because: [step keys]}`. `409` not stale or not gated | OK |
| `POST /spaces/{s}/steps/{key}/decision` | step's decider | `DecisionRequest` (below) | `201 {decision: FlowDecision, release: Release \| null, unlocks: [..]}` | OK |

`DecisionRequest` = `{decision: approve|request_changes|select, gate_id (from state), rationale (≤4000), choices: {gap_id: "drafted"|"alternative_<n>"}, branch_id?, bias?}`, extra fields forbidden.
- `gaps` gate: `approve` needs a wording choice for every gap that has alternatives, and releases `{revision_id, gaps: [{gap_id, statement, choice}]}`; `request_changes` needs a rationale and releases nothing.
- `branch` gate: `select` needs one `branch_id` from the released tree, one bias from the 16 approved (`state.biases`), and a rationale; releases `{whys_revision_id, branch_id, bias, suggested_bias, followed_suggestion, rationale}`.
- `409` when `gate_id` is no longer what is at the gate, or the draft already has a decision; `422` with `missing` for incomplete choices.

#### Agent steps (`gaps`, `whys`)

| Method and path | Who | Request | Response | Lambda |
|---|---|---|---|---|
| `POST /spaces/{s}/steps/{key}/preflight?session_id=` | member | `StepInputs` | `{ok, missing: [string]}` (never fails on missing inputs) | OK |
| `POST /spaces/{s}/steps/{key}/run` | step owner | `StepInputs` | `202 {session: Session, turn: Turn, job: JobRecord}`; starts a new conversation. The agent call, then the Red Team review, run in the background. `409` waiting, released or already drafting; `422 {message, missing}` pre-flight | BG |
| `POST /spaces/{s}/sessions/{sid}/turns` | session owner | `StepInputs` (`message` required: what should change) | `202 {session, turn, job}`; follow-up on the latest draft | BG |
| `GET /spaces/{s}/steps/{key}/sessions` | caller's own | | `{sessions: [Session]}` | SCAN |
| `GET /spaces/{s}/sessions/{sid}` | session owner only (`403` for reviewers) | | `{session: Session, turns: [Turn + {job: JobRecord \| null}]}` | SCAN |
| `GET /spaces/{s}/jobs/{job_id}/progress` | the run's starter only | | `{job: JobRecord, phase, agent, elapsed_seconds, done, revision_id, review_status}` | SCAN |
| `GET /spaces/{s}/steps/{key}/runs` | member | | `{runs: [{job_id, agent, agent_name, status, created_at, started_at, finished_at, duration_seconds, error, message, started_by, revision_id, parent_revision_id, released, latest, decision, model_id, review: {status, error, readiness, flags} \| null}]}`, newest first | SCAN |
| `GET /spaces/{s}/drafts/{revision_id}` | member | | `DraftView` (§5.5): output and sources, never the conversation | SCAN |

`StepInputs` = `{evidence_ids: [file_id], message (≤3000), gap_id?, why_question?, customer_segment?, team_hypotheses?: [string]}`, extra fields forbidden. Nothing defaults: evidence must be ticked. Pre-flight rules:
- at least one file; every file known, extracted, and of the right kind (SoG for `gaps`, PMR for `whys`);
- `gaps` needs a released Sources of growth;
- `whys` needs released gaps and, on a new conversation, `gap_id` (one of the released gaps), `why_question` and `customer_segment`;
- a follow-up needs `message`.

### 3.4 Legacy run API (pre-v0.7 Gate 1 and Gate 2)

Still mounted and still called by older pages of `frontend/` (`runs/...`, `reference/...`). The space flow replaces it (spec §4.1). Recommend not carrying it to Lambda; confirm no page still needs it.

| Method and path | Request | Response | Lambda |
|---|---|---|---|
| `POST /api/runs` | `NewRun {name, brand}` | `201 RunRecord {run_id, name, brand, created_at, created_by}` | LEGACY |
| `GET /api/runs` | | `{runs: [RunRecord]}` newest first | LEGACY, SCAN |
| `GET /api/runs/{run_id}` | | `{run, state, files: [FileRecord], jobs: [JobRecord], revisions: [RevisionRecord + {decision}]}` | LEGACY, SCAN |
| `POST /api/runs/{run_id}/files` | multipart `file`, `label` or `evidence_type` + `study_id` | `201 FileRecord` | LEGACY, UP, BG |
| `GET /api/runs/{run_id}/files/{file_id}/parsed` | | `Parsed` | LEGACY |
| `POST /api/runs/{run_id}/behavior-gap` | `StartBehaviorGap {mode, user_request, file_ids?, existing_gaps, sog_handoff?}` | `202 JobRecord` | LEGACY, BG |
| `POST /api/runs/{run_id}/five-whys` | `StartFiveWhys {gap_revision_id, gap_id, why_question, customer_segment, pmr_file_ids?, team_hypotheses, iteration_instruction?}` | `202 JobRecord` | LEGACY, BG |
| `POST /api/runs/{run_id}/revisions/{revision_id}/decision` | `{decision: approve\|request_changes, approver_name, comment, checklist: [string]}` | `201 {decision, job, job_error}`; `request_changes` starts the next revision | LEGACY, BG |

### 3.5 Non-API

`/` serves `frontend/dist/` as static files when it exists (`app.py:372`). Enterprise-spec E3 moves the UI off the API.

## 4. wf1 adapter API (`wf1_adapter/app.py`)

Their contract, in full with shapes, is `docs/wf1-api-contract.md` §2 to §4; this is the index. Identity is `X-Demo-User: ipst | insights | functional`, mapped to our demo users. Every call is scoped to one "current space" the adapter picks (newest, or the one the Strategy owner opened).

| Group | Their call | What it does on the Workflow API | Stateful in adapter |
|---|---|---|---|
| Read | `GET /api/health`, `GET /api/model` | `GET /api/health` | model id cached |
| | `GET /api/state` | `state` + `files` + `decisions` + up to 3 `drafts`, mapped to their template | drafts, session owners |
| | `GET /api/library` | `GET files` | |
| | `GET /api/runs/{run_id}`, `GET /api/wf1/runs/{run_id}` | `GET drafts/{id}` (+ review) | |
| | `GET /api/wf1/runs?step=gaps\|whys` | `GET steps/{step}/runs` (+ `decisions` for `whys`) | |
| | `GET /api/wf1/tags?name=`, `GET /api/wf1/files/{id}/text` | file-name tag rules; `GET files/{id}/parsed` | |
| | `GET /api/validations/summary` | none: always `{agents: {}, total: 0}` | |
| Conversations | `GET/POST /api/agents/{agent}/sessions`, `GET /api/sessions/{sid}` | `GET steps/{step}/sessions`, `GET sessions/{sid}`; a new conversation exists only in memory until its first turn | yes |
| | `POST /api/sessions/{sid}/attachments`, `POST /api/library` | `POST files` (base64 JSON body decoded and re-sent as multipart) | pending attachments |
| | `DELETE /api/sessions/{sid}/attachments/{att}` | none | yes |
| Runs | `POST /api/sessions/{sid}/turns` | `POST steps/{step}/run` or `POST sessions/{sid}/turns`, then **polls progress for up to 280 s** before answering | yes |
| | `POST /api/steps/{step}/run` | `POST steps/{step}/run`, returns at once | progress token |
| | `GET /api/turns/{token}/progress` | `GET jobs/{job_id}/progress` | token map |
| Gates and blocks | `POST /api/gates/{gate_id}/decision` | `POST steps/{key}/decision` (`reject` → `request_changes`) | |
| | `PUT /api/blocks/text:{step}`, `POST /api/blocks/{block}/release` | `PUT steps/{step}/text`, `POST steps/{block}/release` | |
| | `POST /api/wf1/steps/{step}/recheck`, `POST /api/wf1/steps/whys/release` | `POST steps/{step}/recheck` or `release` | |
| Spaces | `GET/POST /api/wf1/spaces`, `POST /api/wf1/spaces/{id}/open`, `POST /api/reset` | `GET/POST /api/spaces`; switches the current space **for every user** | current space |
| Off | `/api/{anything else}`, `/spaces/{anything}` | `409 "This is not part of the PSD pilot backend yet."` | |

## 5. Shared shapes

### 5.1 `FileRecord` (`ingest.py:56`)
`{file_id, filename, file_type, size_bytes, s3_uri, uploaded_at, uploaded_by, status, label?, evidence_type?, study_id?, slot?, version?, page_count?, warnings: [], error?, error_code?, extracted_at?}`

### 5.2 `JobRecord` (`agent_runs.py:40`)
`{job_id, agent, status, revision_id, parent_revision_id?, created_at, started_at?, finished_at?, error?, message?}`. `revision_id` is the draft the job creates when it succeeds.

### 5.3 Space records (`flow/records.py`)
| Shape | Fields |
|---|---|
| `Space` | `space_id, name, brand, created_at, created_by, members: [user_id]` |
| `Actor` | `user_id, user_name, role` |
| `Session` | `session_id, step, user_id, created_at` |
| `Turn` | `turn_id, session_id, at, message, evidence_ids, job_id, revision_id, params` (`params` for 5 Whys: `gap_id, why_question, customer_segment, team_hypotheses`) |
| `Release` | `release_id, step, at, by: Actor, content, decision_id?` |
| `Recheck` | `recheck_id, step, at, by, because` |
| `FlowDecision` | `decision_id, gate_id, space_id, step, gate, decision, role, user_id, user_name, rationale, at, revision_id?, details` |
| `Review` (Red Team) | `revision_id, step, status, started_at, finished_at?, result?, error?` |

### 5.4 Agent outputs
The `output` of a draft is the agent's contract output: `contracts/behavior_gap.output.schema.json`, `contracts/five_whys.output.schema.json`; the Red Team review's `result` is `contracts/red_team.output.schema.json`. Generated from `agent/` by `agent.scripts.export_schemas`.

### 5.5 `DraftView` (`flow/drafts.py:77`)
`{revision_id, step, agent, created_at, released, output, sources, claims, evidence: [{filename, file_id}], trace, review: Review | null}`

### 5.6 `State` (`flow/service.py`, `Flow.state`)
```
{
  space: Space, me: UserView, progress: {released, total},
  components: [{id, number, name, workflow, owner, owner_label, agents, steps, status, later, soft}],
  steps: [{key, label, name, component, kind, owner, owner_label, agent, agent_name, decider, decider_label,
           gate, rationale, status, waiting_on, stale_because, released_at, running, later, requires, unlocks,
           can_act, can_decide, gate_id, latest_draft_id, job, decision, review_status, release,
           text: {text, saved_at, by} | null}],
  tasks: [{kind, step, title, role, role_label, component, mine}], my_task_count, next: string,
  biases: [string]
}
```
Step status, roll-up and tasks are computed on every read, never stored (spec D14).

## 6. What stops this running on Lambda as is

| # | Today | Why it breaks on Lambda | Direction already in the specs |
|---|---|---|---|
| 1 | `BackgroundTasks` run the agent call, Red Team review and document extraction after the response | Lambda freezes after the response; work is lost or delayed | Agents run async on AgentCore and write their own job state (E6); extraction in an S3-triggered ingest Lambda (E10) |
| 2 | Multipart uploads through the API | Body limit about 6 MB on Lambda | Presigned PUT straight to S3 (E11) |
| 3 | Every read lists S3 prefixes and rebuilds the space snapshot | Slow per poll, and the active-job check is racy across concurrent Lambdas | DynamoDB `backend-state` and agent-state tables (E7) |
| 4 | Startup `lifespan`: resolve extraction, write a health object, `fail_interrupted_jobs` | Runs on every cold start; failing "interrupted" jobs would kill live runs | Local dev only (enterprise-spec §5, AC-E7) |
| 5 | `X-Demo-User` header | Not authentication | API Gateway JWT authorizer (Entra), `identity.py` maps claims to roles |
| 6 | Static UI mounted at `/` | Not the API's job behind API Gateway | UI served separately (E3) |
| 7 | wf1 adapter: in-memory state, 280 s synchronous turns, one current space for everyone | API Gateway stops at about 29 s; memory does not survive across invocations | Fold into the backend as a second router over `Flow`, async turns, space id in every path (`docs/wf1-native-backend-draft.md`) |
| 8 | Legacy `/api/runs/*` group | Second lifecycle to carry | Drop if no page needs it (§3.4) |

## 7. Questions for review

1. **Which contract is the product API on Lambda:** the space flow (§3.3), the wf1 contract (§4), or both as two routers over one service? This decides D12 (which UI) and `docs/wf1-native-backend-draft.md` §8.
2. **Drop the legacy run API (§3.4)** and the Reference Library upload without a role check (§3.2), or keep them?
3. **Storage:** go straight to DynamoDB (E7) in the first Lambda cut, or keep S3 records first and accept the scan cost for the pilot?
4. **Async model:** confirm the agents report completion themselves (E6), so the API needs no worker; then `progress` reads job state only.
5. **Uploads:** confirm presigned PUT plus an ingest Lambda (E10, E11), which replaces both `POST …/files` and the adapter's base64 upload.
6. **Identity:** keep `X-Demo-User` for the first Lambda cut (dev only), or require the JWT authorizer from day one?
7. **Response models:** most routes return untyped `dict`s, so `/openapi.json` says little. Add Pydantic response models for every route as part of the move, so the contract is generated rather than documented by hand?
