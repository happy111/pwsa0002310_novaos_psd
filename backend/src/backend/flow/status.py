"""Step state, component roll-up and tasks (strategy flow spec §5.1 to §5.3) as pure functions.

Nothing here is stored (spec D14): the Workflow API turns a space's records into `StepFacts`, and these
functions derive everything else. The same records always give the same states and tasks.

Two readings of the spec, both recorded in spec §4.1:
- §5.1 checks `released_at` first, so a released step would stay released while its owner re-checks it.
  The state diagram has `stale --> at_gate: re-check`, so work newer than a step's last release (a new
  draft, a re-check, newly saved text) takes precedence. That is the only change to the algorithm.
- §5.3 lists four task kinds. Two situations it does not cover get a task too: an agent step whose gate
  asked for changes (`run`, spec R-FL-9), and a 5 Whys draft waiting for its owner to release it
  (`release`, spec R-FL-5).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from backend.flow.definitions import COMPONENTS, PILOT_SATISFIED, STEPS, STEPS_BY_KEY, StepKind
from backend.identity import Role


class Status(StrEnum):
    WAITING = "waiting"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    AT_GATE = "at_gate"
    RELEASED = "released"
    STALE = "stale"


@dataclass(frozen=True)
class StepFacts:
    """What a step's records say, as of now."""

    released_at: datetime | None = None
    # IN_PROGRESS or AT_GATE, for work newer than the step's last release.
    work: Status | None = None
    running: bool = False
    # The gate asked for changes; the owner runs the agent again (spec R-FL-9).
    needs_run: bool = False
    # A draft that only its owner releases (5 Whys, spec R-FL-5).
    awaiting_release: bool = False


NO_FACTS = StepFacts()


@dataclass(frozen=True)
class StepState:
    key: str
    status: Status
    waiting_on: tuple[str, ...]
    stale_because: tuple[str, ...]
    released_at: datetime | None
    running: bool
    later: bool


class TaskKind(StrEnum):
    RUN = "run"
    WRITE = "write"
    DECIDE = "decide"
    REFRESH = "refresh"
    RELEASE = "release"


@dataclass(frozen=True)
class Task:
    kind: TaskKind
    step: str
    title: str
    role: Role


def _released(facts: Mapping[str, StepFacts], key: str) -> bool:
    return key in PILOT_SATISFIED or facts.get(key, NO_FACTS).released_at is not None


def step_states(facts: Mapping[str, StepFacts]) -> dict[str, StepState]:
    """§5.1 for every step."""
    states = {}
    for step in STEPS:
        f = facts.get(step.key, NO_FACTS)
        missing = tuple(r for r in step.requires if not _released(facts, r))
        stale_because = tuple(
            r for r in step.requires
            if f.released_at is not None
            and (upstream := facts.get(r, NO_FACTS).released_at) is not None
            and upstream > f.released_at
        )
        progress = Status.IN_PROGRESS if f.running else f.work
        if f.released_at is not None and progress is None:
            status = Status.STALE if stale_because else Status.RELEASED
        elif missing:
            status = Status.WAITING
        else:
            status = progress or Status.READY
        states[step.key] = StepState(
            key=step.key,
            status=status,
            waiting_on=missing if status is Status.WAITING else (),
            stale_because=stale_because,
            released_at=f.released_at,
            running=f.running,
            later=not step.pilot,
        )
    return states


def component_states(states: Mapping[str, StepState]) -> dict[str, Status]:
    """§5.2: each component rolls up its steps."""
    result = {}
    for component in COMPONENTS:
        statuses = [states[key].status for key in component.steps]
        done = {Status.RELEASED, Status.STALE}
        if all(s in done for s in statuses):
            result[component.id] = Status.STALE if Status.STALE in statuses else Status.RELEASED
        elif Status.AT_GATE in statuses:
            result[component.id] = Status.AT_GATE
        elif Status.IN_PROGRESS in statuses or any(s in done for s in statuses):
            result[component.id] = Status.IN_PROGRESS
        else:
            result[component.id] = Status.READY if statuses[0] is Status.READY else Status.WAITING
    return result


def tasks(states: Mapping[str, StepState], facts: Mapping[str, StepFacts]) -> list[Task]:
    """§5.3, for pilot steps only: a later-phase step gives nobody a task (spec D16). In thread order."""
    result = []
    for step in STEPS:
        state, f = states[step.key], facts.get(step.key, NO_FACTS)
        if state.later or state.running:
            continue
        human = step.kind is StepKind.HUMAN
        if state.status is Status.READY and step.kind is StepKind.AGENT:
            result.append(Task(TaskKind.RUN, step.key, f"Run: {step.label}", step.owner))
        elif state.status in (Status.READY, Status.IN_PROGRESS) and human:
            result.append(Task(TaskKind.WRITE, step.key, step.label, step.owner))
        elif state.status is Status.IN_PROGRESS and f.needs_run:
            result.append(Task(TaskKind.RUN, step.key, f"Run: {step.label}", step.owner))
        elif state.status is Status.IN_PROGRESS and f.awaiting_release:
            result.append(Task(TaskKind.RELEASE, step.key, f"Release: {step.label}", step.owner))
        elif state.status is Status.AT_GATE and step.decider is not None:
            result.append(Task(TaskKind.DECIDE, step.key, f"Decide: {step.label}", step.decider))
        elif state.status is Status.STALE:
            result.append(Task(TaskKind.REFRESH, step.key, f"Re-check: {step.label}", step.owner))
    return result


def names(keys: tuple[str, ...]) -> list[dict[str, str]]:
    return [{"key": key, "name": STEPS_BY_KEY[key].name} for key in keys]
