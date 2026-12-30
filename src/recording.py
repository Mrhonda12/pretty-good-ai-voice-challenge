"""Local call recording, captured at the relay boundary.

Two tracks, taken from the frames that actually cross the relay:

* **agent**   -- Twilio inbound media, i.e. the target phone system's voice.
* **patient** -- realtime model audio we actually *sent* to Twilio.

No second network connection, no separate transcription stream. The recorder is
purely observational: every entry point swallows its own errors so a recording
bug can never take down a live call (see :meth:`CallRecorder.safely`).

Codec
-----
The relay carries 8 kHz mono G.711 mu-law and never transcodes. WAV cannot hold
mu-law usefully for most players, so recording is the one place we decode --
mu-law to 16-bit linear PCM, still 8 kHz mono. That is lossless with respect to
what the call actually carried; mu-law *is* the master.

``audioop`` was removed from the standard library in Python 3.13 and this
project runs on 3.14, so the decode is a 256-entry lookup table built here. It
is ~20 lines, exact against the G.711 anchor values, and adds no dependency --
preferable to pulling in the ``audioop-lts`` backport for one table.

Timeline
--------
Frames are *placed* on a shared millisecond timeline, not concatenated. See
:class:`Track` and :meth:`CallRecorder.add_patient_frame`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import wave
from array import array
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

SAMPLE_RATE_HZ = 8000
SAMPLE_WIDTH_BYTES = 2  # 16-bit linear PCM
BYTES_PER_MS = SAMPLE_RATE_HZ * SAMPLE_WIDTH_BYTES // 1000  # 16

#: Guard against a runaway call consuming unbounded memory. 30 minutes of
#: 8 kHz 16-bit mono is ~28 MB per track, far above any scenario ceiling.
MAX_TRACK_MS = 30 * 60 * 1000


def _build_ulaw_table() -> list[int]:
    """G.711 mu-law -> signed 16-bit linear PCM, all 256 byte values."""
    table = []
    for byte in range(256):
        u = ~byte & 0xFF
        sign = u & 0x80
        exponent = (u >> 4) & 0x07
        mantissa = u & 0x0F
        magnitude = (((mantissa << 3) + 0x84) << exponent) - 0x84
        table.append(-magnitude if sign else magnitude)
    return table


ULAW_TABLE: list[int] = _build_ulaw_table()


def ulaw_to_pcm16(raw: bytes) -> bytes:
    """Decode mu-law bytes to little-endian signed 16-bit PCM."""
    samples = array("h", [ULAW_TABLE[b] for b in raw])
    if samples.itemsize != 2:  # pragma: no cover - platform sanity
        raise RuntimeError("expected 16-bit array items")
    import sys

    if sys.byteorder == "big":  # pragma: no cover - wave wants little-endian
        samples.byteswap()
    return samples.tobytes()


def pcm_duration_ms(pcm: bytes) -> float:
    return len(pcm) / BYTES_PER_MS


def _ms_to_byte_offset(offset_ms: float) -> int:
    """Byte offset of a millisecond position, aligned to a whole sample."""
    sample = int(round(offset_ms * SAMPLE_RATE_HZ / 1000.0))
    return max(0, sample) * SAMPLE_WIDTH_BYTES


@dataclass
class Track:
    """One speaker's audio, placed on a millisecond timeline.

    Frames carry their own position, so silence and gaps are preserved by
    *absence* rather than being stored. Concatenating frames instead would
    collapse every pause and destroy the conversational rhythm the recording
    exists to demonstrate.
    """

    name: str
    segments: list[tuple[float, bytes]] = field(default_factory=list)

    def place(self, offset_ms: float, pcm: bytes) -> None:
        if not pcm:
            return
        if offset_ms < 0:
            offset_ms = 0.0
        if offset_ms > MAX_TRACK_MS:
            log.warning("Ignoring %s frame beyond the %d ms ceiling", self.name, MAX_TRACK_MS)
            return
        self.segments.append((offset_ms, pcm))

    def truncate_after(self, cutoff_ms: float) -> int:
        """Drop audio positioned after ``cutoff_ms``. Returns bytes removed.

        Used for barge-in: Twilio discards buffered playback, so that audio was
        never heard and must not appear in the recording as delivered.
        """
        removed = 0
        kept: list[tuple[float, bytes]] = []
        for offset_ms, pcm in self.segments:
            end_ms = offset_ms + pcm_duration_ms(pcm)
            if offset_ms >= cutoff_ms:
                removed += len(pcm)
                continue
            if end_ms > cutoff_ms:
                keep_bytes = _ms_to_byte_offset(cutoff_ms - offset_ms)
                removed += len(pcm) - keep_bytes
                pcm = pcm[:keep_bytes]
                if not pcm:
                    continue
            kept.append((offset_ms, pcm))
        self.segments = kept
        return removed

    @property
    def duration_ms(self) -> float:
        if not self.segments:
            return 0.0
        return max(offset + pcm_duration_ms(pcm) for offset, pcm in self.segments)

    @property
    def audio_ms(self) -> float:
        """Milliseconds of actual audio, excluding the silence between frames."""
        return sum(pcm_duration_ms(pcm) for _, pcm in self.segments)

    def render(self, total_ms: float | None = None) -> bytes:
        """Flatten to a contiguous PCM buffer, silence filling the gaps."""
        # The common track length keeps stereo channels aligned even when one
        # speaker starts late or remains silent. Do not trim silence per track.
        length_ms = self.duration_ms if total_ms is None else max(total_ms, self.duration_ms)
        buffer = bytearray(_ms_to_byte_offset(length_ms))

        for offset_ms, pcm in sorted(self.segments, key=lambda item: item[0]):
            start = _ms_to_byte_offset(offset_ms)
            end = start + len(pcm)
            if end > len(buffer):
                buffer.extend(bytes(end - len(buffer)))
            buffer[start:end] = pcm
        return bytes(buffer)


@dataclass
class RecordingResult:
    written: dict[str, Path] = field(default_factory=dict)
    agent_ms: float = 0.0
    patient_ms: float = 0.0
    combined_ms: float = 0.0
    truncated_ms: float = 0.0

    @property
    def any_audio(self) -> bool:
        return bool(self.written)


class CallRecorder:
    """Accumulates both tracks and writes the WAV artifacts.

    Every public method used by the relay is wrapped by :meth:`safely`, because
    recording is a diagnostic nicety and a live phone call is not.
    """

    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.agent = Track("agent")
        self.patient = Track("patient")

        # Playback cursor for the patient track. Twilio plays what we send at
        # real time, 20 ms per frame, so a response occupies consecutive slots
        # starting from the Twilio clock reading when its first frame went out.
        self._response_anchor_ms: int | None = None
        self._cursor_ms: float = 0.0
        self.truncated_ms: float = 0.0
        self.failures = 0

    # --- error containment ---------------------------------------------------

    @contextlib.contextmanager
    def safely(self, what: str):
        """Swallow and count recorder errors. A call must never die for audio."""
        try:
            yield
        except Exception:
            self.failures += 1
            log.warning("Recording step %r failed; continuing the call.", what, exc_info=True)

    # --- capture -------------------------------------------------------------

    def add_agent_frame(self, raw_ulaw: bytes, timestamp_ms: int) -> None:
        """Inbound Twilio media. Twilio's own timestamp is authoritative."""
        if not self.enabled:
            return
        with self.safely("agent frame"):
            self.agent.place(float(timestamp_ms), ulaw_to_pcm16(raw_ulaw))

    def add_patient_frame(self, raw_ulaw: bytes, response_anchor_ms: int | None) -> None:
        """Model audio that was actually sent to Twilio.

        ``response_anchor_ms`` is the relay's ``_response_start_ms`` -- the
        Twilio clock reading when this response began playing. A new anchor
        starts a new playback run; frames within a run advance the cursor by
        their own duration, reconstructing delivered playback timing.
        """
        if not self.enabled:
            return
        with self.safely("patient frame"):
            anchor = 0 if response_anchor_ms is None else int(response_anchor_ms)
            if self._response_anchor_ms != anchor:
                self._response_anchor_ms = anchor
                self._cursor_ms = float(anchor)

            pcm = ulaw_to_pcm16(raw_ulaw)
            self.patient.place(self._cursor_ms, pcm)
            self._cursor_ms += pcm_duration_ms(pcm)

    def truncate_patient(self, heard_ms: float) -> None:
        """Barge-in: keep only the ``heard_ms`` of this response Twilio played.

        Anything after that was cleared from Twilio's buffer and never reached
        the line, so recording it would misrepresent the call.
        """
        if not self.enabled or self._response_anchor_ms is None:
            return
        with self.safely("patient truncate"):
            cutoff = self._response_anchor_ms + max(0.0, heard_ms)
            removed = self.patient.truncate_after(cutoff)
            self.truncated_ms += removed / BYTES_PER_MS
            self._cursor_ms = min(self._cursor_ms, cutoff)
            log.info(
                "Barge-in: dropped %.0f ms of undelivered patient audio from the recording.",
                removed / BYTES_PER_MS,
            )

    # --- output --------------------------------------------------------------

    @property
    def has_audio(self) -> bool:
        return bool(self.agent.segments or self.patient.segments)

    def write(self, audio_dir: Path) -> RecordingResult:
        """Write patient.wav, agent.wav and combined.wav. Never raises."""
        result = RecordingResult(truncated_ms=round(self.truncated_ms, 1))
        if not self.enabled or not self.has_audio:
            log.info("No audio captured; skipping recording artifacts.")
            return result

        with self.safely("write recordings"):
            audio_dir.mkdir(parents=True, exist_ok=True)
            total_ms = max(self.agent.duration_ms, self.patient.duration_ms)

            agent_pcm = self.agent.render(total_ms)
            patient_pcm = self.patient.render(total_ms)

            result.written["agent"] = _write_wav(audio_dir / "agent.wav", agent_pcm, channels=1)
            result.written["patient"] = _write_wav(audio_dir / "patient.wav", patient_pcm, channels=1)
            result.written["combined"] = _write_wav(
                audio_dir / "combined.wav", _interleave(agent_pcm, patient_pcm), channels=2
            )

            result.agent_ms = round(pcm_duration_ms(agent_pcm), 1)
            result.patient_ms = round(pcm_duration_ms(patient_pcm), 1)
            result.combined_ms = round(total_ms, 1)
            log.info(
                "Wrote recordings: agent=%.0fms patient=%.0fms combined=%.0fms",
                result.agent_ms, result.patient_ms, result.combined_ms,
            )
        return result


