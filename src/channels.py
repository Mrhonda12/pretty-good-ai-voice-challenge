"""Duplex JSON message channels.

Both legs of the relay -- Twilio's media stream and OpenAI's realtime socket --
are "send JSON, receive JSON, eventually close". Hiding each behind the same
:class:`DuplexChannel` protocol is what makes the relay testable without a
network: the mock providers in ``src.mocks`` are just another implementation.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Protocol, runtime_checkable

from src.errors import ChannelClosed, ProtocolError

log = logging.getLogger(__name__)


@runtime_checkable
class DuplexChannel(Protocol):
    """A bidirectional stream of JSON objects."""

    async def send_json(self, payload: dict[str, Any]) -> None: ...

    async def receive_json(self) -> dict[str, Any]:
        """Return the next message, or raise :class:`ChannelClosed`."""
        ...

    async def close(self) -> None: ...


def parse_message(raw: str | bytes) -> dict[str, Any]:
    """Decode a text frame into a dict, or raise :class:`ProtocolError`.

    Peers occasionally send malformed frames (truncated writes, keepalives,
    JSON arrays). We refuse them explicitly rather than letting a ``TypeError``
    surface three layers deeper.
    """
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"frame was not valid UTF-8: {exc}") from exc

    try:
        message = json.loads(raw)
    except json.JSONDecodeError as exc:
        preview = raw[:120] if isinstance(raw, str) else repr(raw)[:120]
        raise ProtocolError(f"frame was not valid JSON ({exc}): {preview!r}") from exc

    if not isinstance(message, dict):
        raise ProtocolError(f"expected a JSON object, got {type(message).__name__}")
    return message


class WebSocketChannel:
    """Adapts a FastAPI/Starlette ``WebSocket`` (the Twilio-facing server leg)."""

    def __init__(self, websocket: Any, name: str = "twilio") -> None:
        self._ws = websocket
        self._name = name
        self._closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self._closed:
            raise ChannelClosed(f"{self._name} channel already closed")
        try:
            await self._ws.send_text(json.dumps(payload))
        except Exception as exc:  # starlette raises a variety of types on disconnect
            self._closed = True
            raise ChannelClosed(f"{self._name} send failed: {exc}") from exc

    async def receive_json(self) -> dict[str, Any]:
        if self._closed:
            raise ChannelClosed(f"{self._name} channel already closed")
        try:
            raw = await self._ws.receive_text()
        except Exception as exc:
            self._closed = True
            raise ChannelClosed(f"{self._name} receive failed: {exc}") from exc
        return parse_message(raw)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._ws.close()
        except Exception:  # pragma: no cover - already gone
            pass


class ClientWebSocketChannel:
    """Adapts a ``websockets`` client connection (the OpenAI-facing leg)."""

    def __init__(self, connection: Any, name: str = "openai") -> None:
        self._conn = connection
        self._name = name
        self._closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self._closed:
            raise ChannelClosed(f"{self._name} channel already closed")
        try:
            await self._conn.send(json.dumps(payload))
        except Exception as exc:
            self._closed = True
            raise ChannelClosed(f"{self._name} send failed: {exc}") from exc

    async def receive_json(self) -> dict[str, Any]:
        if self._closed:
            raise ChannelClosed(f"{self._name} channel already closed")
        try:
            raw = await self._conn.recv()
        except Exception as exc:
            self._closed = True
            raise ChannelClosed(f"{self._name} receive failed: {exc}") from exc
        return parse_message(raw)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._conn.close()
        except Exception:  # pragma: no cover
            pass


class InMemoryChannel:
    """An in-process channel pair, used by the mock providers and by tests.

    ``outbox`` records everything the relay sent, so assertions can inspect the
    exact protocol messages that would have gone over the wire.
    """

    def __init__(self, name: str = "mock") -> None:
        self.name = name
        self.outbox: list[dict[str, Any]] = []
        self._inbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._closed = False

    # --- relay-facing side (the DuplexChannel protocol) ---

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self._closed:
            raise ChannelClosed(f"{self.name} channel already closed")
        self.outbox.append(payload)

    async def receive_json(self) -> dict[str, Any]:
        message = await self._inbox.get()
        if message is None:
            raise ChannelClosed(f"{self.name} channel closed by peer")
        return message

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self._inbox.put(None)

    # --- test-facing side ---

    def feed(self, message: dict[str, Any]) -> None:
        """Queue a message for the relay to receive."""
        self._inbox.put_nowait(message)

    def disconnect(self) -> None:
        """Simulate the peer vanishing mid-call."""
        self._closed = True
        self._inbox.put_nowait(None)

    def sent_events(self, event: str, key: str = "event") -> list[dict[str, Any]]:
        return [m for m in self.outbox if m.get(key) == event]

    @property
    def closed(self) -> bool:
        return self._closed
