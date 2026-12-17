# Workflow API walkthrough: one route at a time, in the order a user meets them

| Field | Value |
|---|---|
| Status | Explainer, draft. Describes what each route does and why, for understanding. Changes no contract |
| Contract | `docs/backend-lambda-api.md` (wins on any difference) |
| Build detail | `docs/backend-lambda-standard-routes-dev-guide.md` (standard routes), `docs/backend-streaming-turns-pattern.md` (the streaming turn) |
| Date | 2026-12-14 |

## The order

| # | Route(s) | The user's moment |
|---|---|---|
| 1 | `GET /me` | The app opens: who am I, what is my role? |
| 2 | `GET /spaces` | Which spaces can I open? |
| 3 | `POST /spaces` | The Strategy owner creates a space |
| 4 | `GET /spaces/{s}/state` | The workspace screen |
| 5 | `POST /uploads`, browser PUT to S3, `GET /files` | Adding evidence |
| 6 | `PUT /steps/{key}/text`, `POST /release` | Human steps |
| 7 | `preflight`, `POST /sessions`, the streaming turn, `progress`, `stop`, `GET /sessions/{sid}` | Running an agent |
| 8 | `GET /runs`, `GET /drafts/{id}` | Reading results |
| 9 | `POST /decision`, `GET /decisions`, `POST /recheck` | Gates |
| 10 | `/reference/*` | The SME's Reference Library |

`GET /health` is public and reports system status; it is not part of the user's flow.

---

## 1. `GET /api/me`: who am I?

**Why it comes first.** When the app opens, it signs the user in with Entra, gets an access token, and must know who the person is and what role they hold. Everything on screen depends on it: which tasks show, whether "Create space" appears, whether they can approve a gate.

### What happens

```
Browser                        API Gateway                    Lambda (workflow-api)
  │ GET /api/me                   │                                │
  │ Authorization: Bearer <token> │                                │
  ├──────────────────────────────►│ 1. JWT authorizer checks token │
  │                               │    (signature, issuer,         │
  │                               │     audience, expiry)          │
  │                               │    bad → 401, Lambda never runs│
  │                               ├───────────────────────────────►│ 2. Read claims from request context
  │                               │                                │ 3. Build Principal: oid, name, roles
  │                               │                                │ 4. Check role is ipst / insights / functional
  │◄──────────────────────────────┴────────────────────────────────┤ 5. Return UserView
```

