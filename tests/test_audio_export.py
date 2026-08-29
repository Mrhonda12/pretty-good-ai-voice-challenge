"""Compressed (MP3) export from the WAV master.

The WAV files are the lossless local masters; ``combined.mp3`` is the
challenge-facing deliverable derived from ``combined.wav`` after every other
artifact is safely written. A failure here must cost a convenience file and
nothing else.

Encoder subprocesses are mocked throughout except for one explicitly-skippable
integration test, so the suite never depends on what is installed.
"""

import math
import struct
import subprocess
import wave

import pytest

from src import audio_export
from src.audio_export import (
    BACKEND_FFMPEG,
    BACKEND_LAMEENC,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_SKIPPED,
    available_backend,
    export_mp3,
    inspect_mp3,
    read_wav_properties,
)

SAMPLE_RATE = 8000


def write_stereo_wav(path, seconds: float = 1.0, *, channels: int = 2):
    """Deterministic tone: agent-ish on the left, patient-ish on the right."""
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = bytearray()
    for i in range(int(SAMPLE_RATE * seconds)):
        left = int(10000 * math.sin(2 * math.pi * 350 * i / SAMPLE_RATE))
        right = int(8000 * math.sin(2 * math.pi * 550 * i / SAMPLE_RATE))
        pcm += struct.pack("<hh", left, right) if channels == 2 else struct.pack("<h", left)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(bytes(pcm))
    return path


def fake_mp3_bytes(seconds: float = 1.0, *, channels: int = 2) -> bytes:
    """Real MPEG-2.5 Layer III frames, so validation exercises real parsing."""
    mode = 0 if channels == 2 else 3
    frame_samples = 576
    bitrate_index, rate_index = 4, 2  # 32 kbps, 8000 Hz
    length = int((frame_samples / 8) * 32000 / SAMPLE_RATE)

    header = bytes([0xFF, 0xE3, (bitrate_index << 4) | (rate_index << 2), mode << 6])
    frame = header + bytes(length - 4)
    count = max(1, int(seconds * SAMPLE_RATE / frame_samples))
    return frame * count


# --- MP3 header inspection ---------------------------------------------------

def test_inspect_reads_rate_channels_and_duration():
    info = inspect_mp3(fake_mp3_bytes(seconds=2.0))

    assert info is not None
    assert info.sample_rate == SAMPLE_RATE
    assert info.channels == 2
    assert info.duration_ms == pytest.approx(2000.0, abs=100)


def test_inspect_detects_mono():
    assert inspect_mp3(fake_mp3_bytes(channels=1)).channels == 1


def test_inspect_skips_an_id3_header():
    payload = b"ID3\x04\x00\x00\x00\x00\x00\x0a" + bytes(10) + fake_mp3_bytes()
    assert inspect_mp3(payload) is not None


def test_inspect_rejects_non_mpeg_data():
    assert inspect_mp3(b"this is not audio at all" * 50) is None
    assert inspect_mp3(b"") is None


# --- successful export -------------------------------------------------------

@pytest.fixture
def wav(tmp_path):
    return write_stereo_wav(tmp_path / "audio" / "combined.wav", seconds=2.0)


def test_export_writes_a_valid_mp3(tmp_path, wav):
    result = export_mp3(wav, wav.with_suffix(".mp3"))

    assert result.status == STATUS_COMPLETED
    assert result.path.exists()
    assert result.size_bytes > 0
    assert result.channels == 2
    assert result.sample_rate == SAMPLE_RATE


def test_export_preserves_stereo_attribution(tmp_path, wav):
    """Left stays agent, right stays patient -- no downmix to mono."""
    result = export_mp3(wav, wav.with_suffix(".mp3"))
    assert result.channels == 2


def test_the_wav_master_is_untouched_by_export(tmp_path, wav):
    before = wav.read_bytes()
    export_mp3(wav, wav.with_suffix(".mp3"))
    assert wav.read_bytes() == before


def test_the_mp3_is_substantially_smaller_than_the_wav(tmp_path, wav):
    result = export_mp3(wav, wav.with_suffix(".mp3"))
    assert result.size_bytes < wav.stat().st_size / 3


