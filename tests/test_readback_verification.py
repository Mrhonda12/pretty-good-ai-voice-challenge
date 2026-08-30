"""Readback verification.

On the first valid submission call the clinic agent read the caller's number
back as "805-550117" -- a digit short of "805-555-0117" -- and our patient
replied that it was correct.

Root cause: the prompt only ever described the patient reading back what the
*agent* said. Nothing covered the reverse direction, the agent repeating the
patient's own details, and two nearby rules actively pushed toward agreement:
"do not confirm something you were not actually told" trains against asserting,
and "repeated back to you" appeared as a *stop condition*, framing a readback
as a cue to wrap up.

Behaviour is ultimately a live-call property. What is testable offline is that
the instruction covering each failure mode is present, unambiguous, and reaches
every scenario.
"""

import re

import pytest

from src.models import Persona, Scenario, instruction_leakage
from src.scenarios import ALL_SCENARIOS, SUBMISSION_SCENARIOS

WITH_NUMBER = [
    sid for sid, s in SUBMISSION_SCENARIOS.items() if s.persona.callback_number
]


def flat(text: str) -> str:
    return " ".join(text.lower().split())


def readback_section(scenario: Scenario) -> str:
    text = scenario.to_instructions()
    start = text.index("WHEN THEY READ YOUR OWN DETAILS BACK TO YOU")
    return flat(text[start : text.index("BEFORE YOU HANG UP")])


# --- the section exists and reaches every scenario --------------------------

@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_every_scenario_gets_the_readback_rule(scenario_id):
    assert "WHEN THEY READ YOUR OWN DETAILS BACK TO YOU" in (
        ALL_SCENARIOS[scenario_id].to_instructions()
    )


@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_the_rule_distinguishes_the_two_directions(scenario_id):
    """It must be clear this is about facts the PATIENT owns, not clinic facts."""
    section = readback_section(ALL_SCENARIOS[scenario_id])

    assert "things *you* told them" in section
    assert "you know these values" in section


# --- critical facts ---------------------------------------------------------

@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_critical_facts_cover_name_dob_and_number(scenario_id):
    scenario = SUBMISSION_SCENARIOS[scenario_id]
    facts = scenario.critical_facts

    # The name entry now carries the surname spelling alongside it, because a
    # spoken surname is the hardest critical fact to verify by ear.
    assert scenario.persona.name in facts["your name"]
    assert scenario.persona.spelled_surname in facts["your name"]
    if scenario.persona.date_of_birth:
        assert facts["your date of birth"] == scenario.persona.date_of_birth
    if scenario.persona.callback_number:
        assert facts["your phone number"] == scenario.persona.callback_number


@pytest.mark.parametrize("scenario_id", WITH_NUMBER)
def test_the_exact_number_is_listed_as_must_match(scenario_id):
    scenario = SUBMISSION_SCENARIOS[scenario_id]
    section = readback_section(scenario)

    assert scenario.persona.callback_number.lower() in section
    assert "must match exactly" in section


def test_critical_facts_degrade_when_the_persona_has_none():
    """The smoke persona has no DOB or number; the rule must still render."""
    smoke = ALL_SCENARIOS["smoke"]

    assert list(smoke.critical_facts) == ["your name"]
    assert "must match exactly" in readback_section(smoke)


def test_the_agreed_appointment_is_treated_as_critical_too():
    """Date and time are settled during the call, not known in advance."""
    section = readback_section(SUBMISSION_SCENARIOS["appointment-new"])
    assert "the day and time you agreed during this call" in section


# --- the specific failure modes ---------------------------------------------

@pytest.mark.parametrize("scenario_id", WITH_NUMBER)
def test_a_dropped_digit_must_be_corrected(scenario_id):
    """The exact live failure: 805-555-0117 heard back as 805-550117."""
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert "missing digit" in section
    assert "every digit must match" in section


