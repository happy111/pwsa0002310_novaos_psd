"""Run lifecycle (spec §4) as pure functions over a run's revisions and decisions.

State is derived, never stored: the same records always give the same state, and there is no status
field to fall out of step with them (D3). The Workflow API runs these checks before it starts an agent
or records a decision; a TransitionError maps to HTTP 409, or 404 for an unknown revision.
"""

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RunState(StrEnum):
    GAP_DRAFT = "gap_draft"
    GAP_APPROVED = "gap_approved"
    WHYS_DRAFT = "whys_draft"
    WHYS_APPROVED = "whys_approved"  # terminal (R-LC-4)


class Agent(StrEnum):
    BEHAVIOR_GAP = "behavior_gap"
    FIVE_WHYS = "five_whys"


class DecisionKind(StrEnum):
    APPROVE = "approve"
    REQUEST_CHANGES = "request_changes"


class Revision(BaseModel):
    """One agent output. Immutable (R-LC-2); a change is a new revision pointing at its parent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision_id: UUID
    agent: Agent
    created_at: datetime
    parent_revision_id: UUID | None = None
    # five_whys only: the approved gap revision this tree analyses.
    gap_revision_id: UUID | None = None

    @model_validator(mode="after")
    def gap_link(self) -> "Revision":
        if (self.agent is Agent.FIVE_WHYS) != (self.gap_revision_id is not None):
            raise ValueError("gap_revision_id is set on five_whys revisions and only there")
        return self


class Decision(BaseModel):
    """A gate decision on one revision (R-LC-3). At most one per revision, never edited."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision_id: UUID
    decision: DecisionKind
    # No SSO in the PoC: this is the name the reviewer typed at the gate (spec NFR-2).
    approver_id: str = Field(min_length=1, pattern=r"\S")
    timestamp: datetime
    comment: str = ""
    # The gate checklist items the reviewer confirmed, as shown to them.
    checklist: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def changes_need_a_comment(self) -> "Decision":
        # The comment becomes the instruction for the next revision.
        if self.decision is DecisionKind.REQUEST_CHANGES and not self.comment.strip():
            raise ValueError("request_changes needs a comment")
        return self


class TransitionError(Exception):
    """A lifecycle rule blocks the request. `code` lets the API pick the HTTP status."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _latest(revisions: Sequence[Revision], agent: Agent) -> Revision | None:
    own = [r for r in revisions if r.agent is agent]
    return max(own, key=lambda r: r.created_at) if own else None


def _decision_on(decisions: Sequence[Decision], revision_id: UUID) -> Decision | None:
    return next((d for d in decisions if d.revision_id == revision_id), None)


def _approved(decisions: Sequence[Decision], revision_id: UUID) -> bool:
    decision = _decision_on(decisions, revision_id)
    return decision is not None and decision.decision is DecisionKind.APPROVE


def derive_state(revisions: Sequence[Revision], decisions: Sequence[Decision]) -> RunState | None:
    """The run's §4 state, or None before the first Behavior Gap revision exists."""
    whys = [r for r in revisions if r.agent is Agent.FIVE_WHYS]
    if whys:
        if any(_approved(decisions, r.revision_id) for r in whys):
            return RunState.WHYS_APPROVED
        return RunState.WHYS_DRAFT
    gaps = [r for r in revisions if r.agent is Agent.BEHAVIOR_GAP]
    if gaps:
        if any(_approved(decisions, r.revision_id) for r in gaps):
            return RunState.GAP_APPROVED
        return RunState.GAP_DRAFT
    return None


def check_start_behavior_gap(revisions: Sequence[Revision], decisions: Sequence[Decision]) -> UUID | None:
    """May a Behavior Gap run start? Returns the new revision's parent: None for the first revision,
    else the revision Gate 1 sent back. Raises TransitionError otherwise."""
    state = derive_state(revisions, decisions)
    if state is None:
        return None
    if state is RunState.GAP_DRAFT:
        latest = _latest(revisions, Agent.BEHAVIOR_GAP)
        if _decision_on(decisions, latest.revision_id) is None:
            raise TransitionError("pending_review", "Gate 1 has not reviewed the latest gap revision yet")
        return latest.revision_id
    if state is RunState.WHYS_APPROVED:
        raise TransitionError("terminal", "the run is whys_approved; nothing can change")
    raise TransitionError("gap_locked", f"the run is {state}; the approved gap can no longer change")


def check_start_five_whys(
    revisions: Sequence[Revision], decisions: Sequence[Decision], gap_revision_id: UUID
) -> UUID | None:
    """May a 5 Whys run start against `gap_revision_id`? Returns the new revision's prior revision:
    None for the first tree, else the tree Gate 2 sent back. Raises TransitionError otherwise."""
    state = derive_state(revisions, decisions)
    if state is RunState.WHYS_APPROVED:
        raise TransitionError("terminal", "the run is whys_approved; no further agent runs (R-LC-4)")
    gap = next((r for r in revisions if r.revision_id == gap_revision_id), None)
    if gap is None or gap.agent is not Agent.BEHAVIOR_GAP or not _approved(decisions, gap_revision_id):
        # R-LC-1 / AC-4.
        raise TransitionError("gap_not_approved", "5 Whys needs a gap revision approved at Gate 1")
    if state is RunState.GAP_APPROVED:
        return None
    latest = _latest(revisions, Agent.FIVE_WHYS)
    if _decision_on(decisions, latest.revision_id) is None:
        raise TransitionError("pending_review", "Gate 2 has not reviewed the latest 5 Whys revision yet")
    return latest.revision_id


def check_decision(revisions: Sequence[Revision], decisions: Sequence[Decision], revision_id: UUID) -> None:
    """May a gate decision be recorded on `revision_id`? Only on the latest revision of its agent, and
    only once. Raises TransitionError otherwise."""
    revision = next((r for r in revisions if r.revision_id == revision_id), None)
    if revision is None:
        raise TransitionError("unknown_revision", f"no revision {revision_id} in this run")
    if _decision_on(decisions, revision_id) is not None:
        raise TransitionError("already_decided", "this revision already has a decision")
    if _latest(revisions, revision.agent).revision_id != revision_id:
        raise TransitionError("superseded", "a newer revision exists; review that one")
