"""Call recording: codec, timeline placement, barge-in, WAV output.

Fixtures are deterministic synthetic PCMU -- fixed byte patterns, not random
noise -- so every assertion is exact. Nothing here opens a socket or a call.
"""

import wave

import pytest

from src import recording
from src.recording import (
    BYTES_PER_MS,
    SAMPLE_RATE_HZ,
    CallRecorder,
    Track,
    pcm_duration_ms,
    ulaw_to_pcm16,
)

SILENCE_BYTE = 0xFF          # mu-law digital silence, decodes to 0
LOUD_BYTE = 0x00             # mu-law maximum negative, decodes to -32124
MID_BYTE = 0x20
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE_HZ * FRAME_MS // 1000  # 160


def ulaw_frame(byte: int = LOUD_BYTE, ms: int = FRAME_MS) -> bytes:
    """One deterministic PCMU frame of a constant value."""
    return bytes([byte]) * (SAMPLE_RATE_HZ * ms // 1000)


def speech_like(ms: int = FRAME_MS) -> bytes:
    """A repeating non-silent pattern, standing in for voice."""
    pattern = bytes([0x10, 0x30, 0x50, 0x70, 0x50, 0x30])
    needed = SAMPLE_RATE_HZ * ms // 1000
    return (pattern * (needed // len(pattern) + 1))[:needed]


def samples_of(pcm: bytes) -> list[int]:
    import struct

    return list(struct.unpack(f"<{len(pcm) // 2}h", pcm))


def read_wav(path):
    with wave.open(str(path), "rb") as handle:
        return {
            "channels": handle.getnchannels(),
            "sampwidth": handle.getsampwidth(),
            "framerate": handle.getframerate(),
            "frames": handle.getnframes(),
            "pcm": handle.readframes(handle.getnframes()),
        }


# --- codec -------------------------------------------------------------------

def test_mulaw_silence_decodes_to_zero():
    assert set(samples_of(ulaw_to_pcm16(bytes([SILENCE_BYTE]) * 10))) == {0}


def test_mulaw_anchor_values_match_the_g711_standard():
    assert samples_of(ulaw_to_pcm16(bytes([0x00])))[0] == -32124
    assert samples_of(ulaw_to_pcm16(bytes([0x80])))[0] == 32124
    assert samples_of(ulaw_to_pcm16(bytes([0x7F])))[0] == 0


def test_decoding_doubles_the_byte_count():
    """One mu-law byte becomes one 16-bit sample."""
    assert len(ulaw_to_pcm16(ulaw_frame())) == FRAME_SAMPLES * 2


def test_decoding_is_deterministic():
    frame = speech_like()
    assert ulaw_to_pcm16(frame) == ulaw_to_pcm16(frame)


def test_the_lookup_table_covers_every_byte():
    assert len(recording.ULAW_TABLE) == 256
    assert all(-32768 <= v <= 32767 for v in recording.ULAW_TABLE)


def test_duration_maths():
    assert pcm_duration_ms(ulaw_to_pcm16(ulaw_frame(ms=20))) == pytest.approx(20.0)
    assert pcm_duration_ms(b"") == 0.0


# --- Track placement ---------------------------------------------------------

def test_a_track_places_audio_at_its_timestamp():
    track = Track("t")
    track.place(1000, ulaw_to_pcm16(ulaw_frame()))

    assert track.duration_ms == pytest.approx(1020.0)
    assert track.audio_ms == pytest.approx(20.0)


def test_gaps_between_frames_become_silence_not_compression():
    """Concatenating would collapse the pause; placement must preserve it."""
    track = Track("t")
    track.place(0, ulaw_to_pcm16(ulaw_frame()))
    track.place(1000, ulaw_to_pcm16(ulaw_frame()))

    rendered = samples_of(track.render())
    assert len(rendered) == SAMPLE_RATE_HZ * 1020 // 1000

    assert rendered[0] != 0                       # first frame
    assert set(rendered[160:8000]) == {0}         # the 980 ms gap is real silence
    assert rendered[8000] != 0                    # second frame, at 1000 ms


def test_leading_silence_is_preserved():
    track = Track("t")
    track.place(500, ulaw_to_pcm16(ulaw_frame()))

    rendered = samples_of(track.render())
    assert set(rendered[:4000]) == {0}
    assert rendered[4000] != 0


def test_render_pads_to_a_requested_total_length():
    track = Track("t")
    track.place(0, ulaw_to_pcm16(ulaw_frame()))

    rendered = track.render(total_ms=1000)
    assert pcm_duration_ms(rendered) == pytest.approx(1000.0)


def test_an_empty_track_renders_nothing():
    assert Track("t").render() == b""
    assert Track("t").duration_ms == 0.0


def test_negative_offsets_are_clamped():
    track = Track("t")
    track.place(-50, ulaw_to_pcm16(ulaw_frame()))
    assert track.duration_ms == pytest.approx(20.0)


# --- truncation (barge-in) ---------------------------------------------------

def test_truncation_drops_frames_beyond_the_cutoff():
    track = Track("t")
    for index in range(5):
        track.place(index * FRAME_MS, ulaw_to_pcm16(ulaw_frame()))
    assert track.duration_ms == pytest.approx(100.0)

    removed = track.truncate_after(40)
    assert track.duration_ms == pytest.approx(40.0)
    assert removed == 3 * FRAME_SAMPLES * 2


def test_truncation_splits_a_frame_that_straddles_the_cutoff():
    track = Track("t")
    track.place(0, ulaw_to_pcm16(ulaw_frame(ms=100)))

    track.truncate_after(30)
    assert track.duration_ms == pytest.approx(30.0)


def test_truncation_keeps_everything_before_the_cutoff():
    track = Track("t")
    track.place(0, ulaw_to_pcm16(ulaw_frame(ms=40)))
    assert track.truncate_after(1000) == 0
    assert track.duration_ms == pytest.approx(40.0)


# --- CallRecorder: two tracks on one timeline --------------------------------

def test_agent_frames_use_twilio_timestamps():
    rec = CallRecorder()
    rec.add_agent_frame(ulaw_frame(), 0)
    rec.add_agent_frame(ulaw_frame(), 1000)

    assert rec.agent.duration_ms == pytest.approx(1020.0)
    assert rec.agent.audio_ms == pytest.approx(40.0)


def test_patient_frames_follow_the_playback_cursor():
    """Twilio plays our audio sequentially at 20 ms per frame from the anchor."""
    rec = CallRecorder()
    for _ in range(3):
        rec.add_patient_frame(ulaw_frame(), response_anchor_ms=500)

    assert rec.patient.duration_ms == pytest.approx(560.0)  # 500 + 3*20
    assert rec.patient.audio_ms == pytest.approx(60.0)


def test_a_new_response_anchor_restarts_the_cursor():
    rec = CallRecorder()
    rec.add_patient_frame(ulaw_frame(), response_anchor_ms=0)
    rec.add_patient_frame(ulaw_frame(), response_anchor_ms=5000)

    assert rec.patient.duration_ms == pytest.approx(5020.0)
    assert rec.patient.audio_ms == pytest.approx(40.0)  # the gap is not audio


def test_tracks_stay_separate():
    rec = CallRecorder()
    rec.add_agent_frame(ulaw_frame(), 0)
    rec.add_patient_frame(ulaw_frame(), response_anchor_ms=1000)

    assert rec.agent.audio_ms == pytest.approx(20.0)
    assert rec.patient.audio_ms == pytest.approx(20.0)
    assert rec.agent.duration_ms == pytest.approx(20.0)
    assert rec.patient.duration_ms == pytest.approx(1020.0)


def test_simultaneous_speech_is_preserved_on_both_tracks():
    """Overlap is the thing a mixed-down single track would destroy."""
    rec = CallRecorder()
    rec.add_agent_frame(ulaw_frame(), 1000)
    rec.add_patient_frame(ulaw_frame(), response_anchor_ms=1000)

    agent = samples_of(rec.agent.render(1020))
    patient = samples_of(rec.patient.render(1020))

    at = SAMPLE_RATE_HZ * 1000 // 1000
    assert agent[at] != 0 and patient[at] != 0, "both speakers must be audible at 1000 ms"


def test_barge_in_removes_only_the_undelivered_tail():
    rec = CallRecorder()
    for _ in range(10):
        rec.add_patient_frame(ulaw_frame(), response_anchor_ms=1000)
    assert rec.patient.duration_ms == pytest.approx(1200.0)

    rec.truncate_patient(heard_ms=60)  # Twilio played 60 ms before the cut-in

    assert rec.patient.duration_ms == pytest.approx(1060.0)
    assert rec.truncated_ms == pytest.approx(140.0)


def test_truncation_without_an_active_response_is_a_no_op():
    rec = CallRecorder()
    rec.truncate_patient(heard_ms=100)
    assert rec.truncated_ms == 0.0


# --- WAV output --------------------------------------------------------------

def build_conversation() -> CallRecorder:
    """Agent speaks, gap, patient replies, overlap, silence."""
    rec = CallRecorder()
    rec.add_agent_frame(speech_like(), 0)
    rec.add_agent_frame(speech_like(), 20)
    rec.add_patient_frame(speech_like(), response_anchor_ms=1000)
    rec.add_patient_frame(speech_like(), response_anchor_ms=1000)
    rec.add_agent_frame(speech_like(), 1020)  # overlap with the patient
    return rec


def test_write_produces_all_three_wav_files(tmp_path):
    result = build_conversation().write(tmp_path / "audio")

    assert set(result.written) == {"agent", "patient", "combined"}
    for path in result.written.values():
        assert path.exists() and path.stat().st_size > 0


def test_mono_masters_are_16_bit_8khz(tmp_path):
    result = build_conversation().write(tmp_path / "audio")

    for name in ("agent", "patient"):
        info = read_wav(result.written[name])
        assert info["channels"] == 1
        assert info["sampwidth"] == 2
        assert info["framerate"] == SAMPLE_RATE_HZ


def test_combined_is_two_channel_at_the_same_rate_and_depth(tmp_path):
    """Stereo is the only difference from the mono masters -- no resampling,
    no requantisation, so nothing is lost relative to what the call carried."""
    result = build_conversation().write(tmp_path / "audio")
    info = read_wav(result.written["combined"])

    assert info["channels"] == 2
    assert info["sampwidth"] == 2
    assert info["framerate"] == SAMPLE_RATE_HZ


def test_all_three_files_share_one_timeline_length(tmp_path):
    result = build_conversation().write(tmp_path / "audio")

    lengths = {name: read_wav(path)["frames"] for name, path in result.written.items()}
    assert lengths["agent"] == lengths["patient"] == lengths["combined"]


def test_combined_carries_agent_on_the_left_and_patient_on_the_right(tmp_path):
    rec = CallRecorder()
    rec.add_agent_frame(ulaw_frame(), 0)
    rec.add_patient_frame(ulaw_frame(), response_anchor_ms=1000)
    result = rec.write(tmp_path / "audio")

    stereo = samples_of(read_wav(result.written["combined"])["pcm"])
    left, right = stereo[0::2], stereo[1::2]

    assert left[0] != 0 and right[0] == 0            # agent only, at 0 ms
    assert left[8000] == 0 and right[8000] != 0      # patient only, at 1000 ms


def test_written_duration_matches_the_conversation(tmp_path):
    result = build_conversation().write(tmp_path / "audio")

    assert result.combined_ms == pytest.approx(1040.0)
    assert result.agent_ms == pytest.approx(1040.0)
    assert result.patient_ms == pytest.approx(1040.0)


def test_no_artificial_time_compression(tmp_path):
    """A 5 second call must produce 5 seconds of audio, not 80 ms of frames."""
    rec = CallRecorder()
    rec.add_agent_frame(speech_like(), 0)
    rec.add_agent_frame(speech_like(), 5000)
    result = rec.write(tmp_path / "audio")

    assert result.combined_ms == pytest.approx(5020.0)
    assert read_wav(result.written["agent"])["frames"] == SAMPLE_RATE_HZ * 5020 // 1000


def test_output_is_byte_for_byte_deterministic(tmp_path):
    first = build_conversation().write(tmp_path / "one")
    second = build_conversation().write(tmp_path / "two")

    for name in first.written:
        assert first.written[name].read_bytes() == second.written[name].read_bytes()


def test_no_temp_files_survive(tmp_path):
    build_conversation().write(tmp_path / "audio")
    assert [p.name for p in (tmp_path / "audio").iterdir() if p.suffix == ".tmp"] == []


# --- degenerate cases ---------------------------------------------------------

def test_a_call_with_no_audio_writes_nothing_and_does_not_raise(tmp_path):
    result = CallRecorder().write(tmp_path / "audio")

    assert result.written == {}
    assert result.any_audio is False
    assert not (tmp_path / "audio").exists()


def test_a_one_sided_call_still_produces_all_three_files(tmp_path):
    rec = CallRecorder()
    rec.add_agent_frame(speech_like(), 0)
    result = rec.write(tmp_path / "audio")

    assert set(result.written) == {"agent", "patient", "combined"}
    assert set(samples_of(read_wav(result.written["patient"])["pcm"])) == {0}


def test_empty_frames_are_ignored():
    rec = CallRecorder()
    rec.add_agent_frame(b"", 0)
    rec.add_patient_frame(b"", 0)
    assert not rec.has_audio


def test_a_disabled_recorder_captures_nothing(tmp_path):
    rec = CallRecorder(enabled=False)
    rec.add_agent_frame(speech_like(), 0)

    assert not rec.has_audio
    assert rec.write(tmp_path / "audio").written == {}


# --- error containment --------------------------------------------------------

def test_a_bad_frame_is_counted_and_swallowed():
    """Recording must never be able to break a live call."""
    rec = CallRecorder()
    rec.add_agent_frame("not bytes", 0)  # type: ignore[arg-type]

    assert rec.failures == 1
    assert not rec.has_audio


def test_a_write_failure_is_swallowed(tmp_path, monkeypatch):
    rec = CallRecorder()
    rec.add_agent_frame(speech_like(), 0)

    def explode(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(recording, "_write_wav", explode)
    result = rec.write(tmp_path / "audio")

    assert result.written == {}
    assert rec.failures == 1


def test_recording_module_holds_no_allowlist_or_secrets():
    import inspect

    source = inspect.getsource(recording)
    assert "8054398008" not in source
    assert "Authorization" not in source
