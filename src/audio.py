"""Audio format definitions and payload validation.

The central fact of this project's audio design:

    Twilio Media Streams  ->  8 kHz  G.711 mu-law, mono, base64  ("audio/x-mulaw")
    OpenAI Realtime GA    ->  8 kHz  G.711 mu-law, mono, base64  ("audio/pcmu")

Because both ends speak the identical codec, the relay performs **no
resampling and no transcoding** -- base64 payloads are forwarded verbatim.
That is the single biggest reason this architecture was chosen: every audio
conversion is an opportunity for hiss, clipping, or wrong-speed playback, and
we have zero of them.

It also means we never touch ``audioop``, which was removed from the standard
library in Python 3.13 (this project runs on 3.14).
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

from src.errors import AudioFormatError

# --- Format constants -------------------------------------------------------

SAMPLE_RATE_HZ = 8000
CHANNELS = 1
BYTES_PER_SAMPLE = 1  # mu-law packs each sample into one byte

#: Twilio emits one frame every 20 ms -> 8000 * 0.020 = 160 samples = 160 bytes.
FRAME_DURATION_MS = 20
FRAME_BYTES = SAMPLE_RATE_HZ * FRAME_DURATION_MS // 1000  # 160

#: mu-law encoding of digital silence.
MULAW_SILENCE_BYTE = 0xFF

#: What Twilio announces in the `start` event's mediaFormat block.
TWILIO_ENCODING = "audio/x-mulaw"

#: What OpenAI Realtime GA calls the same codec. The GA session schema takes a
#: structured format object rather than the beta-era flat ``"g711_ulaw"`` string.
#: PCMU is G.711 mu-law and is fixed at 8 kHz, so no ``rate`` field is sent
#: (unlike ``audio/pcm``, which requires one).
OPENAI_AUDIO_FORMAT_TYPE = "audio/pcmu"


def openai_audio_format() -> dict[str, str]:
    """The GA ``format`` object for both session audio directions."""
    return {"type": OPENAI_AUDIO_FORMAT_TYPE}

#: Guard against a malicious or buggy peer sending an enormous frame.
MAX_PAYLOAD_BYTES = 64_000


@dataclass(frozen=True)
class AudioFormat:
    encoding: str
    sample_rate: int
    channels: int

    def describe(self) -> str:
        return f"{self.encoding} @ {self.sample_rate} Hz, {self.channels}ch"


TWILIO_FORMAT = AudioFormat(TWILIO_ENCODING, SAMPLE_RATE_HZ, CHANNELS)


def validate_stream_format(media_format: dict | None) -> AudioFormat:
    """Validate the ``mediaFormat`` block from Twilio's ``start`` event.

    If Twilio ever hands us something other than 8 kHz mono mu-law, the
    passthrough assumption is void and we must fail loudly rather than stream
    garbage into the model.
    """
    if not isinstance(media_format, dict):
        raise AudioFormatError(f"missing mediaFormat in start event: {media_format!r}")

    encoding = media_format.get("encoding")
    sample_rate = media_format.get("sampleRate")
    channels = media_format.get("channels")

    actual = AudioFormat(str(encoding), int(sample_rate or 0), int(channels or 0))

    if encoding != TWILIO_ENCODING:
        raise AudioFormatError(
            f"expected {TWILIO_ENCODING}, got {encoding!r} -- passthrough relay "
            f"cannot transcode"
        )
    if sample_rate != SAMPLE_RATE_HZ:
        raise AudioFormatError(f"expected {SAMPLE_RATE_HZ} Hz, got {sample_rate!r}")
    if channels != CHANNELS:
        raise AudioFormatError(f"expected mono, got {channels!r} channel(s)")

    return actual


def decode_payload(payload: object) -> bytes:
    """Base64-decode a media payload, raising :class:`AudioFormatError` if unusable."""
    if payload is None:
        raise AudioFormatError("media event carried no payload")
    if not isinstance(payload, str):
        raise AudioFormatError(f"payload must be a base64 string, got {type(payload).__name__}")
    if not payload:
        raise AudioFormatError("media payload was an empty string")

    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AudioFormatError(f"payload is not valid base64: {exc}") from exc

    if not raw:
        raise AudioFormatError("payload decoded to zero bytes")
    if len(raw) > MAX_PAYLOAD_BYTES:
        raise AudioFormatError(
            f"payload of {len(raw)} bytes exceeds the {MAX_PAYLOAD_BYTES} byte ceiling"
        )
    return raw


def encode_payload(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def duration_ms(raw: bytes) -> float:
    """Playback duration of a mu-law buffer, in milliseconds."""
    return len(raw) / (SAMPLE_RATE_HZ * BYTES_PER_SAMPLE) * 1000.0


def silence(duration: int = FRAME_DURATION_MS) -> bytes:
    """A buffer of mu-law silence, for padding and for tests."""
    count = SAMPLE_RATE_HZ * duration // 1000
    return bytes([MULAW_SILENCE_BYTE]) * count
