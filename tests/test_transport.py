"""Telephony and realtime transport protocols, plus channel framing."""

import json

import pytest

from src import audio, realtime as rt, safety, telephony
from src.channels import InMemoryChannel, parse_message
from src.errors import AudioFormatError, ChannelClosed, ProtocolError, RealtimeError
from src.mocks import FakeRealtimePeer, FakeTwilioStreamPeer, MockCallPlacer
from src.realtime import RealtimeSession
from src.telephony import TwilioStream


# --- channel framing --------------------------------------------------------

def test_parses_a_well_formed_frame():
    assert parse_message('{"event":"media"}') == {"event": "media"}


@pytest.mark.parametrize(
    "raw",
    ['{"event": ', "not json at all", "[1,2,3]", '"a bare string"', "42", b"\xff\xfe bad utf8"],
)
def test_rejects_malformed_frames(raw):
    with pytest.raises(ProtocolError):
        parse_message(raw)


async def test_channel_raises_after_peer_disconnects():
    channel = InMemoryChannel("t")
    channel.disconnect()
    with pytest.raises(ChannelClosed):
        await channel.receive_json()


async def test_sending_on_a_closed_channel_raises():
    channel = InMemoryChannel("t")
    await channel.close()
    with pytest.raises(ChannelClosed):
        await channel.send_json({"event": "media"})


# --- TwiML ------------------------------------------------------------------

def test_twiml_uses_connect_stream_for_bidirectional_audio():
    xml = telephony.build_stream_twiml("wss://example.test/media-stream")
    assert "<Connect>" in xml
    assert "<Stream" in xml
    # <Start><Stream> is one-way and would give us a mute caller.
    assert "<Start>" not in xml
    assert 'url="wss://example.test/media-stream"' in xml


def test_twiml_pauses_so_we_do_not_talk_over_the_greeting():
    assert '<Pause length="2"/>' in telephony.build_stream_twiml("wss://x/y", 2)


def test_twiml_rejects_a_non_websocket_url():
    with pytest.raises(ValueError):
        telephony.build_stream_twiml("https://example.test/media-stream")


def test_twiml_escapes_the_url():
    xml = telephony.build_stream_twiml("wss://x/y?a=1&b=2")
    assert "&amp;" in xml


# --- Twilio stream protocol -------------------------------------------------

async def test_start_event_records_identifiers_and_validates_codec():
    channel = InMemoryChannel()
    peer = FakeTwilioStreamPeer(channel)
    stream = TwilioStream(channel)

    peer.send_start()
    stream.handle_start(await channel.receive_json())

    assert stream.stream_sid == peer.stream_sid
    assert stream.call_sid is not None
    assert stream.media_format.sample_rate == 8000


async def test_start_event_with_a_foreign_codec_is_refused():
    channel = InMemoryChannel()
    peer = FakeTwilioStreamPeer(channel)
    stream = TwilioStream(channel)

    peer.send_start(encoding="audio/l16", sample_rate=16000)
    with pytest.raises(AudioFormatError):
        stream.handle_start(await channel.receive_json())


async def test_start_event_without_a_start_block_is_refused():
    stream = TwilioStream(InMemoryChannel())
    with pytest.raises(ProtocolError):
        stream.handle_start({"event": "start", "streamSid": "MZ1"})


