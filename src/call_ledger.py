"""Persistent live-call ledger.

``safety.CallBudget`` is per-process, so it resets every time ``run.py`` starts.
That is fine as a within-run guard and useless as a repeat-dial guard: two
consecutive launches happily place two calls. This module is the durable half.

Design notes:

* State lives in a gitignored ``runtime/state/`` directory, as JSON so a human
  can read and hand-edit it when something goes wrong.
* Destinations are recorded as a truncated SHA-256, not in the clear. The
  ledger is a debugging artifact; it should not become a place phone numbers
  accumulate.
* Writes are atomic (temp file + ``os.replace``) and serialised by an exclusive
  lock file, so two processes racing cannot lose an entry and thereby permit an
  extra call.
* The clock is injectable so cooldown behaviour is testable without sleeping.

This module does **not** decide *where* a call may go -- ``src.safety`` remains
the only allowlist authority. The ledger only decides *whether another call may
happen right now*.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

DEFAULT_STATE_DIR = Path("runtime") / "state"
LEDGER_FILENAME = "live_calls.json"

#: Minimum gap between two live calls, in seconds. Guards the "ran it twice by
#: reflex" mistake that per-process budgets cannot see.
DEFAULT_COOLDOWN_SECONDS = 120

#: Ceiling on live calls in a rolling window. The challenge needs ~10 calls, so
#: this sits above that but well below "something is looping".
DEFAULT_MAX_CALLS = 15
DEFAULT_WINDOW_SECONDS = 24 * 3600

#: How long a lock file may exist before we treat it as abandoned by a crash.
LOCK_STALE_SECONDS = 30
LOCK_POLL_SECONDS = 0.05
LOCK_WAIT_SECONDS = 5.0


class LiveBudgetExceeded(RuntimeError):
    """Raised when the persistent ledger refuses another live call."""


def hash_destination(destination: str) -> str:
    """Stable, non-reversible identifier for a phone number."""
    return hashlib.sha256(destination.encode("utf-8")).hexdigest()[:16]


@dataclass
class LedgerEntry:
    at: str
    destination_hash: str
    scenario_id: str
    call_sid: str | None = None
    note: str = ""

    @property
    def timestamp(self) -> float:
        return datetime.fromisoformat(self.at).timestamp()


class _FileLock:
    """Cross-platform exclusive lock via ``O_CREAT | O_EXCL``.

    Chosen over ``fcntl``/``msvcrt`` because it behaves identically on both
    platforms and the contention here is two CLI invocations, not a hot path.
    """

    def __init__(self, path: Path, *, wait: float = LOCK_WAIT_SECONDS) -> None:
        self.path = path
        self.wait = wait
        self._fd: int | None = None

    def __enter__(self) -> "_FileLock":
        deadline = time.monotonic() + self.wait
        while True:
            try:
                self._fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self._fd, str(os.getpid()).encode("ascii"))
                return self
            except FileExistsError:
                if self._break_if_stale():
                    continue
                if time.monotonic() >= deadline:
                    raise LiveBudgetExceeded(
                        f"could not acquire the call ledger lock at {self.path} "
                        f"within {self.wait}s; another run.py may be dialling"
                    )
                time.sleep(LOCK_POLL_SECONDS)
            except OSError as exc:  # pragma: no cover - unusual filesystem state
                if exc.errno != errno.EEXIST:
                    raise

    def _break_if_stale(self) -> bool:
        try:
            age = time.time() - self.path.stat().st_mtime
        except FileNotFoundError:
            return True
        if age > LOCK_STALE_SECONDS:
            log.warning("Breaking stale ledger lock (%.0fs old): %s", age, self.path)
            self.path.unlink(missing_ok=True)
            return True
        return False

    def __exit__(self, *exc_info) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        self.path.unlink(missing_ok=True)


@dataclass
class LiveCallLedger:
    """Durable record of live calls, with a cooldown and a rolling cap."""

    path: Path
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    max_calls: int = DEFAULT_MAX_CALLS
    window_seconds: float = DEFAULT_WINDOW_SECONDS
    clock: Callable[[], float] = time.time
    _entries_cache: list[LedgerEntry] | None = field(default=None, init=False, repr=False)

    # --- persistence --------------------------------------------------------

    @property
    def lock_path(self) -> Path:
        return self.path.with_suffix(self.path.suffix + ".lock")

    def _read(self) -> list[LedgerEntry]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            # A corrupt ledger must fail closed: we cannot prove a call is safe.
            raise LiveBudgetExceeded(
                f"call ledger at {self.path} is unreadable ({exc}). Inspect or "
                "delete it deliberately before dialling again."
            ) from exc
        return [LedgerEntry(**item) for item in raw.get("calls", [])]

    def _write(self, entries: list[LedgerEntry]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "note": "Live outbound calls. Destinations are hashed, not stored in the clear.",
            "calls": [asdict(entry) for entry in entries],
        }
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(temp, self.path)  # atomic on both POSIX and Windows

    def entries(self) -> list[LedgerEntry]:
        return self._read()

    # --- policy -------------------------------------------------------------

    def _recent(self, entries: list[LedgerEntry], now: float) -> list[LedgerEntry]:
        return [e for e in entries if now - e.timestamp <= self.window_seconds]

    def seconds_until_ready(self, now: float | None = None) -> float:
        """How long until the cooldown expires. 0 means ready."""
        now = self.clock() if now is None else now
        entries = self._read()
        if not entries:
            return 0.0
        newest = max(e.timestamp for e in entries)
        return max(0.0, self.cooldown_seconds - (now - newest))

    def check(self, now: float | None = None) -> None:
        """Raise :class:`LiveBudgetExceeded` if a call must not happen now."""
        now = self.clock() if now is None else now
        entries = self._read()

        if entries:
            newest = max(e.timestamp for e in entries)
            elapsed = now - newest
            if elapsed < self.cooldown_seconds:
                remaining = self.cooldown_seconds - elapsed
                raise LiveBudgetExceeded(
                    f"a live call was placed {elapsed:.0f}s ago; the cooldown is "
                    f"{self.cooldown_seconds:.0f}s. Wait {remaining:.0f}s more, or "
                    f"edit {self.path} deliberately."
                )

        recent = self._recent(entries, now)
        if len(recent) >= self.max_calls:
            raise LiveBudgetExceeded(
                f"{len(recent)} live call(s) already placed in the last "
                f"{self.window_seconds / 3600:.0f}h; the cap is {self.max_calls}."
            )

    def reserve(
        self,
        destination: str,
        scenario_id: str,
        *,
        call_sid: str | None = None,
        note: str = "",
        now: float | None = None,
    ) -> LedgerEntry:
        """Check policy and append an entry, atomically under the lock.

        Returns the recorded entry. Raises before recording if policy forbids.
        """
        now = self.clock() if now is None else now
        self.path.parent.mkdir(parents=True, exist_ok=True)

        with _FileLock(self.lock_path):
            self.check(now)
            entries = self._read()
            entry = LedgerEntry(
                at=datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
                destination_hash=hash_destination(destination),
                scenario_id=scenario_id,
                call_sid=call_sid,
                note=note,
            )
            entries.append(entry)
            self._write(entries)

        log.info(
            "Live call recorded in the persistent ledger (%s, scenario=%s, sid=%s).",
            entry.at,
            scenario_id,
            call_sid or "pending",
        )
        return entry

    def attach_call_sid(self, entry: LedgerEntry, call_sid: str) -> None:
        """Backfill the Twilio SID once dialling returns it."""
        with _FileLock(self.lock_path):
            entries = self._read()
            for candidate in entries:
                if candidate.at == entry.at and candidate.call_sid is None:
                    candidate.call_sid = call_sid
                    break
            self._write(entries)
        # A pending entry can remain after a crash or a failed dial response.
        # A missing SID alone is not proof that no call reached the carrier.
        entry.call_sid = call_sid


def default_ledger(
    state_dir: Path | None = None,
    *,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    max_calls: int = DEFAULT_MAX_CALLS,
) -> LiveCallLedger:
    directory = state_dir or DEFAULT_STATE_DIR
    return LiveCallLedger(
        path=Path(directory) / LEDGER_FILENAME,
        cooldown_seconds=cooldown_seconds,
        max_calls=max_calls,
    )
