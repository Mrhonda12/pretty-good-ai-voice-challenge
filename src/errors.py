"""Shared exception hierarchy for the transport and relay layers.

``src.safety`` deliberately keeps its own exceptions independent of this tree:
an authorisation failure must never be swallowed by a generic
``except VoiceCallerError`` somewhere in the relay.
"""

from __future__ import annotations


class VoiceCallerError(RuntimeError):
    """Base class for recoverable transport/relay failures."""


class ChannelClosed(VoiceCallerError):
    """The far end of a duplex channel went away."""


class AudioFormatError(VoiceCallerError):
    """Audio did not match the negotiated codec, or a payload was unusable."""


class ProtocolError(VoiceCallerError):
    """A peer sent a message we cannot interpret."""


class RealtimeError(VoiceCallerError):
    """The realtime model reported an error event."""


class CallTimeout(VoiceCallerError):
    """A call exceeded its duration ceiling, or stalled with no audio."""
