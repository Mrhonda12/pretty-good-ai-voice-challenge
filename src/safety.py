"""Outbound-call safety guard.

This module is the ONLY place in the codebase permitted to authorise a phone
call.  Every code path that dials must go through :func:`assert_call_allowed`.

Design rule: fail closed.  Anything we cannot parse into an unambiguous E.164
number is rejected, even if it "looks" close to the assessment number.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

# The one and only number this program may dial.  Hardcoded on purpose --
# it is deliberately NOT read from the environment or the command line.
ASSESSMENT_NUMBER = "+18054398008"

ALLOWED_DESTINATIONS: frozenset[str] = frozenset({ASSESSMENT_NUMBER})


class DestinationNotAllowed(RuntimeError):
    """Raised when a call was attempted to any number outside the allowlist."""


class CallBudgetExceeded(RuntimeError):
    """Raised when a run tries to place more calls than its configured cap."""


def normalize_e164(raw: str | None) -> str:
    """Normalise a US phone number to E.164, or raise ``ValueError``.

    Accepts the shapes a human or a config file realistically produces::

        +1 805 439 8008 / (805) 439-8008 / 805-439-8008 / 18054398008

    Rejects anything else.  Note the asymmetry: if the caller wrote an explicit
    ``+`` we honour it as a full international number and refuse to guess a
    country code, so ``+448054398008`` can never be normalised into the US
    assessment number by accident.
    """
    if not isinstance(raw, str):
        raise ValueError(f"phone number must be a string, got {type(raw).__name__}")

    candidate = raw.strip()
    if not candidate:
        raise ValueError("phone number is empty")

    had_plus = candidate.startswith("+")
    digits = re.sub(r"\D", "", candidate)

    if not digits:
        raise ValueError(f"no digits in phone number: {raw!r}")

    if had_plus:
        # Explicit international form -- take it literally, no inference.
        if len(digits) != 11 or not digits.startswith("1"):
            raise ValueError(f"not a US E.164 number: {raw!r}")
        return "+" + digits

    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits

    raise ValueError(f"cannot parse as a US phone number: {raw!r}")


def is_allowed(raw: str | None) -> bool:
    """True only if ``raw`` normalises to a number on the allowlist."""
    try:
        return normalize_e164(raw) in ALLOWED_DESTINATIONS
    except ValueError:
        return False


def assert_call_allowed(raw: str | None) -> str:
    """Return the normalised destination, or raise :class:`DestinationNotAllowed`.

    Call this immediately before every outbound dial.
    """
    try:
        number = normalize_e164(raw)
    except ValueError as exc:
        raise DestinationNotAllowed(
            f"Refusing to dial an unparseable destination ({raw!r}): {exc}"
        ) from exc

    if number not in ALLOWED_DESTINATIONS:
        raise DestinationNotAllowed(
            f"Refusing to dial {number}. This program may only call "
            f"{ASSESSMENT_NUMBER} (the assessment line)."
        )

    log.info("Destination %s passed the allowlist check.", number)
    return number


@dataclass
class CallBudget:
    """Caps how many calls a single run may place, and how long each may last.

    Guards against the two expensive failure modes: a retry loop hammering the
    assessment line, and a call that never hangs up.
    """

    max_calls: int
    max_call_seconds: int
    _placed: int = 0

    def reserve(self) -> int:
        """Claim one call from the budget; returns the 1-based call index."""
        if self._placed >= self.max_calls:
            raise CallBudgetExceeded(
                f"Already placed {self._placed} call(s); limit for this run is "
                f"{self.max_calls}. Re-run explicitly if that was intended."
            )
        self._placed += 1
        log.info("Call budget: reserved %d of %d.", self._placed, self.max_calls)
        return self._placed

    @property
    def placed(self) -> int:
        return self._placed

    @property
    def remaining(self) -> int:
        return max(0, self.max_calls - self._placed)


# --- Authorisation tokens ---------------------------------------------------
#
# ``assert_call_allowed`` returns a plain string, which is convenient but easy
# to bypass: any caller could skip it and pass a raw number straight to Twilio.
# ``authorize_call`` instead returns a :class:`CallAuthorization` stamped with a
# module-private sentinel. Dialling code demands one of these and asks
# :func:`is_valid_authorization` to check the stamp, so a hand-built token is
# rejected. The allowlist itself is still checked in exactly one place.

_ISSUER = object()
"""Module-private sentinel. Only code in this file can stamp an authorisation."""


@dataclass(frozen=True)
class CallAuthorization:
    """Proof that a destination passed the allowlist check in this module."""

    destination: str
    issuer: object = field(default=None, repr=False, compare=False)

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return self.destination


def authorize_call(raw: str | None) -> CallAuthorization:
    """Validate ``raw`` against the allowlist and return a stamped authorisation."""
    return CallAuthorization(destination=assert_call_allowed(raw), issuer=_ISSUER)


def is_valid_authorization(auth: object) -> bool:
    """True only for an authorisation this module issued for an allowed number."""
    return (
        isinstance(auth, CallAuthorization)
        and auth.issuer is _ISSUER
        and auth.destination in ALLOWED_DESTINATIONS
    )


def require_authorization(auth: object) -> str:
    """Return the destination from a valid authorisation, else raise."""
    if not is_valid_authorization(auth):
        raise DestinationNotAllowed(
            "Outbound call attempted without a valid authorisation from "
            "src.safety. Call authorize_call() to obtain one."
        )
    return auth.destination  # type: ignore[union-attr]
