"""Derive the compressed, challenge-facing recording from the WAV master.

The challenge asks for MP3 or OGG. The WAV files stay as the lossless local
masters; this module reads ``combined.wav`` *after* it has been written and
derives ``combined.mp3`` beside it. It never touches live PCMU frames and the
relay never waits on it.

Backends, in order of preference
-------------------------------
1. **lameenc** -- LAME bound into the process. No subprocess, so no PATH
   lookup, no shell, no timeout, no stderr plumbing, and nothing to inject
   into. It ships a cp314 wheel, so ``pip install -e .`` works on this Python.
2. **system ffmpeg** -- fallback only, for a platform where the lameenc wheel
   is missing. Invoked with an argument array, never ``shell=True``, with a
   timeout and captured stderr.

If neither exists the export is *skipped*, not failed: the call is still a
success, the WAVs are still valid, and the reason is recorded in metadata.

Format choice
-------------
MP3 over OGG: LAME has a maintained Python binding with a current wheel,
Vorbis does not, and MP3 plays everywhere without argument. 32 kbps stereo at
8 kHz is roughly 4 KB per second -- about a seventh of the WAV -- and 8 kHz is
already the ceiling of what a phone line carried, so nothing is lost that was
ever there.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

#: Speech-oriented. The source is 8 kHz telephony; higher rates buy nothing.
DEFAULT_BITRATE_KBPS = 32

#: Ceiling for the ffmpeg fallback. A minute of 8 kHz audio encodes in well
#: under a second; this only exists so a wedged process cannot hang a call.
FFMPEG_TIMEOUT_SECONDS = 60

#: Absolute duration allowance when validating output. One MPEG-2.5 Layer III
#: frame is 576 samples (72 ms at 8 kHz) and LAME prepends its own encoder
#: delay, so short clips grow measurably. Wide enough never to reject valid
#: output, tight enough to catch encoding the wrong file.
DURATION_TOLERANCE_MS = 600.0

BACKEND_LAMEENC = "lameenc"
BACKEND_FFMPEG = "ffmpeg"

STATUS_COMPLETED = "completed"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"

# --- MPEG audio frame tables (for validating our own output) ----------------

_MPEG_VERSION = {0: "2.5", 2: "2", 3: "1"}
_SAMPLE_RATES = {
    "1": (44100, 48000, 32000),
    "2": (22050, 24000, 16000),
    "2.5": (11025, 12000, 8000),
}
_BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)


@dataclass
class Mp3Info:
    sample_rate: int
    channels: int
    frames: int
    duration_ms: float


@dataclass
class ExportResult:
    status: str = STATUS_SKIPPED
    path: Path | None = None
    backend: str = ""
    detail: str = ""
    size_bytes: int = 0
    duration_ms: float = 0.0
    channels: int = 0
    sample_rate: int = 0

    @property
    def ok(self) -> bool:
        return self.status == STATUS_COMPLETED


# --- backend discovery -------------------------------------------------------


def _lameenc_available() -> bool:
    try:
        import lameenc  # noqa: F401
    except Exception:
        return False
    return True


def ffmpeg_path() -> str | None:
    """Absolute path to a system ffmpeg, or None. Never a relative path."""
    return shutil.which("ffmpeg")


def available_backend() -> str | None:
    if _lameenc_available():
        return BACKEND_LAMEENC
    if ffmpeg_path():
        return BACKEND_FFMPEG
    return None


# --- MP3 inspection (no third-party media library needed) -------------------


def inspect_mp3(data: bytes) -> Mp3Info | None:
    """Parse MPEG frame headers to recover rate, channels and duration.

    Written by hand rather than pulling in a media library: we only need to
    confirm our own encoder produced what we asked for, and the header layout
    is fixed and small.
    """
    offset = 0
    if data[:3] == b"ID3":
        if len(data) < 10:
            return None
        size = 0
        for byte in data[6:10]:
            size = (size << 7) | (byte & 0x7F)  # syncsafe integer
        offset = 10 + size

    sample_rate = channels = 0
    frames = 0
    total_samples = 0

    while offset + 4 <= len(data):
        if data[offset] != 0xFF or (data[offset + 1] & 0xE0) != 0xE0:
            offset += 1
            continue

        header = data[offset : offset + 4]
        version = _MPEG_VERSION.get((header[1] >> 3) & 0x03)
        layer = (header[1] >> 1) & 0x03
        if version is None or layer != 1:  # layer bits 01 == Layer III
            offset += 1
            continue

        bitrate_index = (header[2] >> 4) & 0x0F
        rate_index = (header[2] >> 2) & 0x03
        padding = (header[2] >> 1) & 0x01
        mode = (header[3] >> 6) & 0x03

        table = _BITRATES_V1_L3 if version == "1" else _BITRATES_V2_L3
        if bitrate_index in (0, 15) or rate_index == 3:
            offset += 1
            continue

        bitrate = table[bitrate_index] * 1000
        rate = _SAMPLE_RATES[version][rate_index]
        samples_per_frame = 1152 if version == "1" else 576
        length = int((samples_per_frame / 8) * bitrate / rate) + padding
        if length <= 4:
            offset += 1
            continue

        if frames == 0:
            sample_rate = rate
            channels = 1 if mode == 3 else 2
        frames += 1
        total_samples += samples_per_frame
        offset += length

    if frames == 0 or sample_rate == 0:
        return None
    return Mp3Info(sample_rate, channels, frames, total_samples / sample_rate * 1000.0)


def read_wav_properties(path: Path) -> tuple[int, int, float, bytes]:
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        rate = handle.getframerate()
        count = handle.getnframes()
        pcm = handle.readframes(count)
    return channels, rate, (count / rate * 1000.0 if rate else 0.0), pcm


# --- encoders ----------------------------------------------------------------


def _encode_lameenc(pcm: bytes, rate: int, channels: int, bitrate_kbps: int) -> bytes:
    import lameenc

    encoder = lameenc.Encoder()
    encoder.set_bit_rate(bitrate_kbps)
    encoder.set_in_sample_rate(rate)
    encoder.set_channels(channels)
    encoder.set_quality(2)  # 0 = best/slowest, 9 = worst/fastest
    encoder.silence()       # keep LAME off stdout/stderr
    return bytes(encoder.encode(pcm)) + bytes(encoder.flush())


def _encode_ffmpeg(source: Path, destination: Path, bitrate_kbps: int, timeout: float) -> None:
    executable = ffmpeg_path()
    if not executable:
        raise FileNotFoundError("ffmpeg is not on PATH")

    # Argument array, never shell=True. Only our own paths and numeric settings
    # are passed; no credential or user string ever reaches this command line.
    command = [
        executable,
        "-hide_banner", "-loglevel", "error",
        "-nostdin", "-y",
        "-i", str(source),
        "-codec:a", "libmp3lame",
        "-b:a", f"{int(bitrate_kbps)}k",
        str(destination),
    ]
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
        shell=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()[:400]
        raise RuntimeError(f"ffmpeg exited {completed.returncode}: {detail}")


# --- public API --------------------------------------------------------------


def export_mp3(
    wav_path: Path,
    mp3_path: Path,
    *,
    bitrate_kbps: int = DEFAULT_BITRATE_KBPS,
    timeout: float = FFMPEG_TIMEOUT_SECONDS,
    backend: str | None = None,
) -> ExportResult:
    """Derive an MP3 from a finished WAV. Never raises.

    Atomic: encodes to a temporary file, validates it, then ``os.replace``s it
    into position. A partial or invalid file is removed and reported, never
    presented as a success.
    """
    wav_path = Path(wav_path)
    mp3_path = Path(mp3_path)

    if not wav_path.exists():
        return ExportResult(STATUS_FAILED, detail=f"source missing: {wav_path.name}")

    chosen = backend or available_backend()
    if chosen is None:
        detail = (
            "no MP3 encoder available; install the project's dependencies "
            "(pip install -e .) or put ffmpeg on PATH"
        )
        log.warning("Skipping compressed export: %s", detail)
        return ExportResult(STATUS_SKIPPED, detail=detail)

    temp_path = mp3_path.with_suffix(mp3_path.suffix + ".tmp")
    try:
        mp3_path.parent.mkdir(parents=True, exist_ok=True)
        channels, rate, wav_ms, pcm = read_wav_properties(wav_path)

        if chosen == BACKEND_LAMEENC:
            temp_path.write_bytes(_encode_lameenc(pcm, rate, channels, bitrate_kbps))
        else:
            _encode_ffmpeg(wav_path, temp_path, bitrate_kbps, timeout)

        if not temp_path.exists() or temp_path.stat().st_size == 0:
            raise RuntimeError("encoder produced no output")

        info = inspect_mp3(temp_path.read_bytes())
        if info is None:
            raise RuntimeError("output is not recognisable as MPEG audio")
        if info.channels != channels:
            raise RuntimeError(
                f"channel count changed: wav={channels} mp3={info.channels}"
            )
        # MP3 quantises to whole frames -- 576 samples, i.e. 72 ms at 8 kHz --
        # and LAME adds its own encoder delay, so a short clip legitimately
        # grows by a few hundred milliseconds. The check exists to catch
        # "encoded the wrong file", which is wrong by seconds, so the allowance
        # is generous in absolute terms and proportional for long calls.
        drift = abs(info.duration_ms - wav_ms)
        tolerance = max(DURATION_TOLERANCE_MS, wav_ms * 0.10)
        if wav_ms > 0 and drift > tolerance:
            raise RuntimeError(
                f"duration mismatch: wav={wav_ms:.0f}ms mp3={info.duration_ms:.0f}ms "
                f"(drift {drift:.0f}ms exceeds {tolerance:.0f}ms)"
            )

        # Publish only validated compressed audio. If export fails, the WAV
        # master remains authoritative and is saved independently by the caller.
        size = temp_path.stat().st_size
        os.replace(temp_path, mp3_path)
        log.info(
            "Compressed recording written via %s: %s (%d bytes, %d Hz, %dch, %.0f ms)",
            chosen, mp3_path.name, size, info.sample_rate, info.channels, info.duration_ms,
        )
        return ExportResult(
            STATUS_COMPLETED,
            path=mp3_path,
            backend=chosen,
            size_bytes=size,
            duration_ms=round(info.duration_ms, 1),
            channels=info.channels,
            sample_rate=info.sample_rate,
        )

    except subprocess.TimeoutExpired:
        _discard(temp_path)
        detail = f"encoder timed out after {timeout}s"
        log.error("Compressed export failed: %s", detail)
        return ExportResult(STATUS_FAILED, backend=chosen, detail=detail)
    except Exception as exc:
        _discard(temp_path)
        detail = f"{type(exc).__name__}: {exc}"
        log.error("Compressed export failed: %s", detail)
        return ExportResult(STATUS_FAILED, backend=chosen, detail=detail)


def _discard(path: Path) -> None:
    """Remove a partial temp file. Never let cleanup raise."""
    try:
        path.unlink(missing_ok=True)
    except OSError:  # pragma: no cover - unusual filesystem state
        log.debug("Could not remove partial export %s", path, exc_info=True)
