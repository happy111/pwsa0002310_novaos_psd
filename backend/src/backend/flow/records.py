"""A space's records in S3 (spec D18), beside the legacy runs:

    spaces/<space_id>/space.json                         write-once
    spaces/<space_id>/files/<file_id>/...                space evidence, same layout and extraction as run files
    spaces/<space_id>/jobs/, revisions/                  agent drafts (the existing Ledger)
    spaces/<space_id>/blocks/<step>/<stamp>.json         write-once versions of a human step's text
    spaces/<space_id>/releases/<step>/<stamp>.json       write-once, append-only (R-FL-3)
    spaces/<space_id>/rechecks/<step>/<stamp>.json       write-once: a stale step sent back to its gate
    spaces/<space_id>/decisions/<gate_id>.json           write-once: one decision per draft at a gate (R-FL-7)
    spaces/<space_id>/sessions/<session_id>/session.json, turns/<stamp>.json
                                                         the conversation; its owner alone reads it
    spaces/<space_id>/reviews/<revision_id>.json         the Red Team review of a draft (spec §6A)

Nothing here holds a step's state: that is derived (spec D14, `status.py`).
"""

import uuid
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from backend.agent_runs import History, Ledger
from backend.identity import Role
from backend.ingest import FileRecord
from backend.store import Store


def now() -> datetime:
    return datetime.now(UTC)


def stamp() -> str:
    """Sortable, unique key part: time to the microsecond plus a random suffix."""
    return now().strftime("%Y%m%dT%H%M%S.%fZ") + "-" + uuid.uuid4().hex[:8]


class Space(BaseModel):
    space_id: UUID
    name: str
    brand: str
    created_at: datetime
    created_by: str
    # Demo user ids. Every demo user is a member in the PoC (one team per demo).
    members: list[str]


class Actor(BaseModel):
    user_id: str
    user_name: str
    role: Role


class Block(BaseModel):
    """One saved version of a human step's text."""

    block_id: str
    step: str
    text: str
    saved_at: datetime
    by: Actor


class Release(BaseModel):
    release_id: str
    step: str
    at: datetime
    by: Actor
    # What downstream steps read (R-FL-8): the text, the revision and any choices made at its gate.
    content: dict[str, Any]
    decision_id: str | None = None


class Recheck(BaseModel):
    recheck_id: str
    step: str
    at: datetime
    by: Actor
    because: list[str]


class FlowDecision(BaseModel):
    """A decision log entry (strategy flow spec §6, R-FL-7)."""

    decision_id: str
    gate_id: str  # the draft or re-check that was at the gate
    space_id: UUID
    step: str
    gate: str
    decision: str  # approve | request_changes | select
    role: Role
    user_id: str
    user_name: str
    rationale: str
    at: datetime
    revision_id: UUID | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class Session(BaseModel):
    session_id: str
    step: str
    user_id: str
    created_at: datetime


class Turn(BaseModel):
    turn_id: str
    session_id: str
    at: datetime
    message: str
    evidence_ids: list[str]
    job_id: UUID
    revision_id: UUID
    # The step's own inputs for this turn, e.g. the gap and why question for 5 Whys.
    params: dict[str, Any] = Field(default_factory=dict)


class Review(BaseModel):
    """The Red Team review of one draft (spec §6A). Advisory: nothing waits on it (RT-1, RT-4)."""

    revision_id: UUID
    step: str
    status: str  # running | done | failed
    started_at: datetime
    finished_at: datetime | None = None
    result: dict[str, Any] | None = None
    error: str | None = None


class Snapshot(BaseModel):
    """Everything a space holds, loaded at once."""

    space: Space
    files: list[FileRecord]
    history: History
    blocks: list[Block]
    releases: list[Release]
    rechecks: list[Recheck]
    decisions: list[FlowDecision]
    sessions: list[Session]
    turns: list[Turn]
    reviews: dict[str, Review]

    def latest_release(self, step: str) -> Release | None:
        own = [r for r in self.releases if r.step == step]
        return own[-1] if own else None

    def latest_block(self, step: str) -> Block | None:
        own = [b for b in self.blocks if b.step == step]
        return own[-1] if own else None

    def latest_recheck(self, step: str) -> Recheck | None:
        own = [r for r in self.rechecks if r.step == step]
        return own[-1] if own else None

    def decision_on(self, gate_id: str) -> FlowDecision | None:
        return next((d for d in self.decisions if d.gate_id == gate_id), None)

    def file(self, file_id: str) -> FileRecord | None:
        return next((f for f in self.files if f.file_id == file_id), None)


