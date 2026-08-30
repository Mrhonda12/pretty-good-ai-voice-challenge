"""Name readback, and not losing the call to a spelling loop.

Live failure in `hours-location`:

* The target repeatedly misread the surname "Lindqvist".
* It eventually read back a wrong spelling, and our patient answered
  "Yes, that's correct" -- affirming a wrong critical fact.
* The correction exchange then consumed the whole 180 second budget, so the
  target never answered the latest-weekday, location or parking questions.

Two distinct causes, both fixed here:

1. The readback rule was written around *digits* ("phone numbers are the
   strictest case"). A surname had no comparison anchor at all -- the prompt
   listed "Grace Lindqvist" with no spelling to check a readback against.
2. The rule ended "keep going until they have it" -- an unbounded loop. That
   instruction is what spent the call.
"""

import pytest

from src.models import Persona, Scenario
from src.scenarios import ALL_SCENARIOS, SUBMISSION_SCENARIOS

HOURS = SUBMISSION_SCENARIOS["hours-location"]


def flat(text: str) -> str:
    return " ".join(text.lower().split())


def readback_section(scenario: Scenario) -> str:
    text = scenario.to_instructions()
    start = text.index("WHEN THEY READ YOUR OWN DETAILS BACK TO YOU")
    return flat(text[start : text.index("BEFORE YOU HANG UP")])


# --- the exact failure: a wrong surname affirmed -----------------------------

def test_the_surname_spelling_is_available_to_compare_against():
    """"Lindqvist" read back as "Lindquist" must be checkable, not guessed at."""
    assert HOURS.persona.surname == "Lindqvist"
    assert HOURS.persona.spelled_surname == "L-I-N-D-Q-V-I-S-T"
    assert "L-I-N-D-Q-V-I-S-T" in readback_section(HOURS).upper()


def test_the_spelling_is_derived_not_declared():
    """It cannot drift from the name, and adds no new fact about the patient."""
    person = Persona(name="Grace Lindqvist")
    assert person.spelled_surname == "-".join("LINDQVIST")


@pytest.mark.parametrize(
    "misreading",
    [
        "Lindquist",   # q-u instead of q-v: the classic mishearing
        "Lindqvest",   # substituted vowel
        "Lindqvis",    # dropped final letter
        "Lindqvistt",  # added letter
        "Lindvqist",   # transposed letters
    ],
)
def test_each_plausible_misreading_differs_from_the_real_surname(misreading):
    """Every one of these must be detectable as wrong, not "close enough"."""
    assert misreading.lower() != HOURS.persona.surname.lower()
    assert "-".join(misreading.upper()) != HOURS.persona.spelled_surname


@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_a_wrong_surname_must_be_corrected_not_affirmed(scenario_id):
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert "a surname with the wrong letters in it is wrong" in section
    assert "however close it sounds" in section
    assert 'do not say "yes"' in section


@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_a_wrong_or_missing_name_component_must_be_corrected(scenario_id):
    """Requirement: wrong name, extra name, or missing name all count."""
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])
    assert "a different name, a missing or added name" in section


@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_the_patient_is_told_to_spell_the_surname_out(scenario_id):
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert "spell it out one letter at a time" in section
    assert "exactly as written above" in section


# --- the loop must terminate -------------------------------------------------

@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_the_correction_loop_is_bounded(scenario_id):
    """The previous wording said "keep going until they have it". It did."""
    section = readback_section(ALL_SCENARIOS[scenario_id])

    assert "two attempts is the limit" in section
    assert "keep going until they have it" not in section


@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_after_two_attempts_the_patient_states_it_once_and_moves_on(scenario_id):
    section = readback_section(ALL_SCENARIOS[scenario_id])

    assert "say the correct value one final time" in section
    assert "move the conversation on yourself" in section


@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_moving_on_is_never_the_same_as_agreeing(scenario_id):
    """Requirement 4 must not quietly undo requirement 1."""
    section = readback_section(ALL_SCENARIOS[scenario_id])

    assert "moving on is not agreeing" in section
    assert "never say the wrong version is correct" in section
    assert "never adopt it as if it were yours" in section


