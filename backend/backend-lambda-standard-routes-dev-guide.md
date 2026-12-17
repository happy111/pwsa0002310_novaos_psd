# DRAFT for review: developer guide for the Workflow API's standard routes (Lambda)

| Field | Value |
|---|---|
| Status | Developer guide, draft. It explains how to build the contract in `docs/backend-lambda-api.md` and changes nothing in it. Where this guide and that document disagree, that document wins: raise the difference, don't code around it |
| Scope | Every route on the **standard** function `workflow-api` (API Gateway HTTP API + Mangum). That is every route in `docs/backend-lambda-api.md` §3 except `POST /api/spaces/{s}/sessions/{sid}/turns`, which runs on the streaming function and is covered by `docs/backend-streaming-turns-pattern.md` |
| Follows | `docs/backend-lambda-api.md` (contract), `specs/enterprise-spec.md` v0.7 §5 to §8, `docs/dynamodb-agent-state-draft.md` (final, plus §11 addendum), `docs/s3-isolation-draft.md`, `specs/conversation-spec.md` v0.9 |
| Basis | The enterprise setup in the specs, not the PoC code in `backend/` |
| Date | 2026-12-14 |

## 1. What you are building

```
browser ── Authorization: Bearer <Entra token> ──► API Gateway HTTP API (JWT authorizer)
                                                        │ claims in the request context
                                                        ▼
                                  Lambda workflow-api: handler.py → Mangum → FastAPI
                                        │
            ┌───────────────────────────┼─────────────────────────────┬──────────────────────┐
            ▼                           ▼                             ▼                      ▼
   DynamoDB backend-state     DynamoDB agent state            S3 bucket                AgentCore
   META, MEMBER#, SESSION#,   JOB#, ACTIVE#, SLOTS#whys,     presign PUT (uploads),    InvokeAgentRuntime (Red Team, async)
   TURN#, BLOCK#, RECHECK#,   REV#, REVIEW#,                 GET parsed.json,          StopRuntimeSession
   RELEASE#, DECISION#,       TURN#<t>#HEAD, TURN#<t>#MSG,   revision and review
   FILE#; REFERENCE#<slot>    ACTIVE#session#<sid>           bodies
```

One function, one FastAPI app, about 30 routes. Each request:
1. arrives with claims already checked by API Gateway;
2. builds a `Principal`, loads what it needs from DynamoDB (and S3 for bodies);
3. applies the business rules in `Flow` (unchanged rules, new storage);
4. writes with conditional puts or one transaction;
5. answers with a Pydantic response model, well under 29 s (target under 2 s, streaming pattern §7).

Five rules you must not break (contract §1):

| # | Rule | In practice |
|---|---|---|
| 1 | No process state | No module-level caches of spaces, jobs or files. A warm Lambda may serve the next request for a different user and space. Config and boto3 clients at module level are fine |
| 2 | No background work | No `BackgroundTasks`, threads or `asyncio.create_task` that outlive the response. Lambda freezes after it answers |
| 3 | Under 29 s | Every AWS call has an explicit timeout. Nothing waits for an agent to finish |
| 4 | One service, one router | Business rules stay in `Flow`. Routes are thin; repositories only store |
| 5 | Computed on read | Step status, roll-up and tasks are computed from items on every read, never stored (spec D14) |

## 2. Module layout

Same layout as the streaming pattern (§5), so both functions share repositories and the service.