def _sorted(items: list, key: str) -> list:
    return sorted(items, key=lambda item: getattr(item, key))


class FlowStore:
    """Reads and writes one space's records. Blocking: call from a thread."""

    def __init__(self, store: Store) -> None:
        self.store = store

    def base(self, space_id: UUID | str) -> str:
        return self.store.key("spaces", str(space_id))

    def ledger(self, space_id: UUID | str) -> Ledger:
        return Ledger(self.store, UUID(str(space_id)), base=self.base(space_id))

    # --- spaces ---------------------------------------------------------------------------------

    def put_space(self, space: Space) -> None:
        self.store.put_json(f"{self.base(space.space_id)}/space.json", space, create_only=True)

    def get_space(self, space_id: UUID | str) -> Space | None:
        data = self.store.get_json(f"{self.base(space_id)}/space.json")
        return Space.model_validate(data) if data else None

    def list_spaces(self) -> list[Space]:
        spaces = [self.get_space(space_id) for space_id in self.store.list_dirs(self.store.key("spaces"))]
        return sorted((s for s in spaces if s), key=lambda s: s.created_at, reverse=True)

    # --- records --------------------------------------------------------------------------------

    def put_block(self, space_id: UUID, block: Block) -> None:
        self.store.put_json(f"{self.base(space_id)}/blocks/{block.step}/{block.block_id}.json", block, create_only=True)

    def put_release(self, space_id: UUID, release: Release) -> None:
        self.store.put_json(f"{self.base(space_id)}/releases/{release.step}/{release.release_id}.json", release,
                            create_only=True)

    def put_recheck(self, space_id: UUID, recheck: Recheck) -> None:
        self.store.put_json(f"{self.base(space_id)}/rechecks/{recheck.step}/{recheck.recheck_id}.json", recheck,
                            create_only=True)

    def put_decision(self, space_id: UUID, decision: FlowDecision) -> None:
        """Write-once per gate: a second decision on the same draft raises AlreadyExists."""
        self.store.put_json(f"{self.base(space_id)}/decisions/{decision.gate_id}.json", decision, create_only=True)

    def put_session(self, space_id: UUID, session: Session) -> None:
        self.store.put_json(f"{self.base(space_id)}/sessions/{session.session_id}/session.json", session,
                            create_only=True)

    def put_turn(self, space_id: UUID, turn: Turn) -> None:
        self.store.put_json(f"{self.base(space_id)}/sessions/{turn.session_id}/turns/{turn.turn_id}.json", turn,
                            create_only=True)

    def put_review(self, space_id: UUID, review: Review) -> None:
        self.store.put_json(f"{self.base(space_id)}/reviews/{review.revision_id}.json", review)

    def files(self, space_id: UUID | str) -> list[FileRecord]:
        files_key = f"{self.base(space_id)}/files"
        metas = [self.store.get_json(f"{files_key}/{file_id}/meta.json") for file_id in self.store.list_dirs(files_key)]
        return sorted((FileRecord.model_validate(m) for m in metas if m), key=lambda f: f.uploaded_at)

    def snapshot(self, space_id: UUID) -> Snapshot | None:
        space = self.get_space(space_id)
        if space is None:
            return None
        base = self.base(space_id)
        groups: dict[str, list[Any]] = {name: [] for name in
                                        ("blocks", "releases", "rechecks", "decisions", "sessions", "turns", "reviews")}
        models = {"blocks": Block, "releases": Release, "rechecks": Recheck, "decisions": FlowDecision,
                  "reviews": Review}
        for key in self.store.list_keys(f"{base}/"):
            rel = key[len(base) + 1:]
            top = rel.split("/", 1)[0]
            if top in models:
                data = self.store.get_json(key)
                if data:
                    groups[top].append(models[top].model_validate(data))
            elif top == "sessions":
                data = self.store.get_json(key)
                if data:
                    groups["turns" if "/turns/" in rel else "sessions"].append(
                        (Turn if "/turns/" in rel else Session).model_validate(data))
        return Snapshot(
            space=space,
            files=self.files(space_id),
            history=self.ledger(space_id).history(),
            blocks=_sorted(groups["blocks"], "saved_at"),
            releases=_sorted(groups["releases"], "at"),
            rechecks=_sorted(groups["rechecks"], "at"),
            decisions=_sorted(groups["decisions"], "at"),
            sessions=_sorted(groups["sessions"], "created_at"),
            turns=_sorted(groups["turns"], "at"),
            reviews={str(r.revision_id): r for r in groups["reviews"]},
        )
