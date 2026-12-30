"""Twilio call-status polling.

The first two live calls exposed why in-process completion signalling is not
enough: the relay ran in a *different process* from the one that dialled, so the
dialling process waited on an event nobody would ever set, and reported a
timeout for calls Twilio had marked Completed.

Twilio's own call resource is the authority on whether a call ended. Polling it
is correct regardless of which process handled the media stream.

The status fetcher is injected, so every test here runs without a network call.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Protocol

log = logging.getLogger(__name__)

# https://www.twilio.com/docs/voice/api/call-resource -- lifecycle statuses
PENDING_STATUSES = frozenset({"queued", "initiated", "ringing", "in-progress"})
TERMINAL_STATUSES = frozenset({"completed", "busy", "failed", "no-answer", "canceled"})

#: Terminal statuses that mean the call never actually connected.
UNANSWERED_STATUSES = frozenset({"busy", "failed", "no-answer", "canceled"})

DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_POLL_TIMEOUT = 300.0


def is_terminal(status: str | None) -> bool:
    return (status or "").lower() in TERMINAL_STATUSES


def is_pending(status: str | None) -> bool:
    return (status or "").lower() in PENDING_STATUSES


def was_answered(status: str | None) -> bool:
    return (status or "").lower() == "completed"


@dataclass
class CallOutcome:
    status: str
    duration_seconds: float | None
    polls: int
    timed_out: bool = False

    @property
    def answered(self) -> bool:
        return was_answered(self.status)


class StatusFetcher(Protocol):
    """Returns ``(status, duration_seconds)`` for a call SID."""

    async def __call__(self, call_sid: str) -> tuple[str, float | None]: ...


def twilio_status_fetcher(account_sid: str, auth_token: str) -> StatusFetcher:
    """Real fetcher. Reads the call resource; never modifies or creates one."""

    async def fetch(call_sid: str) -> tuple[str, float | None]:
        from twilio.rest import Client

        def _read() -> tuple[str, float | None]:
            client = Client(account_sid, auth_token)
            call = client.calls(call_sid).fetch()
            duration = None
            if getattr(call, "duration", None) not in (None, ""):
                try:
                    duration = float(call.duration)
                except (TypeError, ValueError):
                    duration = None
            return (call.status or "").lower(), duration

        # The Twilio SDK is synchronous; keep the event loop free while it waits.
        return await asyncio.to_thread(_read)

    return fetch


async def poll_until_terminal(
    call_sid: str,
    fetch: StatusFetcher,
    *,
    interval: float = DEFAULT_POLL_INTERVAL,
    timeout: float = DEFAULT_POLL_TIMEOUT,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] | None = None,
    on_status: Callable[[str], None] | None = None,
) -> CallOutcome:
    """Poll a call until it reaches a terminal status, or the timeout expires.

    Transient fetch errors are tolerated: a flaky API read must not be reported
    as a failed call when the call itself may be progressing normally.
    """
    import time as _time

    clock = monotonic or _time.monotonic
    deadline = clock() + timeout
    polls = 0
    last_status = "unknown"
    last_duration: float | None = None
    consecutive_errors = 0

    while True:
        polls += 1
        try:
            last_status, last_duration = await fetch(call_sid)
            consecutive_errors = 0
        except Exception as exc:
            consecutive_errors += 1
            log.warning("Call status fetch failed (%d in a row): %s", consecutive_errors, exc)
            # Unknown means status could not be confirmed, not that the call
            # ended. Check the provider-side record before considering a retry.
            if consecutive_errors >= 5:
                return CallOutcome("unknown", None, polls, timed_out=True)
            last_status = "unknown"

        if on_status is not None and last_status != "unknown":
            on_status(last_status)

        if is_terminal(last_status):
            log.info(
                "Call %s reached terminal status %r after %d poll(s).",
                call_sid, last_status, polls,
            )
            return CallOutcome(last_status, last_duration, polls)

        if clock() >= deadline:
            log.warning(
                "Stopped polling %s after %.0fs; last status was %r.",
                call_sid, timeout, last_status,
            )
            return CallOutcome(last_status, last_duration, polls, timed_out=True)

        await sleep(interval)


def describe(outcome: CallOutcome) -> str:
    """One-line human summary for the CLI."""
    if outcome.timed_out:
        return f"polling gave up; last known status was {outcome.status!r}"
    if outcome.answered:
        seconds = f"{outcome.duration_seconds:.0f}s" if outcome.duration_seconds else "unknown duration"
        return f"call completed ({seconds})"
    if outcome.status in UNANSWERED_STATUSES:
        return f"call did not connect: {outcome.status}"
    return f"call ended with status {outcome.status!r}"