```
backend/src/backend/
  handler.py              Mangum(create_app(), lifespan="off"): the standard function's entry point
  app.py                  create_app(): routers, exception handlers, middleware; no static mount, no lifespan work when deployed
  identity.py             Principal from authorizer claims; demo mode only when PSD_AUTH_MODE=demo
  config.py               Settings from env: table names, bucket, KMS key, runtime ARNs, caps, deadlines
  api/
    deps.py               current_principal, space_access, services (FastAPI dependencies)
    errors.py             FlowError → {"detail": ...}; DynamoDB condition failures → 409
    platform.py           /health, /me, /demo-users, /samples
    spaces.py             /spaces, /spaces/{s}/state, /spaces/{s}/decisions
    evidence.py           /spaces/{s}/uploads, /files, /files/{id}, /files/{id}/parsed, /files/samples/{id}
    steps.py              text, release, recheck, decision, preflight
    runs.py               /steps/{key}/runs, /drafts/{revision_id}
    reference.py          /reference, /reference/{slot}/uploads, /reference/{slot}/{version}/parsed
    models.py             response models for the routes above
  conversation/           shared with the streaming function (streaming pattern §5)
    routes.py             POST /steps/{key}/sessions, GET /steps/{key}/sessions, GET /sessions/{sid},
                          GET /jobs/{job_id}/progress, POST /jobs/{job_id}/stop   (all standard)
                          POST /sessions/{sid}/turns lives in its own router, mounted only on the streaming function
    service.py, models.py
  flow/
    service.py            Flow: every business rule (pre-flight, owner and decider checks, gates, R-FL-x)
    snapshot.py           SpaceSnapshot: everything one space read returns, loaded in one go (§4.1)
    housekeeping.py       timeouts, stop resolution and the Red Team claim, run on read (§5)
  repositories/
    ports.py              Protocols: SpaceRepo, FileRepo, SessionRepo, ReleaseRepo, DecisionRepo, JobRepo, ...
    dynamo/               DynamoDB implementations; tx.py builds TransactWriteItems across both tables
    s3.py                 BodyStore (get revision and review bodies, parsed.json), Presigner
    memory/               in-memory fakes with the same conditional semantics, for unit tests
  agents/
    runtime.py            AgentRuntime: invoke_async(), stop(); AgentCore and local implementations
```

The streaming function imports the same package and mounts only the turn-start router. The standard function must not mount it.

## 3. Request pipeline

### 3.1 Entry point
```python
# handler.py
from mangum import Mangum
from backend.app import create_app

app = create_app()                       # built once per cold start; holds clients and config only
handler = Mangum(app, lifespan="off", api_gateway_base_path=None)
```
`lifespan="off"`: the PoC's startup work (extraction check, `fail_interrupted_jobs`) must never run when deployed (enterprise-spec §6.4). Keep it behind `PSD_AUTH_MODE=demo` / local only.

### 3.2 Identity (enterprise-spec §5.2)
```python
# api/deps.py
def current_principal(request: Request) -> Principal:
    if settings.auth_mode == "demo":
        return demo_principal(request.headers.get("X-Demo-User"))      # 401 if missing
    claims = request.scope["aws.event"]["requestContext"]["authorizer"]["jwt"]["claims"]
    return principal_from_claims(claims)
```
- `principal_from_claims`: `id = oid`, `name`, `roles` parsed as a list or as the string form HTTP APIs pass (`"[ipst insights]"`).
- No claims: 401. No known role (`ipst`, `insights`, `functional`): 403. More than one pilot role: `[OPEN: Q-E1]`.
- Never trust a role, user id or name from the body or a header in `entra` mode.

### 3.3 Space access
One dependency on every `/spaces/{s}/*` route:
```python
async def space_access(space_id: UUID, who: Principal = Depends(current_principal)) -> SpaceAccess:
    meta = await repos.spaces.get_meta(space_id)                # GetItem PK=SPACE#<s>, SK=META
    if meta is None:
        raise FlowError(404, "No space with that id")
    if not await access_policy.allows(meta, who):               # role only, or MEMBER# lookup: [OPEN: Q-E5]
        raise FlowError(403, "You are not a member of this space")
    return SpaceAccess(meta, who)
```
Keep `access_policy` behind one interface so the Q-E5 answer changes one class.

### 3.4 Errors
| Source | Status | Body |
|---|---|---|
| `FlowError(status, message)` | as raised | `{"detail": "<one sentence>"}` |
| `FlowError(422 or 409, message, missing=[..])` | as raised | `{"detail": {"message", "missing": [..]}}` |
| Pydantic body validation | 422 | FastAPI's default list |
| `ConditionalCheckFailedException`, `TransactionCanceledException` with a `ConditionalCheckFailed` reason | 409 | The message for the item that failed (§4.3) |
| Anything else | 500 | `{"detail": "Something went wrong on our side. Try again."}`; log the request id, never content |

