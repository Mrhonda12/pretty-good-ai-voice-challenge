"""Audio format validation.

The relay's core assumption is that both legs carry 8 kHz mono mu-law, so no
transcoding is ever needed. These tests make that assumption enforceable rather
than merely documented.
"""

import base64

import pytest

from src import audio
from src.errors import AudioFormatError


# --- stream format negotiation ---------------------------------------------

def test_accepts_the_format_twilio_actually_sends():
    fmt = audio.validate_stream_format(
        {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1}
    )
    assert fmt.encoding == "audio/x-mulaw"
    assert fmt.sample_rate == 8000
    assert fmt.channels == 1


@pytest.mark.parametrize(
    "media_format, reason",
    [
        ({"encoding": "audio/l16", "sampleRate": 8000, "channels": 1}, "wrong codec"),
        ({"encoding": "audio/x-mulaw", "sampleRate": 16000, "channels": 1}, "wrong rate"),
        ({"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 2}, "stereo"),
        (None, "missing block"),
        ("audio/x-mulaw", "not a dict"),
    ],
)
def test_rejects_anything_we_cannot_pass_through(media_format, reason):
    with pytest.raises(AudioFormatError):
        audio.validate_stream_format(media_format)


# --- payload handling -------------------------------------------------------

def test_roundtrips_a_frame_without_altering_a_byte():
    original = bytes(range(160))
    encoded = audio.encode_payload(original)
    assert audio.decode_payload(encoded) == original


@pytest.mark.parametrize(
    "payload, reason",
    [
        (None, "missing payload"),
        ("", "empty string"),
        (b"bytes-not-str", "wrong type"),
        (12345, "wrong type"),
        ("!!!not base64!!!", "invalid base64"),
        ("", "zero length"),
    ],
)
def test_rejects_invalid_audio_payloads(payload, reason):
    with pytest.raises(AudioFormatError):
        audio.decode_payload(payload)


def test_rejects_a_payload_that_decodes_to_nothing():
    with pytest.raises(AudioFormatError):
        audio.decode_payload(base64.b64encode(b"").decode())


def test_rejects_an_absurdly_large_payload():
    oversized = base64.b64encode(b"\xff" * (audio.MAX_PAYLOAD_BYTES + 1)).decode()
    with pytest.raises(AudioFormatError, match="ceiling"):
        audio.decode_payload(oversized)


# --- framing maths ----------------------------------------------------------

def test_a_twilio_frame_is_160_bytes_of_20ms_audio():
    assert audio.FRAME_BYTES == 160
    assert audio.duration_ms(audio.silence()) == pytest.approx(20.0)


def test_duration_scales_linearly():
    assert audio.duration_ms(b"\xff" * 8000) == pytest.approx(1000.0)


def test_silence_is_mulaw_silence():
    frame = audio.silence()
    assert len(frame) == audio.FRAME_BYTES
    assert set(frame) == {audio.MULAW_SILENCE_BYTE}


def test_both_legs_agree_on_the_codec():
    """The whole no-transcoding design rests on this equivalence.

    Twilio names G.711 mu-law "audio/x-mulaw"; OpenAI Realtime GA names the
    same codec "audio/pcmu". Both are 8 kHz mono, so bytes pass through.
    """
    assert audio.TWILIO_ENCODING == "audio/x-mulaw"
    assert audio.OPENAI_AUDIO_FORMAT_TYPE == "audio/pcmu"
    assert audio.SAMPLE_RATE_HZ == 8000


def test_openai_format_is_a_ga_structured_object_not_a_beta_string():
    """GA takes a format object; beta took the bare string "g711_ulaw"."""
    fmt = audio.openai_audio_format()

    assert isinstance(fmt, dict)
    assert fmt == {"type": "audio/pcmu"}
    assert "g711_ulaw" not in str(fmt)


def test_pcmu_carries_no_rate_field():
    """PCMU is fixed at 8 kHz. Only audio/pcm requires an explicit rate."""
    assert "rate" not in audio.openai_audio_format()
