"""Persistent live-call ledger.

The per-process ``CallBudget`` resets on every ``run.py`` launch, so it cannot
stop a second call placed by a second invocation. These tests pin the durable
guard that can.

Every test uses a temp directory and an injected clock -- no sleeping, no shared
state, no real ledger file touched.
"""

import json
import time

import pytest

from src import safety
from src.call_ledger import (
    LedgerEntry,
    LiveBudgetExceeded,
    LiveCallLedger,
    default_ledger,
    hash_destination,
)

T0 = 1_700_000_000.0  # fixed epoch so cooldown maths is readable


def build_ledger(tmp_path, *, now=T0, cooldown=120.0, max_calls=15, window=86400.0):
    clock = {"t": now}
    ledger = LiveCallLedger(
        path=tmp_path / "live_calls.json",
        cooldown_seconds=cooldown,
        max_calls=max_calls,
        window_seconds=window,
        clock=lambda: clock["t"],
    )
    return ledger, clock


# --- basic recording ---------------------------------------------------------

def test_a_fresh_ledger_permits_a_call(tmp_path):
    ledger, _ = build_ledger(tmp_path)
    ledger.check()  # must not raise
    assert ledger.entries() == []


def test_reserving_records_an_entry(tmp_path):
    ledger, _ = build_ledger(tmp_path)
    entry = ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke", call_sid="CA123")

    entries = ledger.entries()
    assert len(entries) == 1
    assert entries[0].scenario_id == "smoke"
    assert entries[0].call_sid == "CA123"
    assert entry.destination_hash == hash_destination(safety.ASSESSMENT_NUMBER)


def test_the_destination_is_never_stored_in_the_clear(tmp_path):
    """The ledger is a debugging artifact, not a place phone numbers pile up."""
    ledger, _ = build_ledger(tmp_path)
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke", call_sid="CA1")

    raw = (tmp_path / "live_calls.json").read_text(encoding="utf-8")
    assert "8054398008" not in raw
    assert "+1805" not in raw
    assert hash_destination(safety.ASSESSMENT_NUMBER) in raw


def test_hash_is_stable_and_not_reversible():
    first = hash_destination("+18054398008")
    assert first == hash_destination("+18054398008")
    assert first != hash_destination("+15558675309")
    assert "8054398008" not in first


def test_call_sid_can_be_backfilled(tmp_path):
    ledger, _ = build_ledger(tmp_path)
    entry = ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")
    assert entry.call_sid is None

    ledger.attach_call_sid(entry, "CA_backfilled")
    assert ledger.entries()[0].call_sid == "CA_backfilled"


# --- cooldown ----------------------------------------------------------------

def test_a_second_call_inside_the_cooldown_is_refused(tmp_path):
    ledger, clock = build_ledger(tmp_path, cooldown=120.0)
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")

    clock["t"] += 30
    with pytest.raises(LiveBudgetExceeded, match="cooldown"):
        ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")


def test_a_call_after_the_cooldown_is_permitted(tmp_path):
    ledger, clock = build_ledger(tmp_path, cooldown=120.0)
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")

    clock["t"] += 121
    ledger.reserve(safety.ASSESSMENT_NUMBER, "01-reschedule")
    assert len(ledger.entries()) == 2


def test_seconds_until_ready_counts_down(tmp_path):
    ledger, clock = build_ledger(tmp_path, cooldown=120.0)
    assert ledger.seconds_until_ready() == 0.0

    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")
    assert ledger.seconds_until_ready() == pytest.approx(120.0)

    clock["t"] += 90
    assert ledger.seconds_until_ready() == pytest.approx(30.0)

    clock["t"] += 60
    assert ledger.seconds_until_ready() == 0.0


def test_a_refused_call_is_not_recorded(tmp_path):
    """A blocked attempt must not extend the cooldown or consume the cap."""
    ledger, clock = build_ledger(tmp_path, cooldown=120.0)
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")

    clock["t"] += 10
    with pytest.raises(LiveBudgetExceeded):
        ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")

    assert len(ledger.entries()) == 1


# --- rolling cap -------------------------------------------------------------

def test_the_rolling_cap_blocks_further_calls(tmp_path):
    ledger, clock = build_ledger(tmp_path, cooldown=0.0, max_calls=3, window=3600.0)
    for _ in range(3):
        ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")
        clock["t"] += 1

    with pytest.raises(LiveBudgetExceeded, match="cap"):
        ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")


def test_entries_older_than_the_window_stop_counting(tmp_path):
    ledger, clock = build_ledger(tmp_path, cooldown=0.0, max_calls=2, window=3600.0)
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")

    clock["t"] += 3601  # both now outside the window
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")
    assert len(ledger.entries()) == 3


# --- cross-process persistence ----------------------------------------------

def test_a_separate_invocation_sees_the_same_ledger(tmp_path):
    """The regression this whole module exists for: run.py twice in a row."""
    first, clock = build_ledger(tmp_path, cooldown=120.0)
    first.reserve(safety.ASSESSMENT_NUMBER, "smoke")

    # A brand-new ledger object, as a second `python run.py` would build.
    second = LiveCallLedger(
        path=tmp_path / "live_calls.json",
        cooldown_seconds=120.0,
        clock=lambda: clock["t"] + 5,
    )
    with pytest.raises(LiveBudgetExceeded):
        second.check()