@pytest.mark.parametrize("scenario_id", WITH_NUMBER)
def test_a_substituted_digit_must_be_corrected(scenario_id):
    assert "changed digit" in readback_section(SUBMISSION_SCENARIOS[scenario_id])


@pytest.mark.parametrize("scenario_id", WITH_NUMBER)
def test_reordered_digits_must_be_corrected(scenario_id):
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert "in the right order" in section
    assert "two digits swapped" in section


@pytest.mark.parametrize("scenario_id", WITH_NUMBER)
def test_a_close_sounding_number_is_still_wrong(scenario_id):
    """'Close enough' is the instinct that produced the bug."""
    assert "even if it sounds close" in readback_section(SUBMISSION_SCENARIOS[scenario_id])


@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_a_wrong_date_or_time_must_be_corrected(scenario_id):
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert "the wrong day" in section
    assert "the wrong hour" in section
    assert "the wrong half of the day" in section


@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_affirming_a_wrong_value_is_explicitly_forbidden(scenario_id):
    """The patient said the wrong readback was correct. Name the words."""
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert 'do not say "yes"' in section
    for banned in ("that's right", "correct", "perfect"):
        assert banned in section, f"{banned!r} is not listed as forbidden"


@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_the_correct_value_must_be_repeated_after_a_correction(scenario_id):
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert "give the correct value again" in section
    assert "repeat back just that one detail" in section


@pytest.mark.parametrize("scenario_id", WITH_NUMBER)
def test_the_number_may_be_repeated_in_natural_groups(scenario_id):
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert "natural groups" in section
    assert "area code" in section


# --- an accurate readback stays natural -------------------------------------

@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_a_correct_readback_may_simply_be_confirmed(scenario_id):
    """The fix must not turn the patient into a pedant on every turn."""
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert "if it matches, confirm it naturally and carry on" in section


@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_the_conversational_style_survives(scenario_id):
    instructions = flat(SUBMISSION_SCENARIOS[scenario_id].to_instructions())

    assert "speak the way people actually talk on the phone" in instructions
    assert "never deliver a paragraph" in instructions
    assert "let the other person finish" in instructions
    assert "you are not an assistant" in instructions


@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_the_patient_is_not_told_to_be_hostile(scenario_id):
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    for hostile in ("rude", "angry", "demand", "refuse to", "insist repeatedly"):
        assert hostile not in section


# --- the stop conditions no longer reward accepting a readback --------------

def test_no_stop_condition_treats_a_bare_readback_as_done():
    """'repeated back to you' as a finish line made agreeing attractive."""
    for scenario in SUBMISSION_SCENARIOS.values():
        for condition in scenario.stop_conditions:
            lowered = condition.lower()
            if "read" in lowered or "repeated back" in lowered:
                assert "match" in lowered, (
                    f"{scenario.id} stop condition accepts a readback without "
                    f"requiring it to match: {condition!r}"
                )


# --- safety properties are unchanged ----------------------------------------

@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_the_readback_rule_leaks_no_evaluation_data(scenario_id):
    assert instruction_leakage(ALL_SCENARIOS[scenario_id]) == []


@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_the_patient_is_still_not_omniscient_about_the_clinic(scenario_id):
    instructions = flat(ALL_SCENARIOS[scenario_id].to_instructions())

    assert "you do not know the answer to your own question" in instructions
    assert "unless they said it out loud to you" in instructions


def test_the_template_hardcodes_no_phone_number():
    """A concrete example number would leak one persona's details everywhere."""
    from src import models

    digits = re.findall(r"\d{3,}", models._PATIENT_TEMPLATE)
    assert digits == [], f"template contains literal digit runs: {digits}"


def test_a_persona_without_details_does_not_render_empty_bullets():
    bare = Scenario(
        id="bare",
        title="bare",
        category="test",
        persona=Persona(name="Sam Lee"),
        goal="Ask a simple question about something.",
        stop_conditions=["You have an answer."],
    )
    section = readback_section(bare)

    assert "your name: sam lee" in section
    assert "your phone number" not in section
    assert "  - :" not in section
