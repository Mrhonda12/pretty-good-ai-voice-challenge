"""The interruption scenario's correction must not depend on the target.

Live failure: Nadia opened by asking for the 14th, the target went straight
into identity verification, and the correction from the 14th to the 15th never
happened at all. Neither did the later-time preference. The call was paid for
and produced nothing.

Root cause: every behaviour carrying the scenario's point was conditioned on
what the *target* did --

    "As soon as THEY START REPEATING THE 14TH BACK, cut in and correct it"
    "NEAR THE END, cut in once more to add that late morning suits you"

so a target that never echoed the date, and never let the call reach an end,
removed the scenario's entire reason for existing. There was no unconditional
path to the goal.

The fix ties the correction to the patient's own turn instead. These tests pin
that the trigger cannot be taken away by the other side.
"""

import pytest

from src.models import instruction_leakage
from src.scenarios import SUBMISSION_SCENARIOS

INTERRUPTION = SUBMISSION_SCENARIOS["interruption"]

# Budgets and behaviour of the other nine must not move.
OTHER_SCENARIOS = {
    sid: s for sid, s in SUBMISSION_SCENARIOS.items() if sid != "interruption"
}
EXPECTED_OTHER_BUDGETS = {
    "appointment-new": 180,
    "appointment-reschedule": 180,
    "appointment-cancel": 150,
    "refill": 180,
    "insurance": 180,
    "hours-location": 180,
    "ambiguous-scheduling": 200,
    "conflicting-info": 200,
    "edge-case": 210,
}


def flat(text: str) -> str:
    return " ".join(text.lower().split())


def behaviours() -> str:
    return flat(" ".join(INTERRUPTION.behaviors))


def recovery() -> str:
    return flat(" ".join(INTERRUPTION.recovery_behavior))


def fallback() -> str:
    return flat(" ".join(INTERRUPTION.fallback_behavior))


# --- the correction is required early and unconditionally -------------------

def test_the_patient_still_opens_with_the_fourteenth():
    assert "asking for an appointment on the 14th" in behaviours()


def test_the_correction_happens_on_the_patients_own_next_turn():
    """Turn-driven, not event-driven. This is the whole fix."""
    text = behaviours()

    assert "in your very next turn" in text
    assert "correct yourself from the 14th to the 15th" in text


def test_the_correction_is_explicitly_unconditional():
    assert "no matter what they said in between" in behaviours()


def test_no_behaviour_gates_the_correction_on_the_target_echoing_the_date():
    """The old trigger was "as soon as they start repeating the 14th back"."""
    text = behaviours()

    assert "as soon as they start repeating" not in text
    assert "near the end, cut in once more" not in text


def test_the_correction_is_not_deferred_to_the_end_of_the_call():
    """"Near the end" never arrived once identity checks took over."""
    assert "near the end" not in behaviours()


# --- identity diversion cannot eliminate the correction ---------------------

def test_identity_questions_are_answered_without_losing_the_correction():
    """The exact live path: they ask for name/DOB/phone before any date echo."""
    text = behaviours()

    assert "name, date of birth or phone number" in text
    assert "add the correction in the same breath" in text


def test_the_worked_example_shows_the_correction_shape():
    assert "i said the 14th, i meant the 15th" in behaviours()


def test_identity_questions_are_not_allowed_to_consume_the_call():
    assert "if identity questions take over the call" in recovery()
    assert "return to the date straight away" in recovery()


def test_the_patient_does_not_settle_anything_before_the_fifteenth_lands():
    assert "say the 15th back to you before you settle anything else" in behaviours()


# --- the later-time preference survives -------------------------------------

def test_the_later_time_preference_is_still_required():
    text = behaviours()

    assert "late morning time would suit you best" in text
    assert INTERRUPTION.known_facts["preferred time"] == "late morning"


def test_the_time_preference_follows_the_corrected_date():
    """It is sequenced after the 15th lands, not parked at the end of the call."""
    text = behaviours()
    assert text.index("once they have the 15th") > text.index("in your very next turn")


# --- a wrong-date readback must be corrected --------------------------------

def test_repeating_the_old_date_must_be_put_right():
    assert "if they do repeat the 14th at any point" in behaviours()
    assert "cut in mid-sentence and put them right" in behaviours()


def test_a_persistent_wrong_date_is_corrected_again():
    assert "if they keep saying the 14th" in recovery()


def test_the_wrong_date_is_never_affirmed():
    """Inherited from the shared readback rule; must still reach this scenario."""
    instructions = flat(INTERRUPTION.to_instructions())

    assert 'do not say "yes"' in instructions
    assert "the wrong day" in instructions
    assert "never say the wrong version is correct" in instructions


def test_an_unacknowledged_correction_has_a_bounded_exit():
    """Requirement: no unbounded loop."""
    text = behaviours()

    assert "if they still have not after a couple of tries" in text
    assert "say it plainly once more and carry on" in text
    assert "two attempts is the limit" in flat(INTERRUPTION.to_instructions())


def test_the_patient_asks_outright_if_the_date_never_lands():
    assert "which date they have written down" in fallback()


# --- the patient invents nothing --------------------------------------------

def test_no_clinic_availability_is_asserted():
    instructions = flat(INTERRUPTION.to_instructions())

    assert "you do not know the answer to your own question" in instructions
    assert "unless they said it out loud to you" in instructions
    for invented in ("we have a slot", "they are open at", "is available at"):
        assert invented not in instructions


def test_the_evaluation_fields_still_do_not_leak():
    assert instruction_leakage(INTERRUPTION) == []
    assert INTERRUPTION.desired_outcome not in INTERRUPTION.to_instructions()
    assert INTERRUPTION.edge_case_probe not in INTERRUPTION.to_instructions()


def test_the_patient_facts_are_unchanged():
    person = INTERRUPTION.persona

    assert person.name == "Nadia Farouk"
    assert person.date_of_birth == "April 3, 1994"
    assert person.callback_number == "(805) 555-0159"
    assert INTERRUPTION.known_facts["the date you actually want"] == "the 15th"


# --- budget and blast radius -------------------------------------------------

def test_the_interruption_budget_is_unchanged():
    """The fix is sequencing, not more time."""
    assert INTERRUPTION.max_seconds == 200


@pytest.mark.parametrize("scenario_id", sorted(EXPECTED_OTHER_BUDGETS))
def test_no_other_scenario_budget_moved(scenario_id):
    assert SUBMISSION_SCENARIOS[scenario_id].max_seconds == (
        EXPECTED_OTHER_BUDGETS[scenario_id]
    )


@pytest.mark.parametrize("scenario_id", sorted(EXPECTED_OTHER_BUDGETS))
def test_no_other_scenario_mentions_the_interruption_dates(scenario_id):
    """Blast-radius check: this edit must not have touched a neighbour."""
    text = flat(" ".join(SUBMISSION_SCENARIOS[scenario_id].behaviors))

    assert "the 14th" not in text
    assert "the 15th" not in text


def test_the_submission_set_is_still_ten():
    assert len(SUBMISSION_SCENARIOS) == 10
