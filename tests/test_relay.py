"""Relay behaviour: audio passthrough, barge-in, failure tolerance, timeouts.

These are the tests that matter most, because the relay is the only component
whose bugs are inaudible in code review and obvious in a recording.
"""

import asyncio

import pytest

from src import audio
from src.channels import InMemoryChannel
from src.errors import CallTimeout, RealtimeError
from src.mocks import FakeRealtimePeer, FakeTwilioStreamPeer
from src.realtime import RealtimeSession
from src.relay import MediaRelay
from src.telephony import TwilioStream
from src.transcript import TranscriptRecorder


def build_relay(*, max_seconds: int = 5, idle_timeout: float = 1.0):
    twilio_channel = InMemoryChannel("twilio")
    realtime_channel = InMemoryChannel("realtime")
    relay = MediaRelay(
        TwilioStream(twilio_channel),
        RealtimeSession(realtime_channel),
        TranscriptRecorder(),
        max_seconds=max_seconds,
        idle_timeout=idle_timeout,
    )
    return (
        relay,
        twilio_channel,
        realtime_channel,
        FakeTwilioStreamPeer(twilio_channel),
        FakeRealtimePeer(realtime_channel),
    )


async def run_with_driver(relay, driver):
    """Run the relay while ``driver`` feeds events concurrently.

    Queueing every event up front is unrealistic: the two pumps would drain
    their queues at different rates and the barge-in clock arithmetic would be
    measured against a Twilio timestamp that had already run ahead. On a real
    call frames arrive interleaved at 20 ms intervals, so tests that care about
    timing must feed events while the relay is running.
    """
    task = asyncio.create_task(relay.run())
    try:
        await driver()
        await task
    finally:
        if not task.done():
            task.cancel()


# --- audio passthrough ------------------------------------------------------

async def test_callee_audio_reaches_the_model_byte_for_byte():
    relay, _, realtime_channel, twilio, _ = build_relay()
    frame = bytes(range(160))

    twilio.send_start()
    twilio.send_media(frame)
    twilio.send_stop()
    await relay.run()

    appends = [m for m in realtime_channel.outbox if m.get("type") == "input_audio_buffer.append"]
    assert len(appends) == 1
    assert audio.decode_payload(appends[0]["audio"]) == frame


async def test_model_audio_reaches_the_caller_byte_for_byte():
    relay, twilio_channel, _, twilio, model = build_relay()
    payload = audio.encode_payload(bytes(range(160)))

    twilio.send_start()
    await asyncio.sleep(0)
    model.channel.feed({"type": "response.audio.delta", "item_id": "i1", "delta": payload})
    await asyncio.sleep(0.05)
    twilio.send_stop()
    await relay.run()

    media = [m for m in twilio_channel.outbox if m.get("event") == "media"]
    assert media and media[0]["media"]["payload"] == payload


async def test_every_audio_chunk_is_followed_by_a_mark():
    """Marks are how we learn what was actually played. Without them, barge-in
    truncation would be guesswork."""
    relay, twilio_channel, _, twilio, model = build_relay()

    twilio.send_start()
    await asyncio.sleep(0)
    model.send_patient_turn("hello there", audio_frames=3)
    await asyncio.sleep(0.05)
    twilio.send_stop()
    await relay.run()

    assert len([m for m in twilio_channel.outbox if m.get("event") == "media"]) == 3
    assert len([m for m in twilio_channel.outbox if m.get("event") == "mark"]) == 3


# --- barge-in ---------------------------------------------------------------

async def test_barge_in_clears_playback_and_truncates_the_model():
    relay, twilio_channel, realtime_channel, twilio, model = build_relay()

    async def driver():
        twilio.send_start()
        twilio.send_media_frames(5)       # callee talking; clock -> 100 ms
        await asyncio.sleep(0.05)
        model.begin_patient_audio(audio_frames=3, item_id="item_x")
        await asyncio.sleep(0.05)         # playback starts, clock stamped at 100
        twilio.send_media_frames(5)       # clock -> 200 ms
        await asyncio.sleep(0.05)
        model.send_speech_started()       # the callee cuts in at 200 ms
        await asyncio.sleep(0.05)
        twilio.send_stop()

    await run_with_driver(relay, driver)

    assert relay.interruptions == 1

    # 1. Twilio was told to drop buffered audio.
    assert any(m.get("event") == "clear" for m in twilio_channel.outbox)

    # 2. The model was told how much of its reply was actually heard.
    truncates = [m for m in realtime_channel.outbox if m.get("type") == "conversation.item.truncate"]
    assert len(truncates) == 1
    assert truncates[0]["item_id"] == "item_x"
    # Playback was stamped at 100 ms; the cut-in landed at 200 ms on Twilio's
    # clock, so exactly 100 ms of our reply was actually heard.
    assert truncates[0]["audio_end_ms"] == 100