def test_a_fresh_process_is_allowed_once_the_cooldown_passes(tmp_path):
    first, clock = build_ledger(tmp_path, cooldown=120.0)
    first.reserve(safety.ASSESSMENT_NUMBER, "smoke")

    second = LiveCallLedger(
        path=tmp_path / "live_calls.json",
        cooldown_seconds=120.0,
        clock=lambda: clock["t"] + 200,
    )
    second.check()  # must not raise


# --- durability --------------------------------------------------------------

def test_writes_are_atomic_and_leave_no_temp_file(tmp_path):
    ledger, clock = build_ledger(tmp_path, cooldown=0.0)
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")
    clock["t"] += 1
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")

    leftovers = [p.name for p in tmp_path.iterdir() if p.suffix in (".tmp", ".lock")]
    assert leftovers == []


def test_the_lock_file_is_released_after_a_reservation(tmp_path):
    ledger, _ = build_ledger(tmp_path)
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke")
    assert not ledger.lock_path.exists()


def test_a_corrupt_ledger_fails_closed(tmp_path):
    """We cannot prove a call is safe from an unreadable ledger, so we refuse."""
    path = tmp_path / "live_calls.json"
    path.write_text("{not valid json", encoding="utf-8")
    ledger = LiveCallLedger(path=path, clock=lambda: T0)

    with pytest.raises(LiveBudgetExceeded, match="unreadable"):
        ledger.check()


def test_a_held_lock_eventually_refuses_rather_than_hanging(tmp_path):
    ledger, _ = build_ledger(tmp_path)
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    ledger.lock_path.write_text("999999", encoding="utf-8")
    ledger_fast = LiveCallLedger(path=ledger.path, clock=lambda: T0)

    from src.call_ledger import _FileLock

    with pytest.raises(LiveBudgetExceeded, match="lock"):
        with _FileLock(ledger_fast.lock_path, wait=0.2):
            pass
    ledger.lock_path.unlink(missing_ok=True)


def test_the_ledger_file_is_human_readable_json(tmp_path):
    ledger, _ = build_ledger(tmp_path)
    ledger.reserve(safety.ASSESSMENT_NUMBER, "smoke", call_sid="CA1")

    payload = json.loads((tmp_path / "live_calls.json").read_text(encoding="utf-8"))
    assert "calls" in payload
    assert payload["calls"][0]["scenario_id"] == "smoke"


# --- boundaries --------------------------------------------------------------

def test_the_ledger_does_not_weaken_the_allowlist(tmp_path):
    """The ledger decides *whether now*, never *where*."""
    import inspect

    from src import call_ledger

    assert "8054398008" not in inspect.getsource(call_ledger)
    # It records whatever it is given; authorisation happens before it is called.
    ledger, _ = build_ledger(tmp_path)
    entry = ledger.reserve("+15558675309", "smoke")
    assert entry.destination_hash == hash_destination("+15558675309")


def test_only_the_dialling_path_touches_the_ledger():
    """--dry-run, --preflight, mocks and tests must never consume live budget."""
    import inspect

    from src import mock_call, preflight as pf

    for module in (pf, mock_call):
        source = inspect.getsource(module)
        assert "ledger" not in source.lower(), (
            f"{module.__name__} must not consult the persistent live-call ledger"
        )


async def test_the_mock_call_does_not_write_a_ledger_entry(tmp_path, monkeypatch):
    from src.call_ledger import default_ledger
    from src.mock_call import run_mock_call
    from src.scenarios import SMOKE_TEST

    monkeypatch.chdir(tmp_path)
    await run_mock_call(SMOKE_TEST, tmp_path / "calls")

    assert default_ledger().entries() == []


def test_preflight_does_not_write_a_ledger_entry(tmp_path, monkeypatch):
    from src import preflight as pf
    from src.call_ledger import default_ledger
    from src.config import Config

    monkeypatch.chdir(tmp_path)
    for key, value in {
        "TWILIO_ACCOUNT_SID": "AC" + "1" * 32,
        "TWILIO_AUTH_TOKEN": "token-material",
        "TWILIO_FROM_NUMBER": "+15551234567",
        "OPENAI_API_KEY": "sk-proj-material",
        "PUBLIC_BASE_URL": "https://abc.ngrok-free.app",
    }.items():
        monkeypatch.setenv(key, value)

    pf.run_preflight("smoke", Config.load(), safety.CallBudget(1, 210))
    assert default_ledger().entries() == []


def test_default_ledger_points_at_gitignored_runtime_state():
    ledger = default_ledger()
    parts = ledger.path.parts
    assert "runtime" in parts and "state" in parts
    assert ledger.path.name == "live_calls.json"


def test_default_cooldown_is_long_enough_to_stop_a_reflex_rerun():
    assert default_ledger().cooldown_seconds >= 60


def test_entry_timestamp_roundtrips():
    entry = LedgerEntry(
        at="2026-08-29T12:00:00+00:00",
        destination_hash="abc",
        scenario_id="smoke",
    )
    assert entry.timestamp == pytest.approx(
        time.mktime(time.strptime("2026-08-29", "%Y-%m-%d")), abs=86400
    )