Every message is one sentence that says what happened and what to do, with no em dashes (it is shown in the UI).

### 3.5 Response models
Every route declares `response_model=` (contract §2). `/openapi.json` is then the contract the UI codes against. Name models after the shapes in `docs/backend-api-inventory.md` §5 (`Space`, `FileRecord`, `State`, `DraftView`, ...) so the two documents stay comparable. Request models forbid extra fields (`extra="forbid"`); a response returns only the fields its model declares.

## 4. Data access

### 4.1 The space snapshot
`GET /state`, `GET /decisions`, `GET /files`, `GET /steps/{key}/runs`, release, recheck and decision all need the same picture of a space. Load it once per request:

```python
async def load_snapshot(space_id: UUID) -> SpaceSnapshot:
    backend, bg, fw, rt = await asyncio.gather(
        q.query_all(BACKEND_TABLE, pk=f"SPACE#{space_id}"),
        q.query_all(AGENT_TABLE,   pk=f"SPACE#{space_id}#AGENT#behavior_gap"),
        q.query_all(AGENT_TABLE,   pk=f"SPACE#{space_id}#AGENT#five_whys"),
        q.query_all(AGENT_TABLE,   pk=f"SPACE#{space_id}#AGENT#red_team"),
    )
    return SpaceSnapshot.from_items(backend, bg, fw, rt)
```
- **Strongly consistent** (`ConsistentRead=True`) on all four. A user who just decided must see the decision on the next poll.
- **`query_all` pages.** A `Query` returns at most 1 MB; follow `LastEvaluatedKey` until it is absent. A busy space passes 1 MB.
- **Run the four in parallel** (aioboto3, or boto3 in a thread pool). Sequential reads cost four round trips on every poll.
- **Narrow reads** for routes that need one item: `GET /files/{id}` is a `GetItem` on `FILE#<id>`, not a snapshot. Use the snapshot only where rules need the whole space.
- **Ignore items with an unknown `schema_version`** rather than failing the read; log the key.

### 4.2 Repositories
`Flow` depends on the Protocols in `repositories/ports.py`, never on boto3. Each Protocol has a DynamoDB implementation and an in-memory fake that enforces the same conditions (create only, status moves only from the expected status), so unit tests catch race logic without AWS.

Item rules to implement (enterprise-spec §7.1, agent-state draft §3, §4, §11):

| Item | Table / PK | Write rule the API enforces |
|---|---|---|
| `META`, `MEMBER#`, `SESSION#`, `TURN#`, `RELEASE#`, `DECISION#`, `RECHECK#` | `backend-state` / `SPACE#<s>` | Create only (`attribute_not_exists(PK)`) |
| `BLOCK#<step>#<id>` | `backend-state` / `SPACE#<s>` | Create only; the latest block is the current text |
| `FILE#<file_id>` | `backend-state` / `SPACE#<s>` | Created `uploading` by the API; status moves only forward, by the ingest Lambda |
| `FILE#` under `REFERENCE#<slot>` | `backend-state` / `REFERENCE#<slot>` | As above, keyed by version |
| `JOB#`, `ACTIVE#`, `SLOTS#whys` | agent state / `SPACE#<s>#AGENT#<a>` | The standard function writes these only for timeouts (W4, W4c) and the Red Team claim (W5) |
| `TURN#<t>#HEAD` | agent state | Only `stop_requested` (W9) or failed past deadline (W4c) |
| `REV#`, `TURN#<t>#MSG`, `REVIEW#` results | agent state | Never written by the API; read only |

