"""Tests for the outbound-call allowlist.

If these pass, the program provably cannot dial anything but the assessment
line -- because every dial path goes through ``assert_call_allowed``.
"""

import pytest

from src.safety import (
    ASSESSMENT_NUMBER,
    CallBudget,
    CallBudgetExceeded,
    DestinationNotAllowed,
    assert_call_allowed,
    is_allowed,
    normalize_e164,
)


# --- Formats a human might plausibly write for the assessment number --------

@pytest.mark.parametrize(
    "raw",
    [
        "+18054398008",
        "18054398008",
        "8054398008",
        "805-439-8008",
        "(805) 439-8008",
        "+1 805 439 8008",
        "  +1 (805) 439-8008  ",
        "1-805-439-8008",
        "805.439.8008",
    ],
)
def test_accepts_every_spelling_of_the_assessment_number(raw):
    assert assert_call_allowed(raw) == ASSESSMENT_NUMBER
    assert is_allowed(raw)


# --- Everything else must be refused ---------------------------------------

@pytest.mark.parametrize(
    "raw",
    [
        "+18054398009",        # last digit off by one
        "+18054398080",        # transposed digits
        "+18054390088",        # near-miss
        "+15558675309",        # unrelated US number
        "+448054398008",       # UK country code, same trailing digits
        "+448054398",          # nonsense
        "911",
        "+1800NOTREAL",
        "18054398008123",      # extension smuggled on the end
        "008054398008",        # leading zeros
        "+8054398008",         # explicit '+' but missing the country code
        "",
        "   ",
        "not a phone number",
        "805439800",           # 9 digits
    ],
)
def test_rejects_everything_that_is_not_the_assessment_number(raw):
    assert not is_allowed(raw)
    with pytest.raises(DestinationNotAllowed):
        assert_call_allowed(raw)


@pytest.mark.parametrize("raw", [None, 18054398008, ["+18054398008"], object()])
def test_rejects_non_string_input(raw):
    assert not is_allowed(raw)
    with pytest.raises(DestinationNotAllowed):
        assert_call_allowed(raw)


def test_plus_prefix_is_never_reinterpreted_as_us():
    """'+' means the caller stated a full international number. We must not
    strip a foreign country code and 'helpfully' land on the US number."""
    with pytest.raises(ValueError):
        normalize_e164("+448054398008")


def test_allowlist_contains_exactly_one_number():
    from src.safety import ALLOWED_DESTINATIONS

    assert ALLOWED_DESTINATIONS == frozenset({"+18054398008"})


# --- Call budget ------------------------------------------------------------

def test_budget_allows_up_to_the_cap():
    budget = CallBudget(max_calls=2, max_call_seconds=180)
    assert budget.reserve() == 1
    assert budget.reserve() == 2
    assert budget.remaining == 0


def test_budget_blocks_the_call_after_the_cap():
    budget = CallBudget(max_calls=1, max_call_seconds=180)
    budget.reserve()
    with pytest.raises(CallBudgetExceeded):
        budget.reserve()
    assert budget.placed == 1