async def test_start_event_without_a_stream_sid_is_refused():
    stream = TwilioStream(InMemoryChannel())
    with pytest.raises(ProtocolError):
        stream.handle_start(
            {
                "event": "start",
                "start": {"mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1}},
            }
        )


async def test_media_event_returns_raw_bytes_and_advances_the_clock():
    channel = InMemoryChannel()
    peer = FakeTwilioStreamPeer(channel)
    stream = TwilioStream(channel)

    peer.send_media()
    raw = stream.handle_media(await channel.receive_json())

    assert raw == audio.silence()
    assert stream.latest_timestamp_ms == 20


async def test_media_event_without_a_media_block_is_refused():
    stream = TwilioStream(InMemoryChannel())
    with pytest.raises(ProtocolError):
        stream.handle_media({"event": "media"})


async def test_media_event_with_unusable_payload_is_refused():
    channel = InMemoryChannel()
    peer = FakeTwilioStreamPeer(channel)
    stream = TwilioStream(channel)

    peer.send_malformed_media()
    with pytest.raises(AudioFormatError):
        stream.handle_media(await channel.receive_json())


async def test_cannot_send_audio_before_the_start_event():
    stream = TwilioStream(InMemoryChannel())
    with pytest.raises(ProtocolError):
        await stream.send_audio("AAA=")


async def test_outbound_frames_use_twilio_media_shape():
    channel = InMemoryChannel()
    peer = FakeTwilioStreamPeer(channel)
    stream = TwilioStream(channel)
    peer.send_start()
    stream.handle_start(await channel.receive_json())

    payload = audio.encode_payload(audio.silence())
    await stream.send_audio(payload)
    await stream.send_mark("chunk-1")
    await stream.clear_playback()

    media, mark, clear = channel.outbox
    assert media == {"event": "media", "streamSid": peer.stream_sid, "media": {"payload": payload}}
    assert mark["event"] == "mark" and mark["mark"]["name"] == "chunk-1"
    assert clear == {"event": "clear", "streamSid": peer.stream_sid}


# --- Realtime session protocol ---------------------------------------------

def test_session_update_matches_the_ga_shape():
    """Full structural assertion against the GA session.update schema."""
    config = rt.build_session_config("be a patient", "marin")

    assert config["type"] == "session.update"
    session = config["session"]

    # GA requires session.type; beta had no such field.
    assert session["type"] == "realtime"
    # GA renamed modalities -> output_modalities.
    assert session["output_modalities"] == ["audio"]
    assert session["instructions"] == "be a patient"

    # GA nests all audio config under session.audio.{input,output}.
    assert set(session["audio"]) == {"input", "output"}
    assert session["audio"]["output"]["voice"] == "marin"


def test_session_config_declares_pcmu_on_both_directions():
    config = rt.build_session_config("be a patient", "alloy")
    io = config["session"]["audio"]

    assert io["input"]["format"] == {"type": "audio/pcmu"}
    assert io["output"]["format"] == {"type": "audio/pcmu"}


def test_session_config_has_no_beta_era_fields():
    """These keys were the beta shape. Their presence means a stale rewrite."""
    session = rt.build_session_config("x", "alloy")["session"]

    for obsolete in (
        "input_audio_format",
        "output_audio_format",
        "input_audio_transcription",
        "turn_detection",
        "modalities",
        "voice",
        "temperature",
    ):
        assert obsolete not in session, f"beta-era field {obsolete!r} resurfaced"


def test_session_config_enables_transcription_of_the_callee():
    """GA moved transcription under audio.input and dropped whisper-1 as default."""
    config = rt.build_session_config("be a patient", "alloy")
    transcription = config["session"]["audio"]["input"]["transcription"]

    assert transcription["model"] == "gpt-4o-transcribe"


def test_session_config_exposes_the_turn_taking_knobs():
    config = rt.build_session_config("x", "alloy", silence_duration_ms=700, vad_threshold=0.4)
    vad = config["session"]["audio"]["input"]["turn_detection"]

    assert vad["type"] == "server_vad"
    assert vad["silence_duration_ms"] == 700
    assert vad["threshold"] == 0.4
    assert vad["create_response"] is True
    assert vad["interrupt_response"] is True


def test_default_vad_values_are_our_chosen_starting_points():
    """Not tuned until after the first real call."""
    vad = rt.build_session_config("x", "alloy")["session"]["audio"]["input"]["turn_detection"]

    assert vad["silence_duration_ms"] == 520
    assert vad["threshold"] == 0.55
    assert vad["prefix_padding_ms"] == 300


# --- GA connection ----------------------------------------------------------

def test_realtime_url_selects_the_model_by_query_parameter():
    assert rt.realtime_url("gpt-realtime-2.1") == (
        "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1"
    )


def test_default_model_is_the_current_ga_model():
    assert rt.DEFAULT_MODEL == "gpt-realtime-2.1"
    assert rt.realtime_url().endswith("model=gpt-realtime-2.1")


def test_connection_headers_carry_only_bearer_auth():
    headers = rt.build_connection_headers("sk-test-key")
    assert headers == {"Authorization": "Bearer sk-test-key"}


def test_connection_headers_never_include_the_obsolete_beta_header():
    """Regression guard: the beta interface required OpenAI-Beta: realtime=v1.
    GA does not, and restoring it from an old tutorial breaks the session."""
    headers = rt.build_connection_headers("sk-test-key", safety_identifier="user-hash")

    assert not any(key.lower() == "openai-beta" for key in headers)
    assert "realtime=v1" not in str(headers)


def test_safety_identifier_is_included_only_when_supplied():
    assert "OpenAI-Safety-Identifier" not in rt.build_connection_headers("k")
    assert rt.build_connection_headers("k", safety_identifier="u")["OpenAI-Safety-Identifier"] == "u"


def test_connection_headers_require_a_key():
    with pytest.raises(ValueError):
        rt.build_connection_headers("")


async def test_realtime_error_event_is_raised_not_swallowed():
    channel = InMemoryChannel()
    peer = FakeRealtimePeer(channel)
    session = RealtimeSession(channel)

    peer.send_error("insufficient_quota")
    with pytest.raises(RealtimeError, match="insufficient_quota"):
        await session.receive()


async def test_realtime_disconnect_surfaces_as_channel_closed():
    channel = InMemoryChannel()
    session = RealtimeSession(channel)
    channel.disconnect()
    with pytest.raises(ChannelClosed):
        await session.receive()


async def test_truncate_reports_how_much_audio_was_heard():
    channel = InMemoryChannel()
    session = RealtimeSession(channel)
    await session.truncate("item_9", 840)

    # GA fields are unchanged from beta: item_id, content_index, audio_end_ms.
    assert channel.outbox[-1] == {
        "type": "conversation.item.truncate",
        "item_id": "item_9",
        "content_index": 0,
        "audio_end_ms": 840,
    }
    assert set(channel.outbox[-1]) == {"type", "item_id", "content_index", "audio_end_ms"}


async def test_truncate_never_reports_a_negative_duration():
    channel = InMemoryChannel()
    session = RealtimeSession(channel)
    await session.truncate("item_9", -50)
    assert channel.outbox[-1]["audio_end_ms"] == 0


def test_ga_event_names_are_canonical():
    """The GA spellings are what we treat as authoritative."""
    assert rt.AUDIO_DELTA_GA == "response.output_audio.delta"
    assert rt.AUDIO_DONE_GA == "response.output_audio.done"
    assert rt.TRANSCRIPT_DELTA_GA == "response.output_audio_transcript.delta"
    assert rt.TRANSCRIPT_DONE_GA == "response.output_audio_transcript.done"
    assert rt.SPEECH_STARTED == "input_audio_buffer.speech_started"
    assert rt.SPEECH_STOPPED == "input_audio_buffer.speech_stopped"
    assert rt.INPUT_TRANSCRIPT_DONE == "conversation.item.input_audio_transcription.completed"
    assert rt.RESPONSE_DONE == "response.done"
    assert rt.RESPONSE_CANCELLED == "response.cancelled"


def test_ga_audio_and_transcript_events_are_recognised():
    assert rt.is_audio_delta("response.output_audio.delta")
    assert rt.is_output_transcript_delta("response.output_audio_transcript.delta")
    assert rt.is_output_transcript_done("response.output_audio_transcript.done")
    assert not rt.is_audio_delta("response.output_text.delta")


def test_legacy_beta_aliases_are_still_tolerated():
    """Defensive only -- one extra string per set, far cheaper than a mute caller."""
    assert rt.is_audio_delta("response.audio.delta")
    assert rt.is_output_transcript_delta("response.audio_transcript.delta")
    assert rt.is_output_transcript_done("response.audio_transcript.done")


def test_response_cancelled_counts_as_a_finished_response():
    """GA cancels its own response on barge-in; that ends the turn too."""
    assert rt.is_response_finished("response.done")
    assert rt.is_response_finished("response.cancelled")
    assert not rt.is_response_finished("response.output_audio.delta")


def test_empty_audio_delta_yields_nothing():
    assert rt.extract_audio({"delta": ""}) is None
    assert rt.extract_audio({}) is None
    assert rt.extract_audio({"delta": "AAA="}) == "AAA="


# --- dialling authorisation -------------------------------------------------

async def test_mock_placer_dials_only_with_a_valid_authorization():
    placer = MockCallPlacer()
    auth = safety.authorize_call(safety.ASSESSMENT_NUMBER)
    sid = await placer.place_call(auth, "https://x.test/twiml")

    assert placer.dialed == [safety.ASSESSMENT_NUMBER]
    assert sid.startswith("CA_mock_")


async def test_placer_refuses_a_hand_built_authorization():
    """Constructing the dataclass directly must not be enough to dial."""
    placer = MockCallPlacer()
    forged = safety.CallAuthorization(destination="+15558675309")

    with pytest.raises(safety.DestinationNotAllowed):
        await placer.place_call(forged, "https://x.test/twiml")
    assert placer.dialed == []


async def test_placer_refuses_a_forged_authorization_for_the_right_number():
    """Even the correct number is refused without src.safety's stamp."""
    placer = MockCallPlacer()
    forged = safety.CallAuthorization(destination=safety.ASSESSMENT_NUMBER)

    with pytest.raises(safety.DestinationNotAllowed):
        await placer.place_call(forged, "https://x.test/twiml")
    assert placer.dialed == []


@pytest.mark.parametrize("junk", [None, "+18054398008", 42, object()])
async def test_placer_refuses_non_authorization_objects(junk):
    placer = MockCallPlacer()
    with pytest.raises(safety.DestinationNotAllowed):
        await placer.place_call(junk, "https://x.test/twiml")
    assert placer.dialed == []


def test_real_twilio_placer_requires_credentials():
    with pytest.raises(ValueError):
        telephony.TwilioCallPlacer("", "", "+15551234567")