### 4.3 Transactions and 409s
```python
# repositories/dynamo/tx.py
async def write(self, items: list[TxItem], token: str | None = None) -> None:
    try:
        await self.client.transact_write_items(TransactItems=[i.spec for i in items if i],
                                               ClientRequestToken=token)
    except ClientError as e:
        if e.response["Error"]["Code"] == "TransactionCanceledException":
            reasons = e.response.get("CancellationReasons", [])
            for item, reason in zip(items, reasons):
                if reason.get("Code") == "ConditionalCheckFailed":
                    raise FlowError(409, item.conflict_message)
        raise
```
- Each `TxItem` carries the 409 message for its own condition ("This gate already has a decision.", "This gate has moved on. Reload to see what is at the gate now."). `CancellationReasons` comes back in item order.
- **`ClientRequestToken`** makes a retried transaction idempotent for 10 minutes. Derive it from ids the request already has (for example `decision:<gate_id>`) so an API Gateway retry does not produce a second 409.
- A transaction can span both tables (agent-state draft W1) and holds up to 100 items.
- Never read-then-write without a condition. Two Lambda instances will race.

## 5. Read-time housekeeping

Because nothing runs in the background, reads clean up (enterprise-spec §6.1 step 5, §6.4; agent-state draft W4, W4c, W5). `flow/housekeeping.py` runs on the snapshot before `Flow` computes state:

| Found on read | Action | Condition |
|---|---|---|
| `JOB#` `running` past `deadline` | W4: job → `failed` (`error = timeout`), delete `ACTIVE#<scope>`, free the 5 Whys slot, remove `gsi1pk`/`gsi1sk`; for a chat turn also W4c: head → `failed`, delete `ACTIVE#session#<sid>`. Then `StopRuntimeSession` on `<job_id>-<agent>` | `status = running AND deadline < :now` |
| `TURN#<t>#HEAD` `running` with `stop_requested`, past the grace period | End as `stopped` (streaming pattern §6.5) | `state = running AND attribute_exists(stop_requested)` |
| A `REV#` with no `REVIEW#` | W5: put `REVIEW#` (`running`), the Red Team `JOB#` and `ACTIVE#review:<scope>`, then `InvokeAgentRuntime` on Red Team | each `attribute_not_exists` |
| A `REVIEW#` `running` past its deadline | Review → `failed`, lock deleted. Never holds up the step (RT-1, RT-4) | `status = running AND deadline < :now` |
| `FILE#` `uploading` past its URL expiry | Shown as `failed` ("The upload did not finish. Upload the file again.") in the response; no write needed (contract §5 gap 3) | |

