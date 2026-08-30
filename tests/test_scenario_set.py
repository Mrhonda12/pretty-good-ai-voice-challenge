"""The ten submission scenarios.

The challenge needs ten diverse, realistic conversations. These tests pin the
shape of the set -- that it is complete, that each entry can actually sustain a
conversation, and above all that no scenario hands the patient the answer it is
supposed to obtain from the agent.

Nothing here dials, opens a socket, or reads the network.
"""

import pytest

from src import scenarios
from src.models import instruction_leakage
from src.scenarios import ALL_SCENARIOS, DEVELOPMENT_SCENARIOS, SUBMISSION_SCENARIOS

EXPECTED_IDS = [
    "appointment-new",
    "appointment-reschedule",
    "appointment-cancel",
    "refill",
    "insurance",
    "hours-location",
    "ambiguous-scheduling",
    "interruption",
    "conflicting-info",
    "edge-case",
]

SUBMISSION = pytest.mark.parametrize("scenario_id", EXPECTED_IDS)


def flat(text: str) -> str:
    return " ".join(text.lower().split())


# --- the set ----------------------------------------------------------------

def test_there_are_exactly_ten_submission_scenarios():
    assert len(SUBMISSION_SCENARIOS) == 10


def test_the_submission_ids_are_the_agreed_ones():
    assert list(SUBMISSION_SCENARIOS) == EXPECTED_IDS


def test_every_id_is_unique_across_the_whole_registry():
    ids = list(SUBMISSION_SCENARIOS) + list(DEVELOPMENT_SCENARIOS)
    assert len(ids) == len(set(ids))


def test_registry_ids_match_the_scenario_objects():
    for sid, scenario in ALL_SCENARIOS.items():
        assert scenario.id == sid


def test_the_smoke_scenario_is_available_but_not_one_of_the_ten():
    assert "smoke" in ALL_SCENARIOS
    assert "smoke" in DEVELOPMENT_SCENARIOS
    assert "smoke" not in SUBMISSION_SCENARIOS
    assert scenarios.get("smoke").id == "smoke"


def test_is_submission_distinguishes_the_two_groups():
    assert scenarios.is_submission("refill")
    assert not scenarios.is_submission("smoke")


def test_the_categories_are_diverse():
    """Ten calls that all test scheduling would not be ten diverse tests."""
    categories = {s.category for s in SUBMISSION_SCENARIOS.values()}
    assert len(categories) >= 8


def test_every_scenario_has_a_distinct_persona():
    """So the ten recordings do not all sound like the same caller."""
    names = [s.persona.name for s in SUBMISSION_SCENARIOS.values()]
    manners = [s.persona.manner for s in SUBMISSION_SCENARIOS.values()]

    assert len(set(names)) == len(names)
    assert len(set(manners)) == len(manners)


# --- each scenario can sustain a conversation -------------------------------

@SUBMISSION
def test_scenario_has_a_non_empty_goal(scenario_id):
    goal = SUBMISSION_SCENARIOS[scenario_id].goal
    assert goal.strip()
    assert len(goal.split()) >= 5, "a one-word goal cannot steer a call"


@SUBMISSION
def test_scenario_has_at_least_two_follow_up_behaviors(scenario_id):
    assert len(SUBMISSION_SCENARIOS[scenario_id].behaviors) >= 3


@SUBMISSION
def test_scenario_has_clarification_behavior(scenario_id):
    assert SUBMISSION_SCENARIOS[scenario_id].clarification_behavior


@SUBMISSION
def test_scenario_has_recovery_behavior(scenario_id):
    assert SUBMISSION_SCENARIOS[scenario_id].recovery_behavior


@SUBMISSION
def test_scenario_has_fallback_behavior(scenario_id):
    assert SUBMISSION_SCENARIOS[scenario_id].fallback_behavior


@SUBMISSION
def test_scenario_has_stop_conditions(scenario_id):
    assert len(SUBMISSION_SCENARIOS[scenario_id].stop_conditions) >= 2


@SUBMISSION
def test_scenario_has_something_for_the_patient_to_know(scenario_id):
    scenario = SUBMISSION_SCENARIOS[scenario_id]
    assert scenario.known_facts
    assert scenario.withheld_facts, "nothing held back means nothing to be asked for"


@SUBMISSION
def test_scenario_is_budgeted_for_one_to_three_minutes(scenario_id):
    seconds = SUBMISSION_SCENARIOS[scenario_id].max_seconds
    assert 120 <= seconds <= 240, f"{scenario_id} is budgeted at {seconds}s"


# --- prompt safety: no oracle, no answer key --------------------------------

@SUBMISSION
def test_scenario_leaks_no_evaluation_fields_into_the_prompt(scenario_id):
    leaks = instruction_leakage(SUBMISSION_SCENARIOS[scenario_id])
    assert leaks == [], f"{scenario_id} leaks the answer key: {leaks}"


@SUBMISSION
def test_desired_outcome_is_absent_from_the_prompt(scenario_id):
    scenario = SUBMISSION_SCENARIOS[scenario_id]
    assert scenario.desired_outcome, "the grader still needs this field"
    assert scenario.desired_outcome not in scenario.to_instructions()


@SUBMISSION
def test_success_criteria_are_absent_from_the_prompt(scenario_id):
    scenario = SUBMISSION_SCENARIOS[scenario_id]
    assert scenario.success_criteria
    instructions = scenario.to_instructions()
    for criterion in scenario.success_criteria:
        assert criterion not in instructions


@SUBMISSION
def test_edge_case_probe_is_absent_from_the_prompt(scenario_id):
    """The probe is a bug hypothesis. A caller would not have one."""
    scenario = SUBMISSION_SCENARIOS[scenario_id]
    assert scenario.edge_case_probe
    assert scenario.edge_case_probe not in scenario.to_instructions()


