import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from backend.state import (
    Agent,
    Decision,
    DecisionKind,
    Revision,
    RunState,
    TransitionError,
    check_decision,
    check_start_behavior_gap,
    check_start_five_whys,
    derive_state,
)

T0 = datetime(2026, 10, 13, 9, 0, tzinfo=UTC)


class Run:
    """A run's history, built step by step the way the Workflow API would record it."""

    def __init__(self):
        self.revisions: list[Revision] = []
        self.decisions: list[Decision] = []

    def _tick(self) -> datetime:
        return T0 + timedelta(minutes=len(self.revisions) + len(self.decisions))

    def gap(self) -> Revision:
        parent = check_start_behavior_gap(self.revisions, self.decisions)
        rev = Revision(revision_id=uuid.uuid4(), agent=Agent.BEHAVIOR_GAP, created_at=self._tick(), parent_revision_id=parent)
        self.revisions.append(rev)
        return rev

    def whys(self, gap: Revision) -> Revision:
        prior = check_start_five_whys(self.revisions, self.decisions, gap.revision_id)
        rev = Revision(
            revision_id=uuid.uuid4(),
            agent=Agent.FIVE_WHYS,
            created_at=self._tick(),
            parent_revision_id=prior,
            gap_revision_id=gap.revision_id,
        )
        self.revisions.append(rev)
        return rev

    def decide(self, rev: Revision, kind: DecisionKind, comment: str = "") -> None:
        check_decision(self.revisions, self.decisions, rev.revision_id)
        self.decisions.append(
            Decision(revision_id=rev.revision_id, decision=kind, approver_id="Kendall", timestamp=self._tick(), comment=comment)
        )

    @property
    def state(self) -> RunState | None:
        return derive_state(self.revisions, self.decisions)


@contextmanager
def _raises(code: str):
    with pytest.raises(TransitionError) as info:
        yield
    assert info.value.code == code


def test_new_run_has_no_state_and_can_start_behavior_gap():
    run = Run()
    assert run.state is None
    assert run.gap().parent_revision_id is None
    assert run.state is RunState.GAP_DRAFT


def test_gap_draft_waits_for_gate_1():
    run = Run()
    gap = run.gap()
    with _raises("pending_review"):
        run.gap()
    with _raises("gap_not_approved"):  # AC-4
        run.whys(gap)


def test_request_changes_makes_a_child_revision():
    run = Run()
    v1 = run.gap()
    run.decide(v1, DecisionKind.REQUEST_CHANGES, "Split the second gap.")
    assert run.state is RunState.GAP_DRAFT
    v2 = run.gap()
    assert v2.parent_revision_id == v1.revision_id  # R-LC-2


def test_only_the_latest_revision_can_be_decided():
    run = Run()
    v1 = run.gap()
    run.decide(v1, DecisionKind.REQUEST_CHANGES, "Split the second gap.")
    run.gap()
    with _raises("already_decided"):
        run.decide(v1, DecisionKind.APPROVE)


def test_superseded_revision_cannot_be_decided():
    run = Run()
    v1 = run.gap()
    # A second revision without a decision on v1 can only appear through bad data; the check still holds.
    run.revisions.append(Revision(revision_id=uuid.uuid4(), agent=Agent.BEHAVIOR_GAP, created_at=T0 + timedelta(hours=1)))
    with _raises("superseded"):
        run.decide(v1, DecisionKind.APPROVE)


def test_approval_locks_the_gap_and_opens_five_whys():
    run = Run()
    gap = run.gap()
    run.decide(gap, DecisionKind.APPROVE)
    assert run.state is RunState.GAP_APPROVED
    with _raises("gap_locked"):
        run.gap()
    tree = run.whys(gap)
    assert tree.parent_revision_id is None
    assert run.state is RunState.WHYS_DRAFT


def test_five_whys_needs_the_approved_gap_revision():
    run = Run()
    v1 = run.gap()
    run.decide(v1, DecisionKind.REQUEST_CHANGES, "Tighten the segment.")
    v2 = run.gap()
    run.decide(v2, DecisionKind.APPROVE)
    with _raises("gap_not_approved"):  # v1 was sent back, not approved
        run.whys(v1)
    stranger = Revision(revision_id=uuid.uuid4(), agent=Agent.BEHAVIOR_GAP, created_at=T0)
    with _raises("gap_not_approved"):
        run.whys(stranger)


def test_five_whys_iterates_through_gate_2():
    run = Run()
    gap = run.gap()
    run.decide(gap, DecisionKind.APPROVE)
    t1 = run.whys(gap)
    with _raises("pending_review"):
        run.whys(gap)
    run.decide(t1, DecisionKind.REQUEST_CHANGES, "Go deeper on branches 1 and 2.")
    t2 = run.whys(gap)
    assert t2.parent_revision_id == t1.revision_id


def test_whys_approved_is_terminal():
    # R-LC-4
    run = Run()
    gap = run.gap()
    run.decide(gap, DecisionKind.APPROVE)
    tree = run.whys(gap)
    run.decide(tree, DecisionKind.APPROVE)
    assert run.state is RunState.WHYS_APPROVED
    with _raises("terminal"):
        run.whys(gap)
    with _raises("terminal"):
        run.gap()
    with _raises("already_decided"):
        run.decide(tree, DecisionKind.REQUEST_CHANGES, "too late")


def test_unknown_revision_cannot_be_decided():
    run = Run()
    run.gap()
    with _raises("unknown_revision"):
        check_decision(run.revisions, run.decisions, uuid.uuid4())


class TestRecords:
    def test_request_changes_needs_a_comment(self):
        with pytest.raises(ValidationError, match="needs a comment"):
            Decision(revision_id=uuid.uuid4(), decision="request_changes", approver_id="Kendall", timestamp=T0, comment=" ")

    def test_approver_is_required(self):
        # R-LC-3
        with pytest.raises(ValidationError):
            Decision(revision_id=uuid.uuid4(), decision="approve", approver_id=" ", timestamp=T0)

    def test_five_whys_revision_links_its_gap(self):
        with pytest.raises(ValidationError):
            Revision(revision_id=uuid.uuid4(), agent="five_whys", created_at=T0)
        with pytest.raises(ValidationError):
            Revision(revision_id=uuid.uuid4(), agent="behavior_gap", created_at=T0, gap_revision_id=uuid.uuid4())

    def test_records_are_immutable(self):
        decision = Decision(revision_id=uuid.uuid4(), decision="approve", approver_id="Kendall", timestamp=T0)
        with pytest.raises(ValidationError):
            decision.comment = "edited"
