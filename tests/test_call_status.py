"""Twilio call-status polling.

Both real smoke calls were marked Completed by Twilio while the CLI reported
"Call did not report completion in time". These tests pin the lifecycle
handling that replaces the in-process event we were wrongly waiting on.

No test here makes a Twilio request: the fetcher is injected.
"""

import pytest

from src import call_status
from src.call_status import CallOutcome, describe, is_pending, is_terminal, poll_until_terminal


def scripted_fetcher(statuses, duration=57.0):
    """Returns each status in turn, then repeats the last one."""
    calls = {"n": 0}

    async def fetch(call_sid):
        index = min(calls["n"], len(statuses) - 1)
        calls["n"] += 1
        status = statuses[index]
        return status, (duration if status == "completed" else None)

    fetch.call_count = lambda: calls["n"]
    return fetch


async def no_sleep(_seconds):
    return None


# --- lifecycle classification ------------------------------------------------

@pytest.mark.parametrize("status", ["queued", "initiated", "ringing", "in-progress"])
def test_in_flight_statuses_are_pending(status):
    assert is_pending(status)
    assert not is_terminal(status)


@pytest.mark.parametrize(
    "status", ["completed", "busy", "failed", "no-answer", "canceled"]
)
def test_end_state_statuses_are_terminal(status):
    assert is_terminal(status)
    assert not is_pending(status)


def test_unknown_status_is_neither():
    assert not is_terminal("banana")
    assert not is_pending("banana")


def test_status_matching_is_case_insensitive():
    assert is_terminal("COMPLETED")
    assert is_pending("In-Progress")


# --- the full happy path -----------------------------------------------------

async def test_polls_through_the_whole_lifecycle_to_completed():
    """queued -> ringing -> in-progress -> completed, the case that timed out."""
    fetch = scripted_fetcher(["queued", "ringing", "in-progress", "completed"])

    outcome = await poll_until_terminal("CA1", fetch, interval=0, sleep=no_sleep)

    assert outcome.status == "completed"
    assert outcome.answered
    assert outcome.duration_seconds == 57.0
    assert outcome.polls == 4
    assert not outcome.timed_out


async def test_recognises_completed_on_the_very_first_poll():
    outcome = await poll_until_terminal(
        "CA1", scripted_fetcher(["completed"]), interval=0, sleep=no_sleep
    )
    assert outcome.answered
    assert outcome.polls == 1


async def test_statuses_are_reported_to_the_callback():
    seen = []
    await poll_until_terminal(
        "CA1",
        scripted_fetcher(["queued", "in-progress", "completed"]),
        interval=0,
        sleep=no_sleep,
        on_status=seen.append,
    )
    assert seen == ["queued", "in-progress", "completed"]


# --- unhappy terminal states -------------------------------------------------

@pytest.mark.parametrize("status", ["busy", "failed", "no-answer", "canceled"])
async def test_unanswered_terminal_states_stop_polling_and_report_not_answered(status):
    outcome = await poll_until_terminal(
        "CA1", scripted_fetcher(["queued", status]), interval=0, sleep=no_sleep
    )

    assert outcome.status == status
    assert not outcome.answered
    assert not outcome.timed_out
    assert outcome.polls == 2


async def test_a_call_that_never_leaves_ringing_times_out():
    ticks = {"t": 0.0}

    def clock():
        ticks["t"] += 10.0
        return ticks["t"]

    outcome = await poll_until_terminal(
        "CA1",
        scripted_fetcher(["ringing"]),
        interval=0,
        timeout=30.0,
        sleep=no_sleep,
        monotonic=clock,
    )

    assert outcome.timed_out
    assert outcome.status == "ringing"


# --- resilience --------------------------------------------------------------

async def test_a_transient_fetch_error_does_not_end_the_call():
    """A flaky API read must not be reported as a failed call."""
    attempts = {"n": 0}

    async def flaky(call_sid):
        attempts["n"] += 1
        if attempts["n"] in (1, 2):
            raise RuntimeError("connection reset")
        return "completed", 42.0

    outcome = await poll_until_terminal("CA1", flaky, interval=0, sleep=no_sleep)

    assert outcome.answered
    assert outcome.polls == 3


async def test_persistent_fetch_errors_eventually_give_up():
    async def always_fails(call_sid):
        raise RuntimeError("network down")

    outcome = await poll_until_terminal("CA1", always_fails, interval=0, sleep=no_sleep)

    assert outcome.timed_out
    assert outcome.status == "unknown"


# --- reporting ---------------------------------------------------------------

def test_describe_reads_naturally_for_each_outcome():
    assert "completed" in describe(CallOutcome("completed", 57.0, 4))
    assert "57s" in describe(CallOutcome("completed", 57.0, 4))
    assert "did not connect" in describe(CallOutcome("busy", None, 2))
    assert "gave up" in describe(CallOutcome("ringing", None, 9, timed_out=True))


def test_completed_with_no_duration_still_describes_cleanly():
    assert "completed" in describe(CallOutcome("completed", None, 1))


# --- the real fetcher's boundary ---------------------------------------------

def test_the_real_fetcher_only_reads_never_creates():
    """It must call calls(sid).fetch(), never calls.create()."""
    import inspect

    source = inspect.getsource(call_status)
    assert ".fetch()" in source
    assert "calls.create" not in source


def test_status_module_holds_no_copy_of_the_allowlist():
    import inspect

    assert "8054398008" not in inspect.getsource(call_status)