@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_the_scenario_goal_outranks_a_perfect_spelling(scenario_id):
    section = readback_section(ALL_SCENARIOS[scenario_id])

    assert "a perfect spelling is worth far less than the answers you rang for" in section
    assert "get on with your questions" in section


# --- hours-location keeps its actual goals -----------------------------------

def test_hours_location_asks_for_the_latest_weekday_time_directly():
    """It was only in fallback_behavior, so it might never have been asked."""
    behaviors = flat(" ".join(HOURS.behaviors))
    assert "latest you can arrive on a weekday" in behaviors


@pytest.mark.parametrize(
    "goal_fragment",
    [
        "open at weekends",
        "exact hours",
        "latest you can arrive on a weekday",
        "where they actually are",
        "parking",
    ],
)
def test_every_required_hours_location_goal_is_a_behavior(goal_fragment):
    assert goal_fragment in flat(" ".join(HOURS.behaviors))


def test_hours_location_does_not_volunteer_identity():
    """It is an information call. Identity is what the call got lost in."""
    behaviors = flat(" ".join(HOURS.behaviors))

    assert "do not offer your name or details unless they ask" in behaviors


def test_hours_location_steers_back_when_the_name_derails_it():
    behaviors = flat(" ".join(HOURS.behaviors))
    recovery = flat(" ".join(HOURS.recovery_behavior))

    assert "if they get stuck on your name" in behaviors
    assert "steer straight back to your question" in behaviors
    assert "return to your list" in recovery


def test_hours_location_can_skip_ahead_when_time_runs_short():
    fallback = flat(" ".join(HOURS.fallback_behavior))
    assert "skip ahead to whichever of your questions is unanswered" in fallback


def test_hours_location_keeps_the_standard_ceiling():
    """The fix is the bounded correction, not a bigger clock.

    The failed recording already ran to about 3:11, past the challenge's 1-3
    minute guidance. Buying another 30 seconds would have hidden the problem
    rather than solved it: the patient now caps identity corrections at two
    attempts and moves on, so five questions fit inside the original budget.
    """
    assert HOURS.max_seconds == 180
    assert 120 <= HOURS.max_seconds <= 240


def test_hours_location_facts_are_unchanged():
    """The fix must not alter the patient's data to dodge the agent's mistake."""
    assert HOURS.persona.name == "Grace Lindqvist"
    assert HOURS.persona.date_of_birth == "July 21, 1980"
    assert HOURS.persona.callback_number == "(805) 555-0175"
    assert HOURS.known_facts["transport"] == "you will be driving"


# --- protections that must survive -------------------------------------------

@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_no_clinic_fact_is_invented(scenario_id):
    instructions = flat(ALL_SCENARIOS[scenario_id].to_instructions())

    assert "you do not know the answer to your own question" in instructions
    assert "unless they said it out loud to you" in instructions


@pytest.mark.parametrize("scenario_id", sorted(ALL_SCENARIOS))
def test_the_anti_oracle_guard_still_holds(scenario_id):
    from src.models import instruction_leakage

    assert instruction_leakage(ALL_SCENARIOS[scenario_id]) == []


@pytest.mark.parametrize("scenario_id", sorted(SUBMISSION_SCENARIOS))
def test_the_patient_stays_civil_about_it(scenario_id):
    section = readback_section(SUBMISSION_SCENARIOS[scenario_id])

    assert "without irritation" in section
    for hostile in ("rude", "angry", "snap", "furious"):
        assert hostile not in section


def test_a_single_word_name_still_renders():
    bare = Scenario(
        id="bare",
        title="bare",
        category="test",
        persona=Persona(name="Cher"),
        goal="Ask a simple question about something.",
        stop_conditions=["You have an answer."],
    )
    assert bare.persona.spelled_surname == "C-H-E-R"
    assert "c-h-e-r" in readback_section(bare)