1. **The browser** sends `Authorization: Bearer <access token>`. It never sends a role or a name of its own.
2. **API Gateway** validates the token before our code runs. Missing, expired or fake: `401` at once.
3. **The Lambda** reads the claims API Gateway already checked: `oid` (the user's permanent Entra id), `name`, and `roles` (the app roles assigned in Entra).
4. **`identity.py`** turns them into a `Principal`. No pilot role: `403`.
5. **The response** goes back. No DynamoDB, S3 or agent is touched.

### Request and response

```http
GET /api/me
Authorization: Bearer eyJ...
```

```json
{
  "id": "3f2a9c1e-...",
  "name": "Alex Example",
  "initials": "AE",
  "role": "insights",
  "role_label": "Insights lead"
}
```

`id` is the Entra `oid`, stable for this user.

| Role | Label | What it lets the user do later |
|---|---|---|
| `ipst` | Strategy owner | Create spaces, own Sources of growth, decide the `branch` gate |
| `insights` | Insights lead | Run Behavior Gap and 5 Whys, decide the gaps gate |
| `functional` | Functional strategy owner | Later-phase steps |

### Errors

| Status | When | What the UI does |
|---|---|---|
| `401` | Token missing, expired or invalid (API Gateway) | Refreshes the token once, then asks the user to sign in again |
| `403` | Valid token, no pilot role | Says the user has no access to the PSD pilot and who to ask |
| `[OPEN: Q-E1]` | More than one pilot role | Not decided |

### Worth knowing
- **The server decides the role, never the client.** Every later route builds the same `Principal` from the token; `/me` only shows the user what the server will enforce anyway.
- **`id` is what gets stored** as `started_by`, `owner_oid` and on decisions, so it must stay the same across sign-ins. That is why it is the `oid`, not the email or name.
- **Locally**, with `PSD_AUTH_MODE=demo`, the header `X-Demo-User` replaces the token and `GET /demo-users` lists the fake users. Neither exists when deployed.

---

## 2. `GET /api/spaces`: which spaces can I open?

**Why it comes next.** Once the app knows who the user is, it shows the list of spaces they can work in. A space is one brand's strategy piece of work: its evidence, its steps, its drafts and decisions all live inside it. Nothing else in the app works until the user picks one.

### What happens

```
Browser                        API Gateway             Lambda (workflow-api)                DynamoDB backend-state
  │ GET /api/spaces               │                        │                                      │
  │ Authorization: Bearer <token> │                        │                                      │
  ├──────────────────────────────►│ 1. token checked       │                                      │
  │                               ├───────────────────────►│ 2. Principal from claims (as /me)    │
  │                               │                        │ 3. Which spaces may this user see? ─►│ META items (role only)
  │                               │                        │                                      │ or MEMBER# index (membership)
  │                               │                        │◄─────────────────────────────────────┤
  │◄──────────────────────────────┴────────────────────────┤ 4. Return {spaces: [Space]}          │
```

1. **Token and identity** exactly as in route 1. Every route from here on starts this way.
2. **The access rule** decides which spaces come back. This is not decided yet (`[OPEN: Q-E5]`):

   | Option | Who sees a space | How the Lambda finds them |
   |---|---|---|
   | Role only (today's behavior, kept until Q-E5 is answered) | Everyone with a pilot role sees every space | Read every space's `META` item |
   | Membership | Only users listed as members of the space | Read the user's `MEMBER#` entries through an index keyed by user |

3. **Each space's `META` item** (`PK = SPACE#<space_id>`, `SK = META`) holds its name, brand, creator and creation time. The list needs only these items, nothing from inside the space: no files, steps or jobs. That keeps this call cheap.
4. **The response** is the list. Agents, S3 and the agent state table are not touched.

### Request and response

```http
GET /api/spaces
Authorization: Bearer eyJ...
```

```json
{
  "spaces": [
    {
      "space_id": "7d1e4b2a-...",
      "name": "2027 brand plan",
      "brand": "Brand A",
      "created_at": "2026-12-10T09:14:02Z",
      "created_by": "3f2a9c1e-...",
      "members": ["3f2a9c1e-...", "a81c..."]
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `space_id` | UUID; every later route puts it in the path (`/spaces/{s}/...`) |
| `name`, `brand` | What the Strategy owner typed when creating it |
| `created_at`, `created_by` | When, and the creator's `oid` |
| `members` | User `oid`s. Meaningful only if Q-E5 chooses membership |

An empty list is a normal answer, not an error: `{"spaces": []}`. The UI then shows an empty state, with "Create space" only for the Strategy owner (route 3).

### Errors

| Status | When |
|---|---|
| `401` / `403` | As route 1 |

There is no `404` here: no matching space is an empty list.

### Worth knowing
- **Never return a space the user cannot open.** If the list shows it, the user can click it, and `/spaces/{s}/*` must then let them in. The list and the per-space check (`space_access`, route 4) use the same rule, from one place in the code.
- **Listing every `META` needs an index.** The table's partition key is the space, so "all spaces" is not one partition. Without an index it is a `Scan`, which is slow and costly as the table grows. The `backend-state` table design (still a separate draft) must add an index for this: by user for membership, or one listing every `META` for role only.
- **Order** is not set by the contract. Newest first is the natural choice; agree it with the UI.
- **The UI calls this once on open** and again after creating a space. It is not polled.

---

## 3. `POST /api/spaces`: the Strategy owner creates a space

**Why it comes next.** With no space, there is nothing to work on. The Strategy owner starts the piece of work by creating a space for a brand. Every later route lives under that space's id.

### What happens

```
Browser (Strategy owner)       API Gateway             Lambda (workflow-api)                    DynamoDB backend-state
  │ POST /api/spaces              │                        │                                          │
  │ {name, brand}                 │                        │                                          │
  ├──────────────────────────────►│ 1. token checked       │                                          │
  │                               ├───────────────────────►│ 2. Principal; role must be ipst, else 403│
  │                               │                        │ 3. Validate body, else 422               │
  │                               │                        │ 4. New space_id (UUID)                   │
  │                               │                        │ 5. Put META (+ MEMBER#), create only ───►│ PK = SPACE#<space_id>
  │                               │                        │◄─────────────────────────────────────────┤
  │◄──────────────────────────────┴────────────────────────┤ 6. 201 Space                             │
```

1. **Token and identity** as route 1.
2. **Role check.** Only `ipst` (Strategy owner) may create a space. Anyone else gets `403`. The role comes from the token, never from the body.
3. **Body check.** `name` and `brand`, each 1 to 200 characters. Any other field is refused (`422`), so the client cannot slip in a `created_by`, `members` or `space_id`.
4. **The server makes the id.** `space_id` is a new UUID. The client never chooses it.
5. **One write** to `backend-state`, under the new partition `SPACE#<space_id>`:
   - `META`: name, brand, `created_at`, `created_by` (the caller's `oid`).
   - `MEMBER#<oid>` items, only if Q-E5 chooses membership.

   The write is conditional (`attribute_not_exists`), as every create in this API is. With a fresh UUID it never collides; the condition is there so no code path can ever overwrite a space.
6. **The response** is the new space, `201 Created`.

Nothing else is created. Steps, tasks and their status are not stored: they are computed from the space's items on every read (spec D14). A brand-new space with only a `META` item is a complete, valid space.

### Request and response

```http
POST /api/spaces
Authorization: Bearer eyJ...
Content-Type: application/json

{"name": "2027 brand plan", "brand": "Brand A"}
```

```json
201 Created
{
  "space_id": "7d1e4b2a-...",
  "name": "2027 brand plan",
  "brand": "Brand A",
  "created_at": "2026-12-14T10:02:11Z",
  "created_by": "3f2a9c1e-...",
  "members": ["3f2a9c1e-..."]
}
```

### Errors

| Status | When | Example `detail` |
|---|---|---|
| `401` | Token problem | (API Gateway) |
| `403` | Caller is not the Strategy owner | "Only the Strategy owner can create a space." |
| `422` | `name` or `brand` empty or over 200 characters, or an extra field | Pydantic's field errors |

### What the user sees next
The UI adds the space to its list (or calls `GET /spaces` again) and opens it, which calls `GET /spaces/{s}/state` (route 4). In a new space, the computed state shows Sources of growth (`sog`) ready for the Strategy owner and every later step waiting on it.

### Worth knowing
- **Who becomes a member** is part of Q-E5. Today every demo user is added. With membership, at least the creator is; how the Insights lead and others are added (at creation, or a later "add member" route that the contract does not have yet) has to be decided with it.
- **A double click makes two spaces.** Each call gets its own UUID, so nothing stops it on the server. The UI should disable the button while the call runs. If that is not enough, the client can send an idempotency key; the contract has none today.
- **Duplicate names are allowed.** Nothing in the contract makes `name` unique.
- **Spaces are never deleted or renamed** through the API; the contract has no route for either.

---

## 4. `GET /api/spaces/{s}/state`: the workspace screen

**In one line:** "Tell me everything about this space right now, from my point of view."

**When it is called.** The user opens a space. The UI calls this route, draws the whole workspace from the answer, and then calls it again every few seconds so it notices what other people do.

### 4.1 A picture to keep in mind

Think of the space as a board with 11 step cards in a row. Each card has an owner (a role) and a status. This route looks at the board and answers with:

| You get back | It answers | The UI shows it as |
|---|---|---|
| `space`, `me`, `progress` | Which space, who am I, how far along? | The header: "2027 brand plan · Insights lead · 2 of 11 done" |
| `steps` | Where does each card stand, and can I act on it? | The step cards and their buttons |
| `components` | How is each group of cards doing? | The section headings |
| `tasks`, `next` | What is waiting for me? | "My tasks" and the red count |
| `running` | Is an agent working right now? | "In progress" banners, seen by everyone |
| `biases` | Which biases may be picked at the branch gate? | The bias dropdown |

The response holds no long texts. Drafts, extracted file text and chat messages each have their own route. That is why one call is enough for the whole screen, and stays fast.

### 4.2 How a card gets its status

A card's status is not saved anywhere. The Lambda works it out on every call from what has happened in the space (what was released, what was decided, what is running). There are six statuses:

| Status | Plain meaning |
|---|---|
| `waiting` | Not your turn yet: an earlier card isn't done |
| `ready` | Your turn: nothing has been started |
| `in_progress` | Someone is writing, or an agent is drafting |
| `at_gate` | A draft is waiting for someone to approve it |
| `released` | Done |
| `stale` | It was done, but an earlier card has changed since, so check it again |

**Example, the pilot path:**

| What happened | `sog` | `gaps` | `whys` | `branch` |
|---|---|---|---|---|
| Space just created | ready | waiting | waiting | waiting |
| Strategy owner releases Sources of growth | released | **ready** | waiting | waiting |
| Insights lead runs Behavior Gap | released | in_progress | waiting | waiting |
| The agent's draft is saved | released | **at_gate** | waiting | waiting |
| Insights lead approves the gaps | released | released | **ready** | waiting |
| … 5 Whys runs and is released | released | released | released | **ready** |
| Strategy owner changes and re-releases Sources of growth | released | **stale** | released | ready |

Each card also carries two yes/no answers for the caller: **can I act** on it, and **can I decide** at its gate. The UI uses them to show or hide buttons. The server still checks again when a button is pressed, so hiding a button is never the security.

### 4.3 What the Lambda does, in order

1. **Who are you, and may you see this space?** If not: `403`. Unknown space: `404`.
2. **Read everything about the space** from DynamoDB, in four queries at the same time.
3. **Tidy up** anything left hanging (4.4).
4. **Work out** every card's status, the group statuses, the tasks, and what is running.
5. **Answer.**

### 4.4 The tidy-up

On Lambda nothing runs in the background, so this route also finishes small jobs nobody else will:

- **An agent run that took too long** is marked failed ("The agent did not answer in time. Run it again."), so it never looks stuck forever and the step can be run again.
- **A new draft with no Red Team review** gets its review started.
- **A Red Team review that took too long** is marked failed, so it never holds up the step.

If two people's screens trigger the same tidy-up at the same moment, only one succeeds and the other simply sees it done.

### 4.5 Three rules it follows

- **Everyone sees what is running, but by role, not by name:** "5 Whys is analysing gap 2 for the Insights lead."
- **Tasks go to roles, not people.**
- **No conversations here.** Reviewers see drafts, never the chat that produced them.

### Errors

| Status | When |
|---|---|
| `401` | Not signed in |
| `403` | No pilot role, or not allowed in this space |
| `404` | No space with this id |

The full field list and the build detail are in `docs/backend-lambda-standard-routes-dev-guide.md` §6.2 and `docs/backend-api-inventory.md` §5.6.

---

## 5. Evidence: uploading a file and waiting for it to be read

**In one line:** "I want the agents to use this document."

**When it happens.** Before an agent can run, someone adds the evidence it may use: Sources of growth material for Behavior Gap, PMR (primary market research) files for 5 Whys. A file has to be uploaded **and read** (its text extracted) before any agent can use it.

### 5.1 The big idea: the file does not go through our API

A Lambda can only accept about 6 MB in a request, and PMR files are often bigger. So the file goes **straight from the browser to S3**. Our API only hands out a one-time permission slip (a presigned URL) and keeps track of the file.

```
1. Browser ──"I want to upload report.pdf, 12 MB"──► API        API checks it, records the file as "uploading",
           ◄──────── one-time upload URL ───────────            returns a URL valid for about 5 minutes

2. Browser ──── the file itself ────────────────────► S3        straight to storage, not through the API

3. S3 ──"a new file arrived"──► ingest Lambda                   reads the text out of the file (Document Extraction)
                                                                and marks the file ready, partly read, or failed

4. Browser ──"is it ready yet?"──► API  (every few seconds)      GET /files until the status is ready
```

Four steps, but the user only clicks once. The UI does steps 1, 2 and 4 by itself.

### 5.2 A file's status

| Status | Plain meaning | Can an agent use it? |
|---|---|---|
| `uploading` | We gave out the upload URL; the file hasn't arrived yet | No |
| `extracting` | The file arrived; its text is being read | No |
| `ready` | Fully read | Yes |
| `partial` | Read, but some pages failed (the file shows warnings) | Yes |
| `failed` | Could not be read, or the upload never finished | No |

If the URL expires and the file never arrives, the file shows as `failed` ("The upload did not finish. Upload the file again.").

### 5.3 The routes

**`POST /spaces/{s}/uploads`: ask for an upload URL** (step 1)

The browser says what it is about to upload; nothing is sent yet but the description.

```json
{"filename": "q3-research.pdf", "size_bytes": 12400000, "content_type": "application/pdf",
 "evidence_type": "...", "study_id": "STUDY-042"}
```

- For **Sources of growth** material, send a `label` (what kind of document it is).
- For **PMR**, send `evidence_type` and `study_id` (which study it comes from). `study_id` is required.

The API checks, **before any bytes move**:

| Check | If it fails |
|---|---|
| Is this a file type we can read? (PMR has its own list) | `415` |
| Is it under the size limit? (the contract lists `413`, but spec Q9 says there is no size limit: see 5.4) | `413` |
| PMR without a study? | `422` |

Then it records the file (status `uploading`) and answers with the file record and the upload URL:

```json
201 Created
{"file": {"file_id": "f-91…", "filename": "q3-research.pdf", "status": "uploading", …},
 "upload": {"url": "https://…s3…", "headers": {…}, "expires_at": "…"}}
```

**(browser) `PUT <url>`: send the file** (step 2)

Not our API: the browser sends the bytes to S3 with the headers it was given. The URL works for this one file only. It forces encryption, and it can't overwrite a file that is already there.

**(automatic) The ingest Lambda reads the file** (step 3)

Not an API call: S3 starts it when the file lands. It splits PDFs into pages, sends them to the shared Document Extraction service, saves the extracted text next to the file, and sets the status.

**`GET /spaces/{s}/files`: list the space's files** (step 4)

Every file in the space with its status. The UI calls this every few seconds while any file is `uploading` or `extracting`, and stops when all are settled. `GET /spaces/{s}/files/{file_id}` does the same for one file.

**`GET /spaces/{s}/files/{file_id}/parsed`: see the extracted text**

What the agent will read, page by page, so a person can check it. `404` while the file is not read yet.

**`POST /spaces/{s}/files/samples/{sample_id}`: add a sample file**

For demos and testing: copies a ready-made sample into the space, already `ready`, with no upload and no extraction. `GET /samples` lists them. Adding the same sample twice returns the existing file.

### 5.4 File categories and their required fields

Every file in a space is one of two kinds. The kind decides which agent may use it, which file types are allowed, and which fields are required at upload. A third kind, the Reference Library, lives outside spaces.

| | **SoG material** | **PMR** (primary market research) | **Reference document** |
|---|---|---|---|
| Used by | Behavior Gap (step `gaps`) | 5 Whys (step `whys`) | Both agents, as fixed background knowledge |
| Uploaded by | Any member of the space | Any member of the space | The SME only `[OPEN: which role]` |
| Route | `POST /spaces/{s}/uploads` | `POST /spaces/{s}/uploads` | `POST /reference/{slot}/uploads` (section 10) |
| File types | PDF, PPTX, DOCX, XLSX, PNG, JPG | PDF, PPTX, DOCX only (spec §6.2) | Per slot |
| Required field | none beyond the file | **`evidence_type`** and **`study_id`** | the **slot** (in the path) |
| Optional field | `label` (default `other`) | | |
| How the API tells them apart | No `evidence_type` | Has `evidence_type` | Different route |

**`label` (SoG material): what kind of document it is.** It helps the Behavior Gap Agent read the file the right way.

| Value | Meaning |
|---|---|
| `market_map` | Market map |
| `sog_table` | Sources of growth table |
| `opportunity_slides` | Opportunity slides |
| `research` | Research |
| `other` | Anything else (the default) |

**`evidence_type` (PMR): how strong the evidence is.** The 5 Whys Agent ranks quotes by it (rule FW-2, strongest first).

| Value | Meaning |
|---|---|
| `transcript` | Interview or session transcript: the customer's own words |
| `main_findings` | The research agency's main findings |
| `analyst_recommendation` | An analyst's recommendation: the most interpreted |

**`study_id` (PMR): which study the file comes from.** Free text, required. It lets the agent and the reviewer see which quotes come from the same study.

**Reference Library slots.** Each slot holds one named SME document, for example the SoG playbook, the 5 Whys examples, or the approved biases taxonomy. The list of slots is fixed in code (`agent/src/agent/tools/reference_library.py`); uploading to a slot adds a new version.

**Where the category is checked:**
- **At upload:** PMR with a type other than PDF, PPTX or DOCX gets `415`; PMR without `study_id` gets `422`; an unknown `label` or `evidence_type` gets `422`.
- **At pre-flight** (section 7): ticking a PMR file for Behavior Gap, or an SoG file for 5 Whys, is refused with a message that names the file ("… is PMR, which the Behavior Gap Agent does not use; untick it").

**Size and page limits.** Spec Q9 (resolved, v0.2) says there are no file count or size limits. Document Extraction has its own limits, reported per file and never applied silently: a spreadsheet is cut off past 10,000 rows per sheet or 200,000 cells, and the file is marked `partial`. The Lambda contract nonetheless lists `413` for "file too large". The two need reconciling: either the spec gains a limit, or `413` leaves the contract.

### 5.5 Rules it follows

- **Any member of the space can add evidence.** Files belong to the space, not to one person.
- **Nothing is picked for the user.** A file being in the space doesn't mean an agent uses it. The owner ticks which files each run may use (product rule 1, and pre-flight in section 7).
- **Files stay in their space.** No route returns another space's files (product rule 7).
- **Files are never overwritten.** A new version is a new upload with a new `file_id`.

### Errors

| Status | When |
|---|---|
| `401`, `403`, `404` | Not signed in, not allowed in the space, no such space or file |
| `413` | File too large |
| `415` | File type not supported |
| `422` | PMR file without a study id, or a missing field |

---

## 6. Human steps: writing and releasing

**In one line:** "Here is my part. Save it, and when I'm happy, hand it on."

**When it happens.** Some steps are written by a person, not drafted by an agent. In the pilot that is **Sources of growth** (`sog`), owned by the Strategy owner. It is the first step, and everything after it waits for it.

Two routes, two moments:

| Moment | Route | Like |
|---|---|---|
| "Save my work" | `PUT /spaces/{s}/steps/{key}/text` | Saving a document. Do it as often as you like; nobody downstream is affected |
| "I'm done, hand it on" | `POST /spaces/{s}/steps/{key}/release` | Sending the document. The next steps can now start |

### 6.1 The picture

```
Strategy owner                                          Insights lead
  │ writes Sources of growth
  │ PUT /steps/sog/text   (save)      sog: in_progress
  │ PUT /steps/sog/text   (save again)
  │ POST /steps/sog/release           sog: released ──► gaps: ready ──► sees "Run: Behavior gaps" in My tasks
```

### 6.2 `PUT /spaces/{s}/steps/{key}/text`: save my work

```json
{"text": "Wave 1: newly diagnosed patients in ... "}
```

1. **Is this your step?** Only the step's owner may write it. Others: `403`.
2. **Is it a written step, and is it your turn?** An agent step, or a step still `waiting`: `409`.
3. **Is there text?** Empty: `422`. Up to 20,000 characters.
4. **Save** a new version. Every save is kept; the newest one is the current text.

```json
200 OK
{"block_id": "b-…", "step": "sog", "text": "Wave 1: …", "saved_at": "…",
 "by": {"user_id": "3f2a…", "user_name": "Alex Example", "role": "ipst"}}
```

After the first save, the step shows as `in_progress`. Nothing else changes: saving never affects other steps.

### 6.3 `POST /spaces/{s}/steps/{key}/release`: hand it on

```json
{}
```

1. **Is this your step?** Owner only: `403`.
2. **Can it be released this way?** These answer `409`, each with a message saying why:
   - the step has a gate (it is approved through a decision instead, section 9);
   - it is still `waiting`;
   - there is nothing new since the last release.
3. **Record the release:** what was released (the current text), when, and by whom. Releases are never changed or deleted; a new release is a new record.
4. **Answer** with the release and the steps it has just unlocked:

```json
201 Created
{"release": {"release_id": "r-…", "step": "sog", "at": "…", "by": {…}, "content": {…}},
 "unlocks": [{"key": "gaps", "name": "Behavior gaps ready for 5 Whys", "owner": "insights", "owner_label": "Insights lead"}]}
```

The Insights lead sees the new task on their next state poll (section 4).

### 6.4 Releasing again

The owner can change the text and release again. Then every step that used the old version becomes **`stale`** ("Upstream changed, re-check"), so nobody keeps working from out-of-date input without knowing. The table in section 4.2 shows this in its last row.

### 6.5 The same route, for 5 Whys

`whys` is an agent step with no gate: nobody approves it, the Insights lead releases the agent's result. It uses the same release route, with one difference: the body must name **which draft** to release.

```json
{"revision_id": "rev-…"}
```

It is refused (`409`) while the agent is still drafting, or if a newer draft exists. Section 8 covers where drafts come from.

### 6.6 Rules it follows

- **People release, never agents** (product rule 1). An agent's draft reaches the next step only when a person releases or approves it.
- **The owner acts** (R-FL-4). Only the step's owner saves and releases.
- **History is kept.** Every save and every release stays; the newest wins.
- **Sample texts** for written steps are in `GET /samples`, for demos.

### Errors

| Status | When |
|---|---|
| `403` | Not the step's owner |
| `409` | Wrong kind of step, step still waiting, gated step, nothing new to release, still drafting, newer draft exists, or a later-phase step |
| `422` | Empty or too long text |

---

## 7. Running an agent: a chat with the agent

**In one line:** "Agent, draft this for me, using these sources. Now change this part."

**When it happens.** A step owned by an agent becomes `ready`: in the pilot, **Behavior gaps** (`gaps`, Behavior Gap Agent) and then **Causal branches** (`whys`, 5 Whys Agent), both run by the Insights lead. The owner works with the agent in a **chat**: each message is a **turn**, and a turn can produce a new **draft**.

### 7.1 The words

| Word | Meaning |
|---|---|
| **Session** | One chat with the agent on one step. Only its owner sees it |
| **Turn** | One message from the owner and the agent's reply. A turn may create a new draft |
| **Draft** (revision) | The agent's checked output, saved. The workspace and reviewers see drafts, never the chat |
| **Job** | The agent's work on one turn. Every turn is one job |

### 7.2 The whole journey

```
Insights lead's browser                         API                                  Agent
 1. ticks sources, fills in inputs
    POST /steps/gaps/preflight  ─────────────► "anything missing?" ── {ok, missing}
 2. POST /steps/gaps/sessions   ─────────────► opens a chat ──────── {session_id}
 3. POST /sessions/{sid}/turns  ─────────────► checks, starts the job ──────────────► works on it
        ◄── live stream: "Reading 3 sources", the reply word by word, a greyed draft preview ...
        ◄── draft.ready {revision_id} ──────────────────────────────── saves the draft
        ◄── turn.done
 4. GET /drafts/{revision_id}   ─────────────► the draft card (section 8)
 5. "Tighten gap 2"  POST /sessions/{sid}/turns again ... a new draft
```

If the connection drops in step 3, nothing is lost: the agent keeps going and saves its result. The browser switches to asking `GET /jobs/{job_id}/progress` every second or two until the turn ends (7.6).

### 7.3 `POST /spaces/{s}/steps/{key}/preflight`: is anything missing?

The browser sends what the owner has filled in, and the API says what is missing, **without starting anything**. The UI shows the list and keeps the Run button disabled until it is empty.

```json
{"evidence_ids": ["f-91…", "f-92…"], "message": "Draft the behavior gaps"}
```
```json
{"ok": false, "missing": ["Tick at least one PMR file for the agent to use"]}
```

**What the agent needs** (the same fields are sent on every turn):

| Field | Behavior Gap (`gaps`) | 5 Whys (`whys`) |
|---|---|---|
| `evidence_ids`: the files it may use | at least one, SoG material, all read | at least one, PMR, all read |
| `message`: what to do | on later turns | on later turns |
| `gap_id`: which approved gap | | first turn: required |
| `why_question`: the question to dig into | | first turn: required |
| `customer_segment`: whose behavior | | first turn: required |
| `team_hypotheses`: the team's own ideas | | optional |

**And what must already be done:** `gaps` needs Sources of growth released; `whys` needs the gaps approved, and its `gap_id` must be one of them.

Nothing is filled in for the owner: every source must be ticked (product rules 1 and 3).

### 7.4 `POST /spaces/{s}/steps/{key}/sessions`: open a chat

```json
{"evidence_ids": ["f-91…", "f-92…"]}
```
```json
201 Created
{"session_id": "s-…", "step": "gaps", "agent": "behavior_gap"}
```

- Only the step's owner may open one (`403`); the step must be an agent step (`422`) that is not waiting or released (`409`); pre-flight must pass (`422` with the missing list).
- It only creates the chat. Nothing runs yet, and an empty chat doesn't show in the chat list.
- Why a separate call: so every turn, the first included, starts in a chat that already exists. That makes a dropped connection recover the same way on every turn.

### 7.5 `POST /spaces/{s}/sessions/{sid}/turns`: send a message (the streaming route)

The only route on the **streaming** Lambda; every other route in this document is on the standard one. Build detail: `docs/backend-streaming-turns-pattern.md`.

```json
{"kind": "revise", "message": "Tighten gap 2 to newly diagnosed patients", "evidence_ids": ["f-91…", "f-92…"]}
```

**Two kinds of message:**

| `kind` | The owner wants | Result |
|---|---|---|
| `revise` | A change, or a first draft | A reply and a new draft (if it passes its checks) |
| `ask` | To understand ("why is gap 2 not observable?") | A reply only; the draft doesn't change |

The agent may instead ask for what is missing (`clarify`) or decline (`refuse`, with fixed text). Neither creates a draft.

**Before the stream opens, the API checks** (errors come back as normal JSON):
- you own this chat (`403`), the inputs pass pre-flight (`422`);
- **one thing at a time** (`409`): no other turn running in this chat; no other Behavior Gap run in the space; no other 5 Whys run on the same gap; at most 5 runs of 5 Whys in the space at once.

Then it records the turn and job, starts the agent, and the answer becomes a **live stream** of events:

| Event | The chat shows |
|---|---|
| `turn.accepted` | (the API's own first event: the `turn_id`, `job_id` and `agent` to keep) |
| `status` | The live line: "Reading 3 sources", "Checking citations" |
| `message.delta` | The reply, appearing word by word |
| `draft.preview` | A greyed preview, "Checking, may change". Never saved, never used |
| `draft.ready` | The checked, saved draft: a card that opens it |
| `draft.discarded` | The preview didn't become a draft, and why |
| `turn.refused`, `turn.failed`, `turn.stopped` | How the turn ended, if not well |
| `turn.done` | The end |

The reply word by word and the preview exist **only in the stream**: they are never stored. What is stored, by the agent as it goes: the turn's status, its final message, and the draft.

A turn has a time limit (at most 5 minutes). Past it, the turn is failed: "The agent did not answer in time. Run it again."

### 7.6 `GET /spaces/{s}/jobs/{job_id}/progress?agent=`: how is my turn doing?

For when the stream is gone: the connection dropped, or the page reloaded.

```json
{"state": "running", "phase": "Checking citations", "elapsed_seconds": 18, "done": false, ...}
```
```json
{"state": "succeeded", "done": true, "message": {"text": "…", "citations": [...]}, "revision_id": "rev-…", "review_status": "running"}
```

- `state` is `running`, then one of `succeeded`, `refused`, `failed`, `stopped`.
- `agent` (from `turn.accepted`) tells the API where to look.
- Only the person who started the turn may ask (`403`).
- Text that streamed while disconnected is not replayed; the final message is.

### 7.7 `POST /spaces/{s}/jobs/{job_id}/stop?agent=`: stop

```json
202 Accepted
{"state": "stopping"}
```

The API asks the agent to stop and ends its session. The agent finishes with `turn.stopped`, keeps what it had written as the final message (marked stopped), and saves **no draft**. Only the starter may stop it.

### 7.8 Coming back to a chat

| Route | Gives |
|---|---|
| `GET /spaces/{s}/steps/{key}/sessions` | **My** chats on this step |
| `GET /spaces/{s}/sessions/{sid}` | One chat: each turn's message and final reply, and `active_turn` if one is still running (so the page can pick it up again after a reload) |

Both are for the chat's owner only.

### 7.9 After the draft

When a draft is saved, the step moves on in the workspace (section 4): `gaps` goes **`at_gate`** for its decision (section 9); a 5 Whys draft waits for the Insights lead to release it (section 6.5). The **Red Team** review of the draft starts by itself on the next state read, and shows on the draft card when done.

### 7.10 Where the chat is stored

A chat is not kept in one place. It is split by **who writes it** and **what it is for**:

```
                    the owner's message                    the agent's reply
                          │                                       │
  ┌───────────────────────┼───────────────────────────────────────┼──────────────────────────┐
  │ DynamoDB backend-state│(written by the API)                   │                          │
  │   SESSION#<sid>       the chat: step, agent, owner            │                          │
  │   TURN#<tid>          each turn: kind, the owner's message,   │                          │
  │                       ticked files, inputs, job id            │                          │
  ├─────────────────────────────────────────────────────────────────────────────────────────┤
  │ DynamoDB agent state  (written by the agent; the API only creates the status and stops it)│
  │   TURN#<tid>#HEAD     the turn's live status: running / succeeded / failed / stopped,     │
  │                       the phase line, the draft id                                        │
  │   TURN#<tid>#MSG      the agent's final reply and the sources it cited                    │
  │   JOB#, REV#          the job, and the draft's summary                                    │
  ├─────────────────────────────────────────────────────────────────────────────────────────┤
  │ S3                    the draft itself (revisions/...), write-once                        │
  ├─────────────────────────────────────────────────────────────────────────────────────────┤
  │ AgentCore Memory      the agent's working memory of the chat: each turn's owner message   │
  │                       and final reply, plus a running summary. Kept 30 days               │
  └─────────────────────────────────────────────────────────────────────────────────────────┘
  Nowhere: the reply word by word, the greyed preview, the status events. Stream only.
```

| Store | Holds | Why there | Who reads it |
|---|---|---|---|
| `backend-state` table | The chat (`SESSION#`) and each turn's request (`TURN#`) | The API writes it; agents can't touch this table | The API, for `GET /sessions/{sid}` |
| Agent state table | Each turn's status (`HEAD`) and final reply (`MSG`) | The agent writes them as it works, so a dropped connection loses nothing | The API, for progress and the chat history |
| S3 | The draft body | Drafts can be large; written once, never changed | The API, for `GET /drafts/{id}` |
| AgentCore Memory | A copy of the messages, and a summary | So the agent remembers earlier turns of the chat | Only the same agent, at the start of its next turn |

**Two things to keep apart:**
- **The record** is the two DynamoDB tables: `TURN#` (what the owner asked) joined with `MSG` (what the agent answered). The chat history screen and any audit read these. It is kept as long as the retention rules allow (`[OPEN: Q-E8]`).
- **The agent's memory** (AgentCore Memory) is only the agent's working context. It is never the record, expires after 30 days, and is never read by Red Team or shown to reviewers. After 30 days the agent no longer remembers earlier turns, but the record and the current draft are still there. Detail: `specs/conversation-spec.md` §7, `specs/memory-spec.md`.

**Where the chat history is read from.** Always through the API, from the record:

```
UI  ── GET /spaces/{s}/sessions/{sid} ──►  API
                                            1. SESSION#<sid>        backend-state   is this your chat? (else 403)
                                            2. TURN# of this chat   backend-state   what the owner asked, in order
                                            3. TURN#<t>#MSG         agent state     what the agent answered, per turn
                                               JOB#                 agent state     how each turn ended, its draft id
                                            4. ACTIVE#session#<sid> agent state     is a turn still running? → active_turn
    ◄── {session, turns: [{message, kind, files, job, reply}], active_turn} ──
```

- **Not from AgentCore Memory.** It is the agent's working context: it expires after 30 days, holds a summary rather than the full record, and the API has no access to it. A history read from it would lose old chats.
- **Not from the stream.** The stream is live only; once it ends, nothing replays it.
- **A turn still running** has no reply in `MSG` yet. The UI takes `active_turn` and polls `GET /jobs/{job_id}/progress` (7.6) until it ends, then shows the reply.
- **The list of chats** comes from `GET /spaces/{s}/steps/{key}/sessions` (only the caller's own).
- **For the table design** (the `backend-state` draft, still to write): step 2 must read one chat's turns without reading every turn in the space. Either the turn's sort key starts with its session (`SESSION#<sid>#TURN#<tid>`) or there is an index by session.

**What is never stored:** the reply as it streams word by word, the greyed draft preview, and the status events. Only the final reply and the checked draft are kept.

**Who can see the chat:** only its owner. Reviewers and other members see the drafts it produced, never the messages (product rule 6). Everything is scoped to the space: memory keys include the space id, so nothing leaks across spaces (rule 7).

### 7.11 Rules it follows

- **Reviewers see the draft, not the conversation** (product rule 6). Chats, turns and progress are for the owner only.
- **Ask for what is missing instead of guessing** (rule 3): pre-flight, and the agent's `clarify`.
- **Nothing pre-selected** (rule 1): every source is ticked by the owner.
- **One run at a time per thing** (one per chat, one per step or gap), so two people never overwrite each other's draft. Everyone sees what is running (section 4).
- **Only checked output becomes a draft.** The live preview never counts.

### Errors

| Status | When |
|---|---|
| `403` | Not the step's owner, or not the chat's or turn's starter |
| `409` | Step waiting or released, a run already going (chat, step or gap), 5 Whys limit reached, or the turn already ended (stop) |
| `422` | Pre-flight failed (with the missing list), not an agent step, or `kind: ask` before it is switched on |

---

## 8. Reading results: the run history and the draft

**In one line:** "What has the agent produced, and can I trust it?"

**When it happens.** A draft has been saved (section 7). Now people look at it: the owner, and the reviewers who will decide on it (section 9). Two routes:

| Route | Like | Who |
|---|---|---|
| `GET /spaces/{s}/steps/{key}/runs` | The history list: every run of this step | Any member |
| `GET /spaces/{s}/drafts/{revision_id}` | Opening one draft | Any member |

Both are open to every member, unlike the chat. **Reviewers see the draft, never the conversation** (product rule 6): these two routes never contain a chat message.

### 8.1 `GET /spaces/{s}/steps/{key}/runs`: the history list

Every run of the step, newest first, one row each:

```json
{"runs": [
  {"job_id": "j-…", "agent_name": "Behavior Gap Agent", "status": "succeeded",
   "created_at": "…", "duration_seconds": 74, "started_by": "…",
   "revision_id": "rev-3", "parent_revision_id": "rev-2",
   "latest": true, "released": false, "decision": null,
   "model_id": "…", "review": {"status": "done", "readiness": "…", "flags": 2}},
  {"job_id": "j-…", "status": "failed", "error": "The agent did not answer in time. Run it again.", …}
]}
```

| Column | Plain meaning |
|---|---|
| `status` | How the run ended: `running`, `succeeded`, `failed`, `refused` |
| `revision_id` | The draft it produced (if it succeeded) |
| `parent_revision_id` | The draft it revised, so the list reads as a chain: rev-1 → rev-2 → rev-3 |
| `latest` | The newest draft (for 5 Whys: the newest for that gap) |
| `released`, `decision` | Whether this draft was approved or released |
| `review` | The Red Team review: running, or done with its readiness and flag count |
| `error` / `message` | Why it failed, or the agent's refusal text |

Everything comes from DynamoDB (the job, the draft summary, the review, decisions, releases). No draft is opened from S3, so the list stays fast.

### 8.2 `GET /spaces/{s}/drafts/{revision_id}`: open a draft

The draft as a reviewer sees it:

```json
{
  "revision_id": "rev-3", "step": "gaps", "agent": "behavior_gap", "created_at": "…", "released": false,
  "output":   { …the agent's result: the gaps, or the 5 Whys tree… },
  "sources":  [{"id": "S1", "filename": "q3-research.pdf", "file_id": "f-91…", "label": "research"}],
  "claims":   [{"id": "G1", "text": "HCPs delay …", "basis": "sourced", "refs": [{"source": "S1", "locator": "p. 4"}]}],
  "evidence": [{"filename": "q3-research.pdf", "file_id": "f-91…"}],
  "trace":    {"model_id": "…", "latency_ms": 74000, "knowledge": [ … ]},
  "review":   {"status": "done", "result": { …Red Team's flags… }}
}
```

Read it in five parts:

| Part | What it answers |
|---|---|
| `output` | **What did the agent say?** Behavior Gap: a list of gaps, each with possible alternative wordings. 5 Whys: a tree of branches, each level a "why", ending in a bias |
| `sources` | **What did it use?** Each cited file gets a short id, S1, S2, … |
| `claims` | **Where does each statement come from?** Every gap, or every level of the tree, with its basis (below) and the page or slide it cites |
| `trace` | **How was it made?** Model, time, tokens, which reference documents it used. Shown as "How this was drafted" |
| `review` | **What does Red Team think?** Its flags, each pointing to a rule (section 7.9) |

`evidence` lists every file the owner ticked for the run, whether cited or not.

**The basis of every claim** (product rule 2: every factual claim shows its basis):

| Basis | Meaning | Shown as |
|---|---|---|
| `sourced` | Cites a file, and (5 Whys) the quote was found in that file | The source, "S1, p. 4" |
| `unverified` | A 5 Whys quote that could **not** be found in the file it cites | "Unverified" |
| `ai_inferred` | Nothing in the evidence supports it: the agent inferred it | "AI-inferred" |

So a reviewer can see, line by line, what is evidence and what is the agent's own reasoning.

### 8.3 The safety check before showing a draft

The draft itself is stored in S3; DynamoDB keeps a short summary of it, including a fingerprint (a sha256 hash). Before returning a draft, the API reads it from S3 and checks the fingerprint matches. If it doesn't, the draft has been changed or damaged since it was saved: the API **does not show it** and raises an alarm. A changed draft must never reach a decision. (What the user sees in that case is still to decide.)

A draft body in S3 with no summary in DynamoDB doesn't count as a draft at all: it is what's left behind when a run was timed out while saving.

### 8.4 Rules it follows

- **Reviewers see the draft, not the conversation** (rule 6). The owner's messages never appear here.
- **Every claim shows its basis** (rule 2): sourced, unverified or AI-inferred.
- **Drafts never change.** A revision is a new draft with a new id; the old one stays, so the history is complete.
- **No decision on an unchecked draft:** the fingerprint check runs on every read.

### Errors

| Status | When |
|---|---|
| `403` | Not allowed in the space |
| `404` | No such draft |
| `[OPEN]` | The draft failed its fingerprint check |

---

## 9. Gates: deciding on a draft

**In one line:** "I've read the draft. Approve it, send it back, or choose from it."

**When it happens.** Some steps don't end when the work is done: a **gate** stands between the draft and the next step, and a named role must decide. Agents propose; only people decide (product rule 1).

### 9.1 The two gates in the pilot

| Gate | Step | Who decides | Choices | Rationale |
|---|---|---|---|---|
| **Behavior gaps, SME review** | `gaps` | Insights lead | **Approve** (choosing the wording of each gap), or **Request changes** | Required to request changes |
| **Branch and bias** | `branch` | Strategy owner | **Select** one branch of the 5 Whys tree and one bias from the 16 approved | Required |

`whys` has no gate: the Insights lead releases it (section 6.5).

### 9.2 The picture

```
Agent saves draft ──► gaps: at_gate ──► Insights lead sees "Decide: Behavior gaps"
                                           │ reads the draft (section 8)
                                           │ POST /steps/gaps/decision
                          ┌────────────────┴────────────────┐
                     approve                          request changes
                          │                                 │
              gaps: released                     gaps: in_progress
              whys: ready (5 Whys unlocked)      the Insights lead revises in the chat (section 7)
```

### 9.3 `POST /spaces/{s}/steps/{key}/decision`: decide

**Approving the gaps:**
```json
{"decision": "approve", "gate_id": "g-…",
 "choices": {"gap-1": "drafted", "gap-2": "alternative_1"},
 "rationale": ""}
```

The agent may offer alternative wordings for a gap. For **every** gap that has alternatives, the decider must pick one: the agent's draft wording (`drafted`) or one of the alternatives (`alternative_1`, `alternative_2`, …). Nothing is picked for them: a missing choice is refused with the list of gaps still to choose (`422`).

**Requesting changes:**
```json
{"decision": "request_changes", "gate_id": "g-…", "rationale": "Gap 3 has no source; drop it or support it"}
```

**Choosing a branch and bias:**
```json
{"decision": "select", "gate_id": "g-…", "branch_id": "b2", "bias": "Status quo bias",
 "rationale": "Branch 2 has the strongest transcript evidence"}
```

The bias must be one of the 16 in `state.biases`. The draft may suggest a bias; the suggestion is shown, never pre-selected, and the record notes whether the decider followed it.

**What the API checks, in order:**
1. **Are you the decider?** Only the gate's role may decide (`403`), checked on the server.
2. **Is it still the same draft at the gate?** The body carries the `gate_id` the decider saw (from the state, section 4.3). If a newer draft has arrived since, the gate has moved: `409` ("This gate has moved on. Reload to see what is at the gate now."). Nobody approves a draft they didn't read.
3. **Is everything chosen?** Gap wordings, branch, bias, rationale where required. Missing: `422` with the list.
4. **Record it, in one go:** the decision and, for approve or select, the release of the approved content. Both are saved together or not at all.
5. **Only once:** a draft can be decided only once. A second decision, even a split second later from another screen, gets `409` ("This gate already has a decision.").

**The answer:**
```json
201 Created
{"decision": {"decision_id": "d-…", "gate": "…", "decision": "approve", "role": "insights",
              "user_name": "…", "rationale": "", "at": "…"},
 "release":  {"release_id": "r-…", "content": {"revision_id": "rev-3", "gaps": [{"gap_id": "gap-1", "statement": "…", "choice": "drafted"}]}},
 "unlocks":  [{"key": "whys", "name": "Causal branches (5 Whys)", "owner": "insights"}]}
```

What gets released is exactly what was approved: the chosen wording of each gap, or the chosen branch and bias. That is what the next step receives.

The decision records who decided from the sign-in token (their id and name) and their role. Nobody types an approver's name.

### 9.4 `GET /spaces/{s}/decisions`: the decision log

Every decision in the space, newest first: gate, step, decision, role, rationale, time. Any member can read it. It is the audit trail of who decided what and why. Decisions are never changed or deleted.

### 9.5 `POST /spaces/{s}/steps/{key}/recheck`: re-check a stale step

When an earlier step is released again, a gated step that was already approved becomes **`stale`** (section 6.4): it was approved on old input.

```
sog released again ──► gaps: stale ("Upstream changed, re-check")
                       Insights lead: POST /steps/gaps/recheck
                       gaps: at_gate again ──► a new decision (9.3)
```

- No body. The owner says "I'll look at this again".
- Only for a gated step that is stale; otherwise `409`.
- The answer records when, by whom, and **because of** which upstream steps changed.
- The step goes back to the gate, and the decider decides again, knowing what changed.

### 9.6 Rules it follows

- **Agents propose, people decide** (rule 1). No auto-approve, no option chosen in advance.
- **Only the decider's role decides** (rule 10), checked on the server.
- **The decider sees the draft, not the conversation** (rule 6).
- **Every decision is logged** with its role, rationale and time, and never changes.
- **One decision per draft**, and only on the draft that is at the gate now.

### Errors

| Status | When |
|---|---|
| `403` | Not the decider (decision), not the owner (re-check) |
| `409` | The gate has moved on, the draft already has a decision, the step is not at its gate, or (re-check) the step is not stale |
| `422` | A choice or rationale is missing (with the list) |

---

## 10. The Reference Library: the SME's documents

**In one line:** "These are the house rules and examples every agent run must follow."

**What it is.** A shelf of named documents the agents always use as background knowledge: playbooks, examples, the approved bias taxonomy. It is not evidence about a brand (that is section 5, per space). It belongs to no space: one library for the whole environment, kept up to date by the subject matter expert (SME).

| | Evidence (section 5) | Reference Library |
|---|---|---|
| About | One brand's market and research | How the method works |
| Lives in | One space | The whole environment |
| Chosen per run | Yes: the owner ticks files | No: the agent always gets its documents |
| Uploaded by | Any member of the space | The SME only |
| Cited in a draft as | S1, S2, … | Never cited; listed under "How this was drafted" |

### 10.1 The slots

The library is a fixed list of **slots**, one per document. Each slot says which agent uses it. Uploading to a slot adds a **new version**; old versions stay.

| Slot | Document | Used by |
|---|---|---|
| `bsci_instructions` | BSci Agent Instructions and Materials | Both (feeds the agents' instructions, see 10.4) |
| `sog_handoff_schema` | SoG Handoff Schema | Behavior Gap |
| `sog_playbook` | 2026 Sources of Growth Playbook | Behavior Gap |
| `sog_process_example` | Sources of Growth Process and Example | Behavior Gap |
| `sog_non_negotiables` | SoG Non-Negotiables | Behavior Gap |
| `sog_hcp_opportunity_statements` | SoG HCP Opportunity Statements | Behavior Gap |
| `sog_opportunity_statements` | SoG Patient Opportunity Statements | Behavior Gap |
| `hi_playbook` | 2026 Human Insights Playbook | 5 Whys |
| `ground_truth_5whys` | Ground Truth: 5-whys analysis | 5 Whys |
| `five_whys_examples` | 5 Whys Examples and Tips | 5 Whys |
| `bsci_exploration_tool` | Behavior Science Exploration Tool | 5 Whys |
| `biases_heuristics` | Novartis biases-heuristics | 5 Whys |
| `bias_definitions` | Bias definitions | 5 Whys |
| `heuristics_cards` | Cards for Heuristics and Biases Tool | 5 Whys |

The list is fixed in code (`agent/src/agent/tools/reference_library.py`); adding a slot is a code change, not an API call.

### 10.2 The routes

**`GET /reference`: what's on the shelf** (any signed-in user)

Every slot with its versions, newest first, each with its status (as section 5.2: extracting, ready, partial, failed).

```json
{"slots": [{"slot": "sog_playbook", "title": "2026 Sources of Growth Playbook MASTER.docx",
            "used_by": ["behavior_gap"], "purpose": "Knowledge source",
            "versions": [{"version": "3", "status": "ready", "uploaded_at": "…", …}, …]}, …]}
```

**`POST /reference/{slot}/uploads`: add a new version** (SME only)

Exactly like a space upload (section 5.1): the API hands out a one-time upload URL, the browser sends the file to S3, the ingest Lambda reads it.

```json
{"filename": "SoG Playbook 2027.docx", "size_bytes": 2100000, "content_type": "application/vnd…"}
```
```json
201 Created
{"file": {"slot": "sog_playbook", "version": "4", "status": "uploading", …}, "upload": {"url": "…", …}}
```

- Unknown slot: `404`. Not the SME: `403`.
- The API gives the next version number. If two uploads race for the same number, one wins and the other retries.
- The SME check is **new**: today any user can replace a reference document. Which role counts as the SME is still open.

**`GET /reference/{slot}/{version}/parsed`: see the extracted text** (any signed-in user)

What the agents will read, page by page. `404` until the version is read.

### 10.3 How a run uses it

When an agent run starts (section 7.5), the API looks up, for each of that agent's slots, **the newest version that has been read** (`ready` or `partial`), and names those exact versions in the invocation. A slot with no usable version is skipped.

So:
- **A new upload affects only runs that start after it is read.** A run already going keeps the versions it started with.
- **Every draft records the versions it used.** The draft's `trace` (section 8.2) lists them under "How this was drafted", so anyone can see which playbook a draft followed.

### 10.4 The instructions slot is special

`bsci_instructions` is not given to the agents as knowledge. Its content is turned into the first part of each agent's instructions (Part 1 of the system prompt) at build time, by a developer, and checked by tests. Uploading a new version here does **not** change the running agents by itself: a developer regenerates the prompt from it, and it ships with the next agent release.

### 10.5 Rules it follows

- **The SME owns the method.** Only the SME role replaces reference documents (role to be confirmed).
- **Nothing is overwritten.** Every upload is a new version; old ones stay, so old drafts can always be traced to what they used.
- **Not evidence.** Reference documents shape how the agent works; they are never cited as a source for a claim about the brand.
- **Never in the test prefix by mistake.** The library in the real environment is the SME's work. End-to-end tests use their own prefix.

### Errors

| Status | When |
|---|---|
| `401` | Not signed in |
| `403` | Uploading without the SME role |
| `404` | Unknown slot, or (parsed) a version not read yet |
| `409` | Two uploads raced for the same version and the retry failed |
| `415` | File type not supported |

---

## The whole journey on one page

```
open the app        GET /me                                       who am I
                    GET /spaces                                   my spaces
                    POST /spaces                                  (Strategy owner) a new space
open a space        GET /spaces/{s}/state            (polled)     the board: cards, tasks, what's running
add evidence        POST /uploads → PUT to S3 → GET /files        files read and ready
Sources of growth   PUT /steps/sog/text → POST /steps/sog/release
Behavior gaps       preflight → POST sessions → POST turns (stream) → GET drafts → POST decision (approve)
5 Whys              preflight → POST sessions → POST turns (stream) → GET drafts → POST release (revision_id)
branch and bias     GET drafts → POST /steps/branch/decision (select)
any time            GET /decisions, GET /steps/{key}/runs, GET /reference
```
