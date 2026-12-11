"""The red thread's definitions and the pure state rules (strategy flow spec §3 to §5.3, spec v0.7 §4.1)."""

from datetime import UTC, datetime, timedelta

import pytest

from backend.flow.definitions import COMPONENTS, PILOT_STEPS, STEPS, STEPS_BY_KEY
from backend.flow.status import Status, StepFacts, TaskKind, component_states, step_states, tasks
from backend.identity import Role

T0 = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


# Strategy flow spec §4, one row per step: owner, agent, waits on, decider.
SPEC_STEPS = [
    ("lsa", "lsa", Role.INSIGHTS, None, (), None),
    ("amb", "amb", Role.IPST, None, ("lsa",), None),
    ("sog", "sog", Role.IPST, None, ("amb",), None),
    ("gaps", "sog", Role.INSIGHTS, "behavior_gap", ("sog",), Role.INSIGHTS),
    ("whys", "di", Role.INSIGHTS, "five_whys", ("gaps",), None),
    ("branch", "di", Role.IPST, None, ("whys",), Role.IPST),
    ("insight", "di", Role.IPST, "human_insights", ("branch",), Role.IPST),
    ("bt", "bt", Role.IPST, None, ("insight",), None),
    ("mob", "mob", Role.IPST, "mob_rubric", ("sog",), Role.IPST),
    ("pfs", "pfs", Role.FUNCTIONAL, "pfs", ("mob",), Role.FUNCTIONAL),
    ("met", "met", Role.FUNCTIONAL, None, ("pfs",), None),
]


class TestDefinitions:
    def test_eleven_steps_exactly_as_the_spec_table(self):
        assert [s.key for s in STEPS] == [row[0] for row in SPEC_STEPS]
        for key, component, owner, agent, requires, decider in SPEC_STEPS:
            step = STEPS_BY_KEY[key]
            assert (step.component, step.owner, step.agent, step.requires, step.decider) == (
                component, owner, agent, requires, decider), key

    def test_eight_components_in_three_workflows(self):
        assert [(c.number, c.id, c.owner) for c in COMPONENTS] == [
            (1, "lsa", Role.IPST), (2, "amb", Role.IPST), (3, "sog", Role.IPST), (4, "di", Role.IPST),
            (5, "bt", Role.IPST), (6, "mob", Role.IPST), (7, "pfs", Role.FUNCTIONAL), (8, "met", Role.FUNCTIONAL)]
        assert {c.workflow for c in COMPONENTS} == {"Insights & Growth", "Hurdles & Imperatives", "Formulations & Measures"}
        assert sorted(k for c in COMPONENTS for k in c.steps) == sorted(s.key for s in STEPS)
        assert next(c for c in COMPONENTS if c.id == "mob").soft == ("bt",)  # traces to, not blocking

    def test_only_the_pilot_steps_are_live(self):
        assert PILOT_STEPS == {"sog", "gaps", "whys", "branch"}  # spec D16


def states(**facts: StepFacts):
    return step_states(facts)


class TestStepStates:
    def test_a_fresh_space_starts_at_sources_of_growth(self):
        s = states()
        assert s["sog"].status is Status.READY  # lsa and amb are greyed out and do not block (D16)
        assert s["gaps"].status is Status.WAITING and s["gaps"].waiting_on == ("sog",)
        assert s["whys"].waiting_on == ("gaps",) and s["branch"].waiting_on == ("whys",)
        assert all(s[k].later for k in ("lsa", "amb", "insight", "bt", "mob", "pfs", "met"))
        assert not any(s[k].later for k in PILOT_STEPS)

    def test_releasing_a_step_makes_its_dependants_ready(self):
        s = states(sog=StepFacts(released_at=at(1)))
        assert s["sog"].status is Status.RELEASED
        assert s["gaps"].status is Status.READY
        assert s["mob"].status is Status.READY  # later phase: computed, but nobody gets a task

    def test_releasing_upstream_again_makes_dependants_stale_and_says_why(self):
        s = states(sog=StepFacts(released_at=at(5)), gaps=StepFacts(released_at=at(3)))
        assert s["gaps"].status is Status.STALE and s["gaps"].stale_because == ("sog",)

    def test_work_after_a_release_comes_first(self):
        # stale --> at_gate: re-check (§5 state diagram).
        s = states(sog=StepFacts(released_at=at(5)), gaps=StepFacts(released_at=at(3), work=Status.AT_GATE))
        assert s["gaps"].status is Status.AT_GATE and s["gaps"].stale_because == ("sog",)

    def test_a_running_agent_is_in_progress(self):
        s = states(sog=StepFacts(released_at=at(1)), gaps=StepFacts(running=True, work=Status.AT_GATE))
        assert s["gaps"].status is Status.IN_PROGRESS and s["gaps"].running

    def test_waiting_wins_over_work_upstream_of_it(self):
        assert states(branch=StepFacts(work=Status.AT_GATE))["branch"].status is Status.WAITING