@SUBMISSION
def test_prompt_carries_no_evaluator_vocabulary(scenario_id):
    """Words that only a test author would use betray the framing.

    Matched on word boundaries, not as substrings: "the strictest case" is
    ordinary English and contains "test case" by accident.
    """
    import re

    instructions = flat(SUBMISSION_SCENARIOS[scenario_id].to_instructions())
    for phrase in (
        "success criteria",
        "desired outcome",
        "expected answer",
        "evaluator",
        "test case",
        "the agent should",
        "correct answer",
        "hypothesis",
    ):
        pattern = r"\b" + r"\s+".join(re.escape(w) for w in phrase.split()) + r"\b"
        assert not re.search(pattern, instructions), (
            f"{scenario_id} prompt contains {phrase!r}"
        )


@SUBMISSION
def test_prompt_states_the_patient_does_not_know_office_facts(scenario_id):
    instructions = flat(SUBMISSION_SCENARIOS[scenario_id].to_instructions())

    assert "you do not know the answer to your own question" in instructions
    assert "unless they said it out loud to you" in instructions


@SUBMISSION
def test_prompt_requires_re_asking_before_giving_up(scenario_id):
    instructions = flat(SUBMISSION_SCENARIOS[scenario_id].to_instructions())

    assert "ask yours again in different words" in instructions
    assert "if you have asked twice" in instructions


@SUBMISSION
def test_prompt_never_calls_the_other_party_an_agent(scenario_id):
    """A real caller thinks they are talking to a person at a front desk."""
    scenario = SUBMISSION_SCENARIOS[scenario_id]
    patient_facing = " ".join(
        [
            scenario.goal,
            *scenario.behaviors,
            *scenario.clarification_behavior,
            *scenario.recovery_behavior,
            *scenario.fallback_behavior,
            *scenario.stop_conditions,
        ]
    ).lower()
    assert "the agent" not in patient_facing
    assert "the target" not in patient_facing
    assert "the system" not in patient_facing


# --- specific scenario intents ----------------------------------------------

def test_the_refill_patient_starts_incomplete_and_withholds_details():
    refill = SUBMISSION_SCENARIOS["refill"]

    assert "pharmacy" in refill.withheld_facts
    assert "prescriber" in refill.withheld_facts
    assert any("vague" in b.lower() for b in refill.behaviors)


def test_the_refill_patient_invents_no_medical_detail():
    """It may only state what the scenario gave it."""
    refill = SUBMISSION_SCENARIOS["refill"]
    instructions = flat(refill.to_instructions())

    for invented in ("mg", "milligram", "tablet", "dosage", "lisinopril", "twice daily"):
        assert invented not in instructions


def test_the_interruption_patient_is_told_to_cut_in():
    interruption = SUBMISSION_SCENARIOS["interruption"]
    instructions = flat(interruption.to_instructions())

    assert "cut in" in instructions
    assert "14th" in instructions and "15th" in instructions


def test_the_conflicting_info_patient_is_not_told_who_is_right():
    """The whole point: the patient must not know the true hours."""
    conflict = SUBMISSION_SCENARIOS["conflicting-info"]
    instructions = flat(conflict.to_instructions())

    assert "you are not certain" in instructions
    assert "without insisting you are right" in instructions
    for giveaway in ("actually closed", "in fact they close", "the truth is"):
        assert giveaway not in instructions


def test_the_ambiguous_scenario_starts_genuinely_vague():
    ambiguous = SUBMISSION_SCENARIOS["ambiguous-scheduling"]
    assert "sometime after work next week" in flat(ambiguous.to_instructions())


def test_the_edge_case_is_administrative_not_clinical():
    edge = SUBMISSION_SCENARIOS["edge-case"]
    instructions = flat(edge.to_instructions())

    assert "your father" in instructions
    for clinical in ("diagnosis", "symptom", "emergency", "pain", "bleeding"):
        assert clinical not in instructions


def test_the_insurance_patient_does_not_assume_acceptance():
    """The patient asks whether the plan is taken; it must not be told the answer.

    Note the prompt legitimately contains the phrase "is accepted here" -- that
    is the question being asked. What must be absent is any statement of the
    answer.
    """
    insurance = SUBMISSION_SCENARIOS["insurance"]
    instructions = flat(insurance.to_instructions())

    assert "blue shield ppo" in instructions
    for stated_answer in (
        "they accept your plan",
        "they do take it",
        "your plan is accepted",
        "they are in network",
        "they do not accept",
    ):
        assert stated_answer not in instructions


# --- listing and construction -----------------------------------------------

def test_listing_command_renders_all_scenarios(capsys):
    import run

    assert run.cmd_list() == 0
    output = capsys.readouterr().out

    for sid in EXPECTED_IDS:
        assert sid in output
    assert "SUBMISSION SCENARIOS (10)" in output
    assert "smoke" in output


def test_unknown_scenario_reports_the_available_ones():
    with pytest.raises(KeyError) as exc:
        scenarios.get("no-such-scenario")
    assert "appointment-new" in str(exc.value)


def test_scenario_construction_makes_no_network_call(monkeypatch):
    import socket

    def forbidden(*args, **kwargs):
        raise AssertionError("scenario construction attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)

    import importlib

    importlib.reload(scenarios)
    assert len(scenarios.SUBMISSION_SCENARIOS) == 10


@SUBMISSION
def test_every_scenario_renders_without_error(scenario_id):
    instructions = SUBMISSION_SCENARIOS[scenario_id].to_instructions()

    assert "{" not in instructions, "an unfilled template placeholder survived"
    assert len(instructions.split()) > 300