Rules:
- **A lost race is not an error.** If the condition fails, another instance did it: re-read that item and carry on.
- **Calls to AgentCore happen inline, after the transaction,** with a short timeout (about 3 s). `InvokeAgentRuntime` for Red Team returns `{"accepted": job_id}` in about 1 s. If the invoke fails, end the review `failed` with the same conditions; if `StopRuntimeSession` fails, log the job id only and move on (layer 3, the session lifetime cap, still ends the run).
- **Which routes run it:** `GET /state` (all of it), `GET /jobs/{job_id}/progress` and `GET /sessions/{sid}` (only their own turn's timeout and stop). Other reads don't, to keep them cheap.
- **After housekeeping writes, patch the snapshot in memory** with the new statuses rather than querying again.

## 6. Routes

Paths are under `/api`. Errors follow §3.4. "Snap" means the §4.1 snapshot.

### 6.1 Platform

**`GET /health`** · public
- Returns `{ok, agents, extraction, storage, models}` computed per call: config values, and a cheap `GetItem`/`HeadBucket` only if needed. No agent pings.
- `?deep=true`: also checks each AgentCore runtime's status and the extraction gateway, each with a 2 s timeout. Whether `?deep=true` stays public like plain `/health` is `[OPEN]`.

**`GET /me`** · any user → `UserView {id, name, initials, role, role_label}`, `id` = `oid`. No storage.

**`GET /demo-users`** · public, demo mode only → `{users, note}`; `404` when `PSD_AUTH_MODE != demo`. Exclude it from the JWT authorizer only in the local setup.

**`GET /samples`** · any user → `{samples, texts}` from packaged config. No storage.

### 6.2 Spaces and state

**`GET /spaces`** · any user → `{spaces: [Space]}`
- Role-only access (today): all `META` items; membership: the `MEMBER#` index `[OPEN: Q-E5]`. Never return a space the caller cannot open.

**`POST /spaces`** · `ipst` → `201 Space`
- Body `{name (1..200), brand (1..200)}`, extra fields forbidden. `403` for other roles.
- One transaction: `Put META` (+ `MEMBER#` items if membership) with `attribute_not_exists`. The `space_id` is a new UUID.

**`GET /spaces/{s}/state`** · member → `State` + `running`
1. `space_access`, then snap.
2. Housekeeping (§5).
3. `Flow.state(snap, who)`: components, steps with status and permissions, tasks, `next`, `biases`, as today (inventory §5.6).
4. `running`: one entry per `ACTIVE#` item (gaps, each `whys#<gap_id>`, each review): `{agent, step, gap_id, phase, started_at, deadline, started_by_role}`, from the lock and its `JOB#`. The starter's role, never their name (flow spec §10 rules 4 and 9).
- This is the UI's polling route. Keep it to the four queries plus housekeeping writes.

**`GET /spaces/{s}/decisions`** · member → `{decisions: [FlowDecision + {step_name, component, role_label}]}`, newest first. Query `begins_with(SK, "DECISION#")`; sort by `at` in code (the gate id is not time-ordered).

### 6.3 Evidence (presigned uploads)

**`POST /spaces/{s}/uploads`** · member → `201 {file: FileRecord, upload: {url, headers, expires_at}}`
1. Body: `{filename, size_bytes, content_type, label?}` (SoG) or `{filename, size_bytes, content_type, evidence_type, study_id}` (PMR). Exactly one of the two shapes.
2. Checks before any bytes move: file type from the extension and `content_type` (PMR has its own allowed list) → `415`; `size_bytes` over the limit → `413`; PMR without `study_id` → `422`; `label` and `evidence_type` from the agent schemas' enums.
3. `file_id = uuid4()`. Put `FILE#<file_id>` with `status = uploading`, `uploaded_by = oid`, the S3 key, `attribute_not_exists`.
4. Presign a PUT for exactly that key, valid about 5 minutes, with `ServerSideEncryption=aws:kms`, the key id and `If-None-Match: *` signed in. Return the headers the browser must send.
- **Key:** `files/<s>/<file_id>/source` (enterprise-spec §7.2), or `files/<s>/<file_id>/source/<name>` if the S3 isolation draft is approved. Build it in one function.
- **Size:** a presigned PUT cannot enforce `size_bytes`. The ingest Lambda checks the real object size and fails the file if it is over the limit (or switch to a presigned POST with `content-length-range`, S3 isolation draft §7.3).
- **CORS:** the bucket needs a CORS rule for the UI's origin (PUT, the signed headers) `[OPEN: Q-E2]`.

**(browser) `PUT <url>`** and **(S3 event → ingest Lambda)**: not this function. The ingest Lambda moves `FILE#` `uploading → extracting → ready | partial | failed` and writes `parsed.json` and `pages/`.

**`GET /spaces/{s}/files`** · member → `{files: [FileRecord]}`. Query `begins_with(SK, "FILE#")`. Apply the `uploading`-past-expiry rule (§5). The UI polls this for extraction status.

**`GET /spaces/{s}/files/{file_id}`** · member → `FileRecord`. `GetItem` on `FILE#<file_id>`; `404` if absent.

**`GET /spaces/{s}/files/{file_id}/parsed`** · member → `Parsed`
- `404` with the file's status while it is not `ready` or `partial`.
- Read `parsed.json` from S3. Lambda's response limit is 6 MB: above about 5 MB return a presigned GET instead of the body `[OPEN: the exact threshold and response shape]`.

**`POST /spaces/{s}/files/samples/{sample_id}`** · member → `201 FileRecord` (`ready`)
- Server-side `CopyObject` of the sample's source and `parsed.json` into the space's file keys (SSE-KMS on the copy), then put `FILE#` as `ready`. No extraction.
- Idempotent by filename, as today: if a `FILE#` with the sample's filename exists, return it.
- Where sample files live in the enterprise bucket is not specified `[OPEN]`.

### 6.4 Human steps and gates

All four: `space_access`, snap, then `Flow` checks the step's status and the caller's right (owner acts, decider decides, R-FL-4). Steps outside the pilot (`lsa amb insight bt mob pfs met`) answer `409 … is in a later phase`.

**`PUT /spaces/{s}/steps/{key}/text`** · step owner, human step → `Block {block_id, step, text, saved_at, by}`
- `{text (≤20000)}`. `409` agent step or waiting; `422` empty.
- Put `BLOCK#<step>#<block_id>`, create only. The block id is time-ordered (ULID or `<iso>#<uuid>`) so the latest sorts last.

**`POST /spaces/{s}/steps/{key}/release`** · step owner, ungated step → `201 {release, unlocks}`
- `{revision_id?}`, required for `whys` (the draft being released). `409` gated step, waiting, still drafting, newer draft exists, nothing new.
- For `whys`: the `REV#` must exist in the `five_whys` partition, belong to the step and be the latest for its gap `[OPEN: Q-E14 changes what a whys release holds]`.
- Put `RELEASE#<step>#<release_id>`, create only. `unlocks` is computed from the new snapshot.

**`POST /spaces/{s}/steps/{key}/recheck`** · step owner, gated step → `201 Recheck`
- `409` if the step is not stale or not gated. Put `RECHECK#<step>#<id>`, create only (contract §5 gap 1: the item is proposed, not yet in the table design).

**`POST /spaces/{s}/steps/{key}/decision`** · the step's decider → `201 {decision, release, unlocks}`
- `DecisionRequest` as today (inventory §3.3). `Flow` checks: `gate_id` is what is at the gate now (else `409` gate moved), choices complete (else `422` with `missing`), rationale where required, bias from `state.biases`.
- One transaction: `Put DECISION#<gate_id>` (`attribute_not_exists`, so a second decision is `409`) and, for `approve` / `select`, `Put RELEASE#<step>#<id>`. `request_changes` writes the decision only.
- Record `user_id = oid`, `user_name` from the token, and the role (enterprise-spec §5.2). Never a typed name.
- `ClientRequestToken = "decision:<gate_id>:<oid>"`.

### 6.5 Agent steps (`gaps`, `whys`), except starting a turn

**`POST /spaces/{s}/steps/{key}/preflight`** · member → `{ok, missing}`
- `StepInputs` body. Read only; never fails on missing inputs, only reports them. Pre-flight rules as inventory §3.3. The inventory's `?session_id=` (follow-up pre-flight) is not in the contract table: keep it or drop it with the contract owner.

**`POST /spaces/{s}/steps/{key}/sessions`** · step owner → `201 {session_id, step, agent}`
- `{evidence_ids?}`. `422` if `{key}` is not an agent step, or pre-flight fails (`{message, missing}`); `409` step waiting or released; `403` not the owner.
- Put `SESSION#<sid>` (`owner_oid`, step, agent, created_at), create only. No job, no lock: those come with the first turn, on the streaming function.
- Sessions with no turn are left out of session lists (streaming pattern §4).

**`GET /spaces/{s}/steps/{key}/sessions`** · any member, own sessions only → `{sessions: [Session]}`
- Query `begins_with(SK, "SESSION#")`, filter `owner_oid = who.id` and `step = key`, drop sessions with no `TURN#`.

**`GET /spaces/{s}/sessions/{sid}`** · session owner only → `{session, turns: [Turn + {job, message}], active_turn}`
- `403` for anyone but the owner ("Reviewers see the draft, not the conversation").
- `SESSION#` and its `TURN#` items from `backend-state`; for each turn, its `JOB#` and `TURN#<t>#MSG` from the turn's agent partition (`BatchGetItem`, up to 100 keys per call, consistent reads); `ACTIVE#session#<sid>` for `active_turn: {turn_id, job_id, agent} | null`.
- Run the turn's timeout and stop check (§5) on the active turn first, so a reload never shows a dead turn as running.

**`GET /spaces/{s}/jobs/{job_id}/progress?agent=`** · the run's starter only → `{job, turn_id, state, phase, agent, elapsed_seconds, done, message, revision_id, review_status}`
1. `agent` is required (`422` if absent or unknown): it names the partition (contract §5 gap 5).
2. `GetItem JOB#<job_id>` in `SPACE#<s>#AGENT#<agent>`; `404` if absent. `403` unless `job.started_by = who.id`.
3. `GetItem TURN#<t>#HEAD`. Run the timeout and stop check (§5) for this turn.
4. Once the head has ended: `GetItem TURN#<t>#MSG` for `message`, and `REVIEW#<revision_id>` in the `red_team` partition for `review_status`.
- `done` is `state != running`. `elapsed_seconds` from `started_at` to `finished_at` or now.
- This is polled every 1 to 2 s by a chat that lost its stream. Keep it to `GetItem`s, no snapshot.
- The streaming pattern §4.2 lists a slightly different shape (`session_id`, `kind`, `deadline`, no `job` object). Agree one shape before building (§8).

**`POST /spaces/{s}/jobs/{job_id}/stop?agent=`** · the run's starter only → `202 {state: "stopping"}`
1. Load `JOB#` as for progress; `403` unless the starter.
2. W9: `UpdateItem TURN#<t>#HEAD SET stop_requested = true` if `state = running`. If the condition fails, the turn already ended: answer `409` ("This run has already finished.") `[OPEN: or 202 with the final state]`.
3. `StopRuntimeSession` on `<job_id>-<agent>` with a short timeout. A failure is logged with the job id only; the agent still sees the stop request on its next head write.
- The API never writes `stopped` here; the agent does (W3c), or the next read does after the grace period (§5).

**`GET /spaces/{s}/steps/{key}/runs`** · member → `{runs: [..]}` as today (inventory §3.3), newest first
- From the snap: `JOB#` items of the step's agent, joined with `REV#` (model id, parent), `REVIEW#` (status, readiness, flag count), `DECISION#` and `RELEASE#` (released, decision). `latest` per gap for `whys`.
- `item_count` on `REV#` means no S3 read is needed for the list.

**`GET /spaces/{s}/drafts/{revision_id}`** · member → `DraftView`
1. Find `REV#<revision_id>` in the snap (either agent partition); `404` if absent. A body in S3 with no `REV#` does not exist as far as the API is concerned (enterprise-spec §6.4).
2. Read the body from `REV#.s3_key`; never build the key yourself (its layout differs between enterprise-spec §7.2 and the S3 isolation draft).
3. Hash the bytes; if `sha256` differs from `REV#.sha256`, do not return the draft, emit the integrity alarm metric, and answer an error `[OPEN: status code and message]` (enterprise-spec §6.2).
4. Attach `REVIEW#` and, if `done`, its body (same hash check). Output, sources, claims, evidence, trace: never the conversation.

### 6.6 Reference Library

**`GET /reference`** · any user → `{slots: [{…slot definition, versions: [FileRecord]}]}`, versions newest first. Slot definitions come from config; query each `REFERENCE#<slot>` partition in parallel.

**`POST /reference/{slot}/uploads`** · SME role `[OPEN: which role]` → `201 {file, upload}`
- As `POST /spaces/{s}/uploads`, under `REFERENCE#<slot>` and `reference/<slot>/<version>/...`. `404` unknown slot.
- Version: read the latest version, put `FILE#<version+1>` with `attribute_not_exists`; on a conflict, re-read and retry once, then `409`.
- The role check is new (today any user can upload here, contract §5 gap 6).

**`GET /reference/{slot}/{version}/parsed`** · any user → `Parsed`; `404` while not extracted, as for space files.

## 7. Configuration and deployment

### 7.1 Function
| Setting | Value |
|---|---|
| Runtime | Python 3.12, arm64 |
| Handler | `backend.handler.handler` |
| Memory / timeout | 1024 MB `[to tune]` / 29 s (API Gateway's limit; routes target under 2 s) |
| API | HTTP API, JWT authorizer (Entra issuer and audience `api://<api-app-id>`), routes `ANY /api/{proxy+}`; `/api/health` (and `/api/demo-users` locally) without the authorizer |
| Tags | The Novartis standard tags from `cdk/config/<env>.json` on the function, role, log group and API |

### 7.2 Environment
Read once in `config.py`. Table names and ARNs come from the SSM parameters the table stacks publish (`/<app_prefix>/<env>/<table>-table-name`), resolved at deploy time, not hardcoded.

| Setting | Purpose |
|---|---|
| `PSD_AUTH_MODE` | `entra` in every deployed environment; `demo` only locally |
| Backend-state and agent-state table names | §4 |
| Bucket name, KMS key ARN | Presigning, body reads |
| Runtime ARN per agent | Red Team invoke, `StopRuntimeSession` |
| 5 Whys parallel cap | Q-E15 (5) |
| Turn and review deadlines | NFR-E5 limit, the stop grace period |
| Upload size limit, URL lifetime | §6.3 |

### 7.3 IAM (the Workflow API role)
- DynamoDB: read and write items on both tables (`GetItem`, `BatchGetItem`, `Query`, `PutItem`, `UpdateItem`, `DeleteItem` for `ACTIVE#` only, `TransactWriteItems` via per-item actions). No table-level admin actions.
- S3: the Workflow API column of S3 isolation draft §7.3: create-only on `source/` (presigning), read `parsed.json`, `revisions/`, `reviews/`. No delete.
- AgentCore: `InvokeAgentRuntime` (only Red Team from this function; the streaming function invokes Behavior Gap and 5 Whys) and `StopRuntimeSession` on the three runtimes.
- KMS: through S3 and DynamoDB only (`kms:ViaService`).

### 7.4 Logs and metrics
Content-free (strategy flow spec §10 rule 11): route, status, latency, space id, job id, turn id, counts. Never file names, messages, draft text, rationale or user names. Metrics: draft integrity failures, timeouts applied on read, Red Team claims, 409s by reason.

## 8. Open points that block or shape the build

| # | Point | Affects |
|---|---|---|
| 1 | Q-E5: role-only or membership access | `space_access`, `GET /spaces`, `POST /spaces` |
| 2 | Q-E14: 5 Whys on several gaps, and what a `whys` release holds | `release`, `runs`, `state` |
| 3 | Q-E2: one host or CORS | API Gateway and bucket CORS |
| 4 | `backend-state` table design (contract §5 gap 2), including `RECHECK#` and `MEMBER#` | Every repository in `backend-state` |
| 5 | Progress response shape differs between `docs/backend-lambda-api.md` §3.4 and `docs/backend-streaming-turns-pattern.md` §4.2 | `GET /jobs/{job_id}/progress`, its response model |
| 6 | `POST /preflight?session_id=` (inventory) is not in the contract | Pre-flight for follow-up turns |
| 7 | Status code for a draft that fails its hash check; Stop on an ended turn | `GET /drafts`, `POST /stop` |
| 8 | Large `parsed.json`: threshold and presigned-GET response shape | `GET …/parsed` |
| 9 | Where sample files live in the enterprise bucket | `POST /files/samples/{id}` |
| 10 | Which role is the SME | `POST /reference/{slot}/uploads` |

## 9. Testing

| Level | What | How |
|---|---|---|
| Unit | Every route's happy path and each listed error, through `TestClient` with in-memory repositories and a fake `AgentRuntime` | `cd backend && uv run pytest` |
| Unit | Identity: claims as list and as string, no claims (401), unknown role (403), demo mode off in `entra` | |
| Unit | Races: two decisions on one gate (one `201`, one `409`); two Red Team claims (one invoke); a timeout and an agent result on the same job (one wins, no `REV#` after the deadline, AC-E16) | Fakes that enforce the same conditions, then the same tests against DynamoDB Local |
| Unit | Housekeeping: overdue job and turn, stop after grace period, `uploading` past expiry | Fixed clock |
| Unit | Response models: `/openapi.json` builds and every route has a model | |
| Integration | Repositories against a dev table and a test S3 prefix; presigned PUT with and without the SSE-KMS and `If-None-Match` headers | `uv run pytest -m aws`, never the real prefix |
| End to end | Upload → extraction → pre-flight → session → (streaming turn) → progress → decision | `tests/e2e/` against `PSD_PREFIX=psd-engine/test/e2e` |