class TestTasks:
    def assigned(self, **facts):
        return [(t.kind, t.step, t.role) for t in tasks(step_states(facts), facts)]

    def test_fresh_space_gives_the_strategy_owner_sources_of_growth_to_write(self):
        assert self.assigned() == [(TaskKind.WRITE, "sog", Role.IPST)]

    def test_released_sources_of_growth_gives_the_insights_lead_a_run(self):
        facts = {"sog": StepFacts(released_at=at(1))}
        [task] = tasks(step_states(facts), facts)
        assert (task.kind, task.title, task.role) == (TaskKind.RUN, "Run: Behavior gaps ready for 5 Whys", Role.INSIGHTS)

    def test_a_draft_at_the_gate_is_the_deciders_task(self):
        assert self.assigned(sog=StepFacts(released_at=at(1)), gaps=StepFacts(work=Status.AT_GATE)) == [
            (TaskKind.DECIDE, "gaps", Role.INSIGHTS)]

    def test_requested_changes_and_unreleased_trees_go_back_to_their_owner(self):
        assert self.assigned(sog=StepFacts(released_at=at(1)),
                             gaps=StepFacts(work=Status.IN_PROGRESS, needs_run=True)) == [(TaskKind.RUN, "gaps", Role.INSIGHTS)]
        assert self.assigned(sog=StepFacts(released_at=at(1)), gaps=StepFacts(released_at=at(2)),
                             whys=StepFacts(work=Status.IN_PROGRESS, awaiting_release=True)) == [
            (TaskKind.RELEASE, "whys", Role.INSIGHTS)]

    def test_stale_steps_are_re_checked_by_their_owner(self):
        # A stale step still counts as released (§5.1), so 5 Whys stays ready beside the re-check.
        assert self.assigned(sog=StepFacts(released_at=at(5)), gaps=StepFacts(released_at=at(3))) == [
            (TaskKind.REFRESH, "gaps", Role.INSIGHTS), (TaskKind.RUN, "whys", Role.INSIGHTS)]

    def test_running_and_later_steps_give_no_task(self):
        assert self.assigned(sog=StepFacts(released_at=at(1)), gaps=StepFacts(running=True)) == []
        everything = {k: StepFacts(released_at=at(1)) for k in PILOT_STEPS}
        assert self.assigned(**everything) == []  # insight and mob are now ready, but in a later phase


class TestComponents:
    @pytest.mark.parametrize("facts, expected", [
        ({}, Status.READY),  # its first step is ready
        ({"sog": StepFacts(released_at=at(1))}, Status.IN_PROGRESS),  # rule 3: a step is released
        ({"sog": StepFacts(released_at=at(1)), "gaps": StepFacts(work=Status.AT_GATE)}, Status.AT_GATE),
        ({"sog": StepFacts(released_at=at(1)), "gaps": StepFacts(released_at=at(2))}, Status.RELEASED),
        ({"sog": StepFacts(released_at=at(5)), "gaps": StepFacts(released_at=at(2))}, Status.STALE),
    ])
    def test_sources_of_growth_rolls_up_its_two_steps(self, facts, expected):
        assert component_states(step_states(facts))["sog"] is expected

    def test_a_component_whose_first_step_waits_is_waiting(self):
        assert component_states(step_states({}))["di"] is Status.WAITING