def _interleave(left: bytes, right: bytes) -> bytes:
    """Two mono buffers -> one stereo buffer (agent left, patient right).

    Stereo rather than a mono sum, deliberately: reviewers judge turn-taking and
    barge-in by ear, and a mono mix makes overlapping speech muddy and makes it
    impossible to attribute a word to a speaker. Interleaving is lossless --
    same 8 kHz, same 16-bit depth, no gain changes, no clipping risk from
    summing -- and every player handles it. The per-speaker masters remain
    available as mono files.
    """
    length = max(len(left), len(right))
    left = left.ljust(length, b"\x00")
    right = right.ljust(length, b"\x00")

    out = bytearray(length * 2)
    out[0::4] = left[0::2]
    out[1::4] = left[1::2]
    out[2::4] = right[0::2]
    out[3::4] = right[1::2]
    return bytes(out)


def _write_wav(path: Path, pcm: bytes, *, channels: int) -> Path:
    """Write a 16-bit PCM WAV atomically (temp file, then replace)."""
    temp = path.with_suffix(path.suffix + ".tmp")
    with wave.open(str(temp), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(SAMPLE_WIDTH_BYTES)
        handle.setframerate(SAMPLE_RATE_HZ)
        handle.writeframes(pcm)
    os.replace(temp, path)
    return path