def test_duration_is_preserved_within_encoder_padding(tmp_path, wav):
    _, _, wav_ms, _ = read_wav_properties(wav)
    result = export_mp3(wav, wav.with_suffix(".mp3"))

    assert abs(result.duration_ms - wav_ms) <= max(200.0, wav_ms * 0.10)


def test_repeated_export_is_safe_and_stable(tmp_path, wav):
    target = wav.with_suffix(".mp3")
    first = export_mp3(wav, target)
    second = export_mp3(wav, target)

    assert first.status == second.status == STATUS_COMPLETED
    assert target.exists()
    assert [p.name for p in target.parent.iterdir() if p.suffix == ".tmp"] == []


def test_paths_containing_spaces_are_handled(tmp_path):
    source = write_stereo_wav(tmp_path / "a folder with spaces" / "combined call.wav")
    result = export_mp3(source, source.with_suffix(".mp3"))

    assert result.status == STATUS_COMPLETED
    assert result.path.exists()


def test_no_temporary_file_survives_a_success(tmp_path, wav):
    export_mp3(wav, wav.with_suffix(".mp3"))
    assert not wav.with_suffix(".mp3.tmp").exists()


# --- failure handling --------------------------------------------------------

def test_missing_source_is_reported_not_raised(tmp_path):
    result = export_mp3(tmp_path / "nope.wav", tmp_path / "nope.mp3")

    assert result.status == STATUS_FAILED
    assert "source missing" in result.detail


def test_no_encoder_available_is_skipped_not_failed(tmp_path, wav, monkeypatch):
    """A missing encoder is an environment gap, not a broken call."""
    monkeypatch.setattr(audio_export, "_lameenc_available", lambda: False)
    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: None)

    result = export_mp3(wav, wav.with_suffix(".mp3"))

    assert result.status == STATUS_SKIPPED
    assert not wav.with_suffix(".mp3").exists()
    assert "pip install -e ." in result.detail


def test_encoder_exception_is_contained(tmp_path, wav, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("encoder blew up")

    monkeypatch.setattr(audio_export, "_encode_lameenc", explode)
    result = export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_LAMEENC)

    assert result.status == STATUS_FAILED
    assert "encoder blew up" in result.detail


def test_zero_byte_output_is_never_presented_as_success(tmp_path, wav, monkeypatch):
    monkeypatch.setattr(audio_export, "_encode_lameenc", lambda *a, **k: b"")

    result = export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_LAMEENC)

    assert result.status == STATUS_FAILED
    assert not wav.with_suffix(".mp3").exists()


def test_unrecognisable_output_is_rejected(tmp_path, wav, monkeypatch):
    monkeypatch.setattr(audio_export, "_encode_lameenc", lambda *a, **k: b"garbage" * 200)

    result = export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_LAMEENC)

    assert result.status == STATUS_FAILED
    assert "not recognisable" in result.detail


def test_a_channel_count_change_is_rejected(tmp_path, wav, monkeypatch):
    """Silent downmix to mono would destroy speaker attribution."""
    monkeypatch.setattr(
        audio_export, "_encode_lameenc", lambda *a, **k: fake_mp3_bytes(2.0, channels=1)
    )
    result = export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_LAMEENC)

    assert result.status == STATUS_FAILED
    assert "channel count changed" in result.detail


def test_a_wildly_wrong_duration_is_rejected(tmp_path, wav, monkeypatch):
    monkeypatch.setattr(
        audio_export, "_encode_lameenc", lambda *a, **k: fake_mp3_bytes(seconds=20.0)
    )
    result = export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_LAMEENC)

    assert result.status == STATUS_FAILED
    assert "duration mismatch" in result.detail


def test_partial_output_is_cleaned_up_on_failure(tmp_path, wav, monkeypatch):
    def half_written(pcm, rate, channels, bitrate):
        return b"\xff\xe3" + b"\x00" * 50  # too short to parse as frames

    monkeypatch.setattr(audio_export, "_encode_lameenc", half_written)
    export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_LAMEENC)

    assert not wav.with_suffix(".mp3.tmp").exists()
    assert not wav.with_suffix(".mp3").exists()


# --- ffmpeg fallback (subprocess hardening) ---------------------------------

