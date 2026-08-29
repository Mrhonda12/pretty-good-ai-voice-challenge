"""Oracle-leak regression tests.

On live call #3 the synthetic patient announced "you're closed on Saturdays"
sixteen seconds before the agent said any such thing. The prompt had handed it
``desired_outcome`` -- "You have a specific Saturday closing time, or a clear
'we're closed Saturdays'" -- immediately followed by "read the outcome back to
confirm it". It complied.

A patient that knows the answer tests nothing. These tests keep evaluation-only
fields out of the model's instructions.
"""

import pytest

from src.models import Persona, Scenario, instruction_leakage
from src.scenarios import ALL_SCENARIOS, RESCHEDULE, SMOKE_TEST


def flat(text: str) -> str:
    """Lowercased, single-spaced -- the template hard-wraps its lines."""
    return " ".join(text.lower().split())


def build_scenario(**overrides) -> Scenario:
    base = dict(
        id="probe",
        title="probe",
        category="test",
        persona=Persona(name="Sam Lee"),
        goal="Find out when the office closes on Saturday.",
        behaviors=["Ask the question early."],
        stop_conditions=["You have an answer."],
    )
    base.update(overrides)
    return Scenario(**base)


# --- the exact failure from call #3 -----------------------------------------

def test_the_call_three_answer_phrase_is_gone_from_the_smoke_prompt():
    instructions = flat(SMOKE_TEST.to_instructions())

    assert "closed saturdays" not in instructions
    assert "we're closed" not in instructions
    assert "closing time" not in instructions


def test_the_read_the_outcome_back_instruction_is_gone():
    """Paired with an answer key, this is what turned a hint into an assertion."""
    assert "read the outcome back" not in SMOKE_TEST.to_instructions().lower()


def test_desired_outcome_never_reaches_the_model():
    assert SMOKE_TEST.desired_outcome, "the field should still exist for the grader"
    assert SMOKE_TEST.desired_outcome not in SMOKE_TEST.to_instructions()


def test_edge_case_probe_never_reaches_the_model():
    """A grading note ('whether the agent states weekend hours consistently')
    is tester framing, not something a patient would know."""
    assert SMOKE_TEST.edge_case_probe
    assert SMOKE_TEST.edge_case_probe not in SMOKE_TEST.to_instructions()


def test_success_criteria_never_reach_the_model():
    instructions = SMOKE_TEST.to_instructions()
    for criterion in SMOKE_TEST.success_criteria:
        assert criterion not in instructions


# --- the general rule, across every scenario --------------------------------

@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_no_scenario_leaks_evaluation_fields_into_its_prompt(scenario_id):
    leaks = instruction_leakage(ALL_SCENARIOS[scenario_id])
    assert leaks == [], f"{scenario_id} leaks the answer key: {leaks}"


@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_every_scenario_still_states_its_goal(scenario_id):
    """Removing the answer key must not remove the question."""
    scenario = ALL_SCENARIOS[scenario_id]
    assert scenario.goal in scenario.to_instructions()


# --- the detector itself must work ------------------------------------------

def test_the_detector_catches_a_reintroduced_answer_key():
    """Simulates someone piping desired_outcome back into a patient field."""
    answer = "the office is closed on Saturdays with no closing time"
    leaky = build_scenario(desired_outcome=answer, behaviors=[f"Confirm that {answer}."])

    leaks = instruction_leakage(leaky)
    assert leaks, "detector failed to notice a verbatim answer-key leak"
    assert any("desired_outcome" in leak for leak in leaks)


def test_the_detector_catches_a_leaked_success_criterion():
    criterion = "agent gave a specific plausible answer about Saturday hours"
    leaky = build_scenario(success_criteria=[criterion], behaviors=[criterion])

    assert any("success_criteria" in leak for leak in instruction_leakage(leaky))


def test_the_detector_catches_a_leaked_edge_case_probe():
    probe = "whether the agent states weekend hours confidently and consistently"
    leaky = build_scenario(edge_case_probe=probe, fallback_behavior=[probe])

    assert any("edge_case_probe" in leak for leak in instruction_leakage(leaky))


def test_the_detector_does_not_fire_on_ordinary_shared_vocabulary():
    """'Saturday' appearing in both the goal and the answer key is not a leak."""
    clean = build_scenario(
        goal="Find out what time the office closes on Saturday.",
        desired_outcome="A specific Saturday closing time was given.",
    )
    assert instruction_leakage(clean) == []


def test_the_detector_handles_empty_evaluation_fields():
    assert instruction_leakage(build_scenario(desired_outcome="", success_criteria=[])) == []


# --- the replacement guidance is actually present ---------------------------

def test_the_prompt_tells_the_patient_it_does_not_know_the_answer():
    instructions = flat(SMOKE_TEST.to_instructions())

    assert "you do not know the answer to your own question" in instructions
    assert "only the person on the other end of this call can tell you" in instructions


def test_the_prompt_forbids_confirming_unstated_facts():
    instructions = flat(SMOKE_TEST.to_instructions())

    assert "unless they said it out loud to you" in instructions
    assert "do not \"confirm\"" in instructions or "do not guess" in instructions


def test_the_prompt_requires_re_asking_when_the_agent_dodges():
    """Required behaviour: rephrase and ask again rather than inventing."""
    instructions = flat(SMOKE_TEST.to_instructions())

    assert "ask yours again in different words" in instructions
    assert "still have not got an answer" in instructions


def test_the_prompt_still_asks_for_a_read_back_of_what_was_heard():
    instructions = flat(SMOKE_TEST.to_instructions())

    assert "read back what they actually told you" in instructions
    assert "if they never told you, say so instead of inventing it" in instructions


def test_normal_conversational_behaviour_is_preserved():
    """The persona, turn-taking, and push-back rules must survive the fix."""
    instructions = SMOKE_TEST.to_instructions()

    assert SMOKE_TEST.persona.name in instructions
    assert "TURN-TAKING" in instructions
    assert "Let the other person finish" in instructions
    assert "push back naturally" in instructions
    assert "You are NOT an assistant" in instructions


# --- the grader keeps its view ----------------------------------------------

def test_evaluation_only_text_still_exposes_the_answer_key_to_the_grader():
    text = SMOKE_TEST.evaluation_only_text()

    assert SMOKE_TEST.desired_outcome in text
    assert SMOKE_TEST.edge_case_probe in text
    for criterion in SMOKE_TEST.success_criteria:
        assert criterion in text


def test_the_reschedule_patient_still_asks_about_the_old_appointment():
    """The probe moved from a grading note to a patient action -- the patient
    asks what happened to Tuesday, without knowing what the answer should be."""
    instructions = flat(RESCHEDULE.to_instructions())

    assert "ask what happened to your original tuesday slot" in instructions
    # The patient asks the question; it does not know the right answer.
    assert "explicitly released" not in instructions  # that phrasing is the grader's
    assert "double-booking" not in instructions       # that is a bug hypothesis