async def test_speech_started_with_nothing_playing_is_not_a_barge_in():
    """The callee simply starting to talk must not trigger a truncate."""
    relay, twilio_channel, realtime_channel, twilio, model = build_relay()

    twilio.send_start()
    await asyncio.sleep(0)
    model.send_speech_started()
    await asyncio.sleep(0.05)
    twilio.send_stop()
    await relay.run()

    assert relay.interruptions == 0
    assert not any(m.get("type") == "conversation.item.truncate" for m in realtime_channel.outbox)
    assert not any(m.get("event") == "clear" for m in twilio_channel.outbox)


async def test_a_completed_response_resets_barge_in_state():
    """After response.done, a later speech_started must not truncate the old item."""
    relay, _, realtime_channel, twilio, model = build_relay()

    twilio.send_start()
    await asyncio.sleep(0)
    model.send_patient_turn("all done", audio_frames=2)
    await asyncio.sleep(0.05)
    model.send_speech_started()
    await asyncio.sleep(0.05)
    twilio.send_stop()
    await relay.run()

    assert relay.interruptions == 0
    assert not any(m.get("type") == "conversation.item.truncate" for m in realtime_channel.outbox)


async def test_truncation_targets_the_item_that_was_actually_playing():
    """With several assistant items in a call, the truncate must name the one
    whose audio was on the wire -- not the first, and not a stale id."""
    relay, _, realtime_channel, twilio, model = build_relay()

    async def driver():
        twilio.send_start()
        await asyncio.sleep(0.03)
        model.send_patient_turn("first reply", audio_frames=2, item_id="item_first")
        await asyncio.sleep(0.05)
        twilio.send_media_frames(5)
        await asyncio.sleep(0.03)
        model.begin_patient_audio(audio_frames=3, item_id="item_second")
        await asyncio.sleep(0.05)
        twilio.send_media_frames(5)
        await asyncio.sleep(0.03)
        model.send_speech_started()
        await asyncio.sleep(0.05)
        twilio.send_stop()

    await run_with_driver(relay, driver)

    truncates = [m for m in realtime_channel.outbox if m.get("type") == "conversation.item.truncate"]
    assert len(truncates) == 1
    assert truncates[0]["item_id"] == "item_second"


async def test_server_side_response_cancelled_ends_the_turn():
    """GA cancels its own response on barge-in. A later speech_started must
    then find no active playback and not emit a second truncate."""
    relay, _, realtime_channel, twilio, model = build_relay()

    async def driver():
        twilio.send_start()
        await asyncio.sleep(0.03)
        model.begin_patient_audio(audio_frames=2, item_id="item_c")
        await asyncio.sleep(0.05)
        model.send_response_cancelled("item_c")
        await asyncio.sleep(0.03)
        model.send_speech_started()
        await asyncio.sleep(0.03)
        twilio.send_stop()

    await run_with_driver(relay, driver)

    assert relay.interruptions == 0
    assert not any(m.get("type") == "conversation.item.truncate" for m in realtime_channel.outbox)


# --- GA protocol conformance ------------------------------------------------

async def test_relay_consumes_ga_event_names():
    """The mock peer emits GA spellings by default; the relay must handle them."""
    relay, twilio_channel, _, twilio, model = build_relay()

    assert model.audio_delta_event == "response.output_audio.delta"
    assert model.transcript_delta_event == "response.output_audio_transcript.delta"

    twilio.send_start()
    await asyncio.sleep(0)
    model.send_patient_turn("GA hello", audio_frames=2)
    await asyncio.sleep(0.05)
    twilio.send_stop()
    await relay.run()

    assert relay.frames_to_caller == 2
    assert any(t.text == "GA hello" for t in relay.transcript.turns)


async def test_relay_still_consumes_legacy_beta_event_names():
    """Defensive aliases: if an endpoint emits beta spellings we stay audible
    rather than going silently mute."""
    twilio_channel = InMemoryChannel("twilio")
    realtime_channel = InMemoryChannel("realtime")
    relay = MediaRelay(
        TwilioStream(twilio_channel),
        RealtimeSession(realtime_channel),
        TranscriptRecorder(),
        max_seconds=5,
        idle_timeout=1.0,
    )
    twilio = FakeTwilioStreamPeer(twilio_channel)
    model = FakeRealtimePeer(realtime_channel, emit_legacy_names=True)

    assert model.audio_delta_event == "response.audio.delta"

    twilio.send_start()
    await asyncio.sleep(0)
    model.send_patient_turn("beta hello", audio_frames=2)
    await asyncio.sleep(0.05)
    twilio.send_stop()
    await relay.run()

    assert relay.frames_to_caller == 2
    assert any(t.text == "beta hello" for t in relay.transcript.turns)


# --- transcript -------------------------------------------------------------