def test_ffmpeg_is_invoked_without_a_shell_and_with_an_argument_array(tmp_path, wav, monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        tmp_path.joinpath("audio", "combined.mp3.tmp").write_bytes(fake_mp3_bytes(2.0))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: r"C:\tools\ffmpeg.exe")
    monkeypatch.setattr(subprocess, "run", fake_run)

    result = export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_FFMPEG)

    assert result.status == STATUS_COMPLETED
    assert isinstance(captured["command"], list)
    assert captured["kwargs"]["shell"] is False
    assert captured["kwargs"]["timeout"] > 0
    assert captured["command"][0].endswith("ffmpeg.exe")


def test_ffmpeg_missing_executable_is_handled(tmp_path, wav, monkeypatch):
    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: None)
    result = export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_FFMPEG)

    assert result.status == STATUS_FAILED
    assert "ffmpeg is not on PATH" in result.detail


def test_ffmpeg_non_zero_exit_is_reported(tmp_path, wav, monkeypatch):
    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(
        subprocess, "run",
        lambda command, **kw: subprocess.CompletedProcess(command, 1, b"", b"Invalid data"),
    )
    result = export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_FFMPEG)

    assert result.status == STATUS_FAILED
    assert "exited 1" in result.detail


def test_ffmpeg_timeout_is_reported_and_cleans_up(tmp_path, wav, monkeypatch):
    def timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout", 60))

    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(subprocess, "run", timeout)

    result = export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_FFMPEG)

    assert result.status == STATUS_FAILED
    assert "timed out" in result.detail
    assert not wav.with_suffix(".mp3.tmp").exists()


def test_no_credentials_reach_the_encoder_command_line(tmp_path, wav, monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        tmp_path.joinpath("audio", "combined.mp3.tmp").write_bytes(fake_mp3_bytes(2.0))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-secret-value")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "twilio-secret-token")
    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(subprocess, "run", fake_run)

    export_mp3(wav, wav.with_suffix(".mp3"), backend=BACKEND_FFMPEG)

    joined = " ".join(captured["command"])
    assert "sk-proj-secret-value" not in joined
    assert "twilio-secret-token" not in joined


def test_export_makes_no_network_calls(tmp_path, wav, monkeypatch):
    """Encoding is local. Nothing here may open a socket."""
    import socket

    def forbidden(*args, **kwargs):
        raise AssertionError("audio export attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)

    assert export_mp3(wav, wav.with_suffix(".mp3")).status == STATUS_COMPLETED


# --- backend selection -------------------------------------------------------

def test_lameenc_is_preferred_when_present(monkeypatch):
    monkeypatch.setattr(audio_export, "_lameenc_available", lambda: True)
    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    assert available_backend() == BACKEND_LAMEENC


def test_ffmpeg_is_used_when_lameenc_is_absent(monkeypatch):
    monkeypatch.setattr(audio_export, "_lameenc_available", lambda: False)
    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    assert available_backend() == BACKEND_FFMPEG


def test_no_backend_reports_none(monkeypatch):
    monkeypatch.setattr(audio_export, "_lameenc_available", lambda: False)
    monkeypatch.setattr(audio_export, "ffmpeg_path", lambda: None)
    assert available_backend() is None


def test_module_holds_no_allowlist():
    import inspect

    assert "8054398008" not in inspect.getsource(audio_export)


def test_no_call_in_the_module_passes_shell_true():
    """Checked against the AST, not the text: the docstring legitimately
    mentions shell=True while explaining why it is never used."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(audio_export))
    offenders = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "shell"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is True
    ]
    assert offenders == [], f"shell=True passed at line(s) {offenders}"


# --- real encoder, explicitly skippable -------------------------------------

@pytest.mark.skipif(available_backend() is None, reason="no MP3 encoder installed")
def test_integration_real_encoder_round_trip(tmp_path):
    source = write_stereo_wav(tmp_path / "audio" / "combined.wav", seconds=3.0)
    result = export_mp3(source, source.with_suffix(".mp3"))

    assert result.status == STATUS_COMPLETED
    assert result.channels == 2
    assert result.sample_rate == SAMPLE_RATE

    info = inspect_mp3(result.path.read_bytes())
    assert info.channels == 2
    assert info.duration_ms == pytest.approx(3000.0, abs=300)
