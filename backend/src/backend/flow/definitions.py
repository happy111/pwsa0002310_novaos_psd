"""The red thread: the 8 components and 11 steps of strategy flow spec §3 and §4, exactly as defined there.

Every step is defined so the UI can show the whole end state. Only the pilot steps are live (spec D16):
`sog`, `gaps`, `whys` and `branch`. The others are later-phase steps, shown greyed out, and no action
on them is accepted (AC-17). `lsa` and `amb`, which `sog` waits on, are treated as satisfied, so the
pilot can start at Sources of growth.
"""

from dataclasses import dataclass
from enum import StrEnum

from backend.identity import Role


class StepKind(StrEnum):
    HUMAN = "human"  # a person writes it; its owner releases it
    AGENT = "agent"  # an agent drafts it
    CHOICE = "choice"  # a decider chooses from an earlier draft (no agent of its own)


class Rationale(StrEnum):
    """When a gate's rationale is required (strategy flow spec §6)."""

    FOR_CHANGES = "for_changes"
    REQUIRED = "required"
    RECOMMENDED = "recommended"


WORKFLOWS: tuple[str, ...] = ("Insights & Growth", "Hurdles & Imperatives", "Formulations & Measures")

# Display names of the agents that the components use (strategy flow spec §3).
AGENT_NAMES: dict[str, str] = {
    "behavior_gap": "Behavior Gap",
    "five_whys": "5 Whys",
    "human_insights": "Human Insights",
    "mob_rubric": "MoB rubric",
    "pfs": "PFS",
}
# The agents that exist and are called in the PoC.
LIVE_AGENTS = frozenset({"behavior_gap", "five_whys"})


@dataclass(frozen=True)
class StepDef:
    key: str
    label: str
    # Short name for "Waiting on ..." and links, e.g. "Sources of growth".
    name: str
    component: str
    owner: Role
    agent: str | None
    requires: tuple[str, ...]
    kind: StepKind
    decider: Role | None = None
    gate: str | None = None
    rationale: Rationale | None = None
    pilot: bool = False

    @property
    def gated(self) -> bool:
        return self.decider is not None


@dataclass(frozen=True)
class ComponentDef:
    id: str
    number: int
    name: str
    workflow: str
    owner: Role
    steps: tuple[str, ...]
    agents: tuple[str, ...] = ()
    # Soft dependencies: checked and flagged by Red Team, never blocking (strategy flow spec §4).
    soft: tuple[str, ...] = ()

    @property
    def human_only(self) -> bool:
        return not self.agents


IG, HI, FM = WORKFLOWS

COMPONENTS: tuple[ComponentDef, ...] = (
    ComponentDef("lsa", 1, "Landscape & situational analysis", IG, Role.IPST, ("lsa",)),
    ComponentDef("amb", 2, "Ambition & value proposition", IG, Role.IPST, ("amb",)),
    ComponentDef("sog", 3, "Sources & waves of growth", IG, Role.IPST, ("sog", "gaps"), ("behavior_gap",)),
    ComponentDef("di", 4, "Deep insights", IG, Role.IPST, ("whys", "branch", "insight"), ("five_whys", "human_insights")),
    ComponentDef("bt", 5, "Brutal truths", HI, Role.IPST, ("bt",)),
    ComponentDef("mob", 6, "Make-or-Breaks (MoBs)", HI, Role.IPST, ("mob",), ("mob_rubric",), soft=("bt",)),
    ComponentDef("pfs", 7, "Product functional strategies (PFS)", FM, Role.FUNCTIONAL, ("pfs",), ("pfs",)),
    ComponentDef("met", 8, "MoB metrics", FM, Role.FUNCTIONAL, ("met",)),
)

STEPS: tuple[StepDef, ...] = (
    StepDef("lsa", "Release the landscape and situational analysis", "Landscape", "lsa", Role.INSIGHTS, None, (),
            StepKind.HUMAN),
    StepDef("amb", "Endorse the ambition and value proposition", "Ambition", "amb", Role.IPST, None, ("lsa",),
            StepKind.HUMAN),
    StepDef("sog", "Define sources and waves of growth", "Sources of growth", "sog", Role.IPST, None, ("amb",),
            StepKind.HUMAN, pilot=True),
    StepDef("gaps", "Behavior gaps ready for 5 Whys", "Behavior gaps", "sog", Role.INSIGHTS, "behavior_gap", ("sog",),
            StepKind.AGENT, decider=Role.INSIGHTS, gate="Behavior gaps, SME review", rationale=Rationale.FOR_CHANGES,
            pilot=True),
    # No gate (strategy flow spec §4); its owner releases it (spec R-FL-5).
    StepDef("whys", "Causal branches (5 Whys)", "5 Whys", "di", Role.INSIGHTS, "five_whys", ("gaps",),
            StepKind.AGENT, pilot=True),
    StepDef("branch", "Choose branch and bias", "Branch and bias", "di", Role.IPST, None, ("whys",),
            StepKind.CHOICE, decider=Role.IPST, gate="Branch and bias", rationale=Rationale.REQUIRED, pilot=True),
    StepDef("insight", "Select the human insight", "Human insight", "di", Role.IPST, "human_insights", ("branch",),
            StepKind.AGENT, decider=Role.IPST, gate="Human insight", rationale=Rationale.RECOMMENDED),
    StepDef("bt", "Write and agree the brutal truths", "Brutal truths", "bt", Role.IPST, None, ("insight",),
            StepKind.HUMAN),
    StepDef("mob", "Score and approve the MoB set", "Make-or-Breaks", "mob", Role.IPST, "mob_rubric", ("sog",),
            StepKind.AGENT, decider=Role.IPST, gate="Make-or-Breaks", rationale=Rationale.REQUIRED),
    StepDef("pfs", "Draft and finalize PFS per MoB", "Functional strategies", "pfs", Role.FUNCTIONAL, "pfs", ("mob",),
            StepKind.AGENT, decider=Role.FUNCTIONAL, gate="Functional strategies", rationale=Rationale.RECOMMENDED),
    StepDef("met", "Define the MoB metrics", "MoB metrics", "met", Role.FUNCTIONAL, None, ("pfs",), StepKind.HUMAN),
)

STEPS_BY_KEY: dict[str, StepDef] = {step.key: step for step in STEPS}
COMPONENTS_BY_ID: dict[str, ComponentDef] = {component.id: component for component in COMPONENTS}

PILOT_STEPS: frozenset[str] = frozenset(step.key for step in STEPS if step.pilot)
# Later-phase steps that pilot steps wait on: they count as released for their dependants (spec D16).
PILOT_SATISFIED: frozenset[str] = frozenset({"lsa", "amb"})

# Which pilot step each live agent drafts.
STEP_FOR_AGENT: dict[str, str] = {"behavior_gap": "gaps", "five_whys": "whys"}


def component_of(step_key: str) -> ComponentDef:
    return COMPONENTS_BY_ID[STEPS_BY_KEY[step_key].component]