async def test_transcript_captures_both_speakers():
    relay, _, _, twilio, model = build_relay()

    twilio.send_start()
    await asyncio.sleep(0)
    model.send_agent_transcript("Riverside Family Medicine, how can I help?")
    model.send_patient_turn("Hi, I need to move my Tuesday appointment.")
    await asyncio.sleep(0.05)
    twilio.send_stop()
    await relay.run()

    speakers = [t.speaker for t in relay.transcript.turns]
    assert "agent" in speakers and "patient" in speakers

    rendered = relay.transcript.render()
    assert "AGENT:" in rendered and "PATIENT:" in rendered


async def test_transcript_timestamps_are_monotonic():
    relay, _, _, twilio, model = build_relay()

    twilio.send_start()
    await asyncio.sleep(0)
    model.send_agent_transcript("first")
    await asyncio.sleep(0.02)
    model.send_patient_turn("second")
    await asyncio.sleep(0.05)
    twilio.send_stop()
    await relay.run()

    stamps = [t.start_ms for t in relay.transcript.turns]
    assert stamps == sorted(stamps)


# --- failure tolerance ------------------------------------------------------

async def test_a_malformed_audio_payload_does_not_kill_the_call():
    relay, _, realtime_channel, twilio, _ = build_relay()

    twilio.send_start()
    twilio.send_malformed_media()   # bad frame
    twilio.send_media()             # good frame after it
    twilio.send_stop()
    await relay.run()

    assert relay.frames_to_model == 1
    assert any("base64" in e for e in relay.errors)


async def test_a_media_event_missing_its_block_does_not_kill_the_call():
    relay, twilio_channel, _, twilio, _ = build_relay()

    twilio.send_start()
    twilio_channel.feed({"event": "media", "streamSid": twilio.stream_sid})
    twilio.send_media()
    twilio.send_stop()
    await relay.run()

    assert relay.frames_to_model == 1
    assert relay.errors


async def test_an_unknown_twilio_event_is_ignored_not_fatal():
    relay, _, _, twilio, _ = build_relay()

    twilio.send_start()
    twilio.send_unknown_event()
    twilio.send_media()
    twilio.send_stop()
    await relay.run()

    assert relay.frames_to_model == 1
    assert relay.errors == []


async def test_dtmf_is_recorded_as_an_event():
    relay, _, _, twilio, _ = build_relay()

    twilio.send_start()
    twilio.send_dtmf("5")
    twilio.send_stop()
    await relay.run()

    assert any(e["type"] == "dtmf" and e["detail"] == "5" for e in relay.transcript.events)


# --- disconnects ------------------------------------------------------------

async def test_twilio_disconnect_ends_the_call_cleanly():
    relay, _, _, twilio, _ = build_relay()

    twilio.send_start()
    twilio.send_media()
    twilio.hang_up()          # socket vanishes, no stop event
    await relay.run()         # must return, not raise

    assert relay.frames_to_model == 1


async def test_realtime_disconnect_ends_the_call_cleanly():
    relay, _, realtime_channel, twilio, _ = build_relay()

    twilio.send_start()
    await asyncio.sleep(0)
    realtime_channel.disconnect()
    await relay.run()         # must return, not raise


async def test_a_realtime_api_error_fails_the_call_loudly():
    """Silence on a live phone line is worse than a crash we can see."""
    relay, _, _, twilio, model = build_relay()

    twilio.send_start()
    await asyncio.sleep(0)
    model.send_error("insufficient_quota", kind="invalid_request_error")

    with pytest.raises(RealtimeError, match="insufficient_quota"):
        await relay.run()


# --- timeouts ---------------------------------------------------------------

async def test_call_stops_at_its_duration_ceiling():
    relay, _, _, twilio, _ = build_relay(max_seconds=1, idle_timeout=10.0)

    twilio.send_start()
    # Never send stop; the ceiling must fire.
    with pytest.raises(CallTimeout, match="exceeded"):
        await relay.run()


async def test_call_stops_when_audio_stalls():
    relay, _, _, twilio, _ = build_relay(max_seconds=30, idle_timeout=0.2)

    twilio.send_start()
    # Silence from Twilio: the idle timeout must fire well before the ceiling.
    with pytest.raises(CallTimeout, match="no audio"):
        await relay.run()


async def test_stats_report_what_happened():
    relay, _, _, twilio, model = build_relay()

    twilio.send_start()
    await asyncio.sleep(0)
    model.send_patient_turn("hi", audio_frames=2)
    await asyncio.sleep(0.05)
    twilio.send_media_frames(3)
    twilio.send_stop()
    await relay.run()

    stats = relay.stats()
    assert stats["frames_to_model"] == 3
    assert stats["frames_to_caller"] == 2
    assert stats["turns"] >= 1
    assert stats["errors"] == []
