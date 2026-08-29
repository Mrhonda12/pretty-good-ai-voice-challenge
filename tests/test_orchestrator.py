"""Orchestration: authorisation routing, budget, artifacts, and the mock call."""

import json

import pytest

from src import safety
from src.mocks import MockCallPlacer
from src.mock_call import run_mock_call
from src.orchestrator import CallOrchestrator, CallSession
from src.scenarios import SMOKE_TEST


def build_orchestrator(tmp_path, *, max_calls: int = 2) -> CallOrchestrator:
    return CallOrchestrator(
        calls_dir=tmp_path,
        budget=safety.CallBudget(max_calls=max_calls, max_call_seconds=60),
        placer=MockCallPlacer(),
        public_base_url="https://tunnel.test",
        realtime_model="test-model",
    )


# --- authorisation ----------------------------------------------------------

def test_orchestrator_authorizes_only_the_assessment_number(tmp_path):
    auth = build_orchestrator(tmp_path).authorize()
    assert safety.is_valid_authorization(auth)
    assert auth.destination == safety.ASSESSMENT_NUMBER


def test_orchestrator_holds_no_allowlist_of_its_own():
    """The allowlist must live in exactly one module."""
    import inspect

    from src import orchestrator, relay, server, telephony

    for module in (orchestrator, telephony, relay, server):
        source = inspect.getsource(module)
        assert "8054398008" not in source, f"{module.__name__} hardcodes the number"


async def test_placing_a_call_consumes_budget(tmp_path):
    orch = build_orchestrator(tmp_path, max_calls=1)
    await orch.place_call(orch.authorize())

    assert orch.budget.remaining == 0
    with pytest.raises(safety.CallBudgetExceeded):
        await orch.place_call(orch.authorize())


async def test_a_forged_authorization_cannot_place_a_call(tmp_path):
    orch = build_orchestrator(tmp_path)
    forged = safety.CallAuthorization(destination=safety.ASSESSMENT_NUMBER)

    with pytest.raises(safety.DestinationNotAllowed):
        await orch.place_call(forged)
    assert orch.placer.dialed == []


# --- URLs -------------------------------------------------------------------

def test_stream_url_upgrades_https_to_wss(tmp_path):
    orch = build_orchestrator(tmp_path)
    assert orch.stream_url == "wss://tunnel.test/media-stream"
    assert orch.twiml_url == "https://tunnel.test/twiml"


def test_twiml_points_at_our_own_stream_url(tmp_path):
    xml = build_orchestrator(tmp_path).build_twiml()
    assert 'url="wss://tunnel.test/media-stream"' in xml


# --- artifacts --------------------------------------------------------------

def test_session_writes_all_three_artifacts(tmp_path):
    session = CallSession(SMOKE_TEST, tmp_path)
    session.metadata.destination = safety.ASSESSMENT_NUMBER
    session.transcript.add_turn("agent", "Riverside Family Medicine.")
    session.transcript.add_turn("patient", "Hi, what time do you close Saturday?")

    written = session.write_artifacts()

    assert written["transcript"].exists()
    assert written["metadata"].exists()
    assert written["events"].exists()

    transcript = written["transcript"].read_text(encoding="utf-8")
    assert "AGENT:" in transcript and "PATIENT:" in transcript

    metadata = json.loads(written["metadata"].read_text(encoding="utf-8"))
    assert metadata["turn_count"] == 2
    assert metadata["destination"] == safety.ASSESSMENT_NUMBER
    assert metadata["scenario_id"] == SMOKE_TEST.id


def test_call_id_is_unique_per_scenario_and_directory_is_scoped(tmp_path):
    session = CallSession(SMOKE_TEST, tmp_path, prefix="mock")
    assert session.call_id.startswith("mock-smoke-")
    assert session.directory.parent == tmp_path


# --- the mock call end to end ----------------------------------------------

async def test_mock_call_runs_the_whole_pipeline(tmp_path):
    result = await run_mock_call(SMOKE_TEST, tmp_path)

    assert result["status"] == "completed"
    assert result["dialed"] == [safety.ASSESSMENT_NUMBER]
    assert result["turns"] >= 4
    assert result["frames_to_model"] > 0
    assert result["frames_to_caller"] > 0
    assert result["interruptions"] == 1          # the scripted barge-in


async def test_mock_call_writes_a_two_speaker_transcript(tmp_path):
    result = await run_mock_call(SMOKE_TEST, tmp_path)
    transcript = (tmp_path / result["call_id"] / "transcript.txt").read_text(encoding="utf-8")

    assert "AGENT:" in transcript
    assert "PATIENT:" in transcript


async def test_mock_call_metadata_records_it_was_a_mock(tmp_path):
    result = await run_mock_call(SMOKE_TEST, tmp_path)
    metadata = json.loads((tmp_path / result["call_id"] / "metadata.json").read_text(encoding="utf-8"))

    assert metadata["destination"] == safety.ASSESSMENT_NUMBER
    assert any("MOCK RUN" in note for note in metadata["notes"])
    assert metadata["realtime_model"] == "mock-realtime"


async def test_mock_call_tolerates_the_malformed_frame_it_is_fed(tmp_path):
    """The scripted conversation deliberately includes a bad payload."""
    result = await run_mock_call(SMOKE_TEST, tmp_path)

    assert result["status"] == "completed"
    assert any("base64" in problem for problem in result["errors"])
