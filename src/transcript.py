"""Transcript and event accumulation.

Two speakers, two sources:

* **agent** (the system under test) -- transcribed by the realtime API's
  ``input_audio_transcription`` on the audio we forward from Twilio.
* **patient** (us) -- the realtime model reports its own output transcript, so
  our side needs no separate speech recognition.

Both are stamped against a single monotonic call clock so the transcript lines
up with the recording for bug reports.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from src.models import TranscriptTurn

log = logging.getLogger(__name__)


class TranscriptRecorder:
    """Collects turns and raw protocol events for one call."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._start = clock()
        self.turns: list[TranscriptTurn] = []
        self.events: list[dict[str, Any]] = []
        self._patient_buffer: list[str] = []

    # --- clock ---

    def elapsed_ms(self) -> int:
        return int((self._clock() - self._start) * 1000)

    # --- turns ---

    def add_turn(self, speaker: str, text: str) -> TranscriptTurn | None:
        text = (text or "").strip()
        if not text:
            return None
        # This timestamp is the local clock when text is committed, not a
        # sample-level alignment with speech. For exact sound timing inspect
        # the WAV tracks built from the media timestamps and playback cursor.
        turn = TranscriptTurn(speaker=speaker, text=text, start_ms=self.elapsed_ms())
        self.turns.append(turn)
        log.info("[%6d ms] %-7s | %s", turn.start_ms, speaker, text)
        return turn

    def buffer_patient_text(self, fragment: str) -> None:
        """Accumulate streamed output-transcript deltas."""
        if fragment:
            self._patient_buffer.append(fragment)

    def flush_patient_text(self) -> TranscriptTurn | None:
        """Commit the buffered patient text as one turn."""
        text = "".join(self._patient_buffer).strip()
        self._patient_buffer.clear()
        return self.add_turn("patient", text) if text else None

    # --- raw events (kept for debugging, not shipped in the deliverable) ---

    def record_event(self, source: str, event_type: str, detail: Any = None) -> None:
        self.events.append(
            {
                "at_ms": self.elapsed_ms(),
                "source": source,
                "type": event_type,
                "detail": detail,
            }
        )

    # --- output ---

    def render(self, *, agent_label: str = "AGENT", patient_label: str = "PATIENT") -> str:
        lines = []
        for turn in self.turns:
            seconds, ms = divmod(turn.start_ms, 1000)
            minutes, seconds = divmod(seconds, 60)
            label = patient_label if turn.speaker == "patient" else agent_label
            lines.append(f"[{minutes:02d}:{seconds:02d}.{ms // 100}] {label}: {turn.text}")
        return "\n".join(lines) + ("\n" if lines else "")

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.render(), encoding="utf-8")
        log.info("Wrote transcript with %d turns to %s", len(self.turns), path)
        return path

    def write_events(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.events, indent=2), encoding="utf-8")
        return path

    @property
    def turn_count(self) -> int:
        return len(self.turns)
