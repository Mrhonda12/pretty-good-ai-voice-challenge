"""Live WebSocket connection to the OpenAI Realtime GA endpoint.

Deliberately thin. This module knows how to *open a socket*; ``src.realtime``
owns the protocol (session shape, event names, truncation) and is not duplicated
here. The connection is handed back as a :class:`~src.channels.DuplexChannel`,
which is the same interface the mock peer satisfies -- so the relay cannot tell
a live session from a scripted one.

Nothing here is invoked during a mock run.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any

from src import realtime as rt
from src.channels import ClientWebSocketChannel
from src.errors import ChannelClosed, RealtimeError

log = logging.getLogger(__name__)

#: Seconds to wait for the WebSocket handshake before giving up.
CONNECT_TIMEOUT = 10.0

#: Seconds to wait for ``session.updated`` after sending ``session.update``.
SESSION_READY_TIMEOUT = 10.0


async def open_realtime_channel(
    api_key: str,
    model: str = rt.DEFAULT_MODEL,
    *,
    connect_timeout: float = CONNECT_TIMEOUT,
    safety_identifier: str | None = None,
) -> ClientWebSocketChannel:
    """Open the GA realtime WebSocket and wrap it as a duplex channel.

    Raises :class:`~src.errors.RealtimeError` on handshake failure or timeout,
    so a dead connection surfaces before we have a live phone call attached.
    """
    from websockets.asyncio.client import connect

    url = rt.realtime_url(model)
    headers = rt.build_connection_headers(api_key, safety_identifier=safety_identifier)

    # Log the URL and header *names* only. Values carry the bearer token.
    log.info("Opening realtime connection to %s (headers: %s)", url, sorted(headers))

    try:
        connection = await connect(
            url,
            additional_headers=headers,
            open_timeout=connect_timeout,
            # Telephony frames are tiny; a large buffer only adds latency.
            max_queue=64,
        )
    except asyncio.TimeoutError as exc:
        raise RealtimeError(
            f"realtime handshake timed out after {connect_timeout}s"
        ) from exc
    except Exception as exc:
        # websockets raises InvalidStatus for 401/403/404. Surface the class and
        # message but never the headers, which hold the key.
        raise RealtimeError(
            f"realtime connection failed ({type(exc).__name__}): {exc}"
        ) from exc

    log.info("Realtime connection established (model=%s).", model)
    return ClientWebSocketChannel(connection, name="openai")


async def await_session_ready(
    session: rt.RealtimeSession,
    *,
    timeout: float = SESSION_READY_TIMEOUT,
) -> dict[str, Any]:
    """Block until the model acknowledges our ``session.update``.

    Returns the ``session.updated`` payload. Any event that arrives first is
    discarded -- the API sends ``session.created`` on connect, before our
    update is applied, and acting on that would mean streaming audio into a
    session still configured with the wrong codec.
    """
    async def _wait() -> dict[str, Any]:
        while True:
            message = await session.receive()
            event_type = message.get("type")
            if event_type == rt.SESSION_UPDATED:
                return message
            log.debug("Awaiting session.updated, discarding %r", event_type)

    try:
        acknowledgement = await asyncio.wait_for(_wait(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise RealtimeError(
            f"model did not acknowledge session.update within {timeout}s"
        ) from exc
    except ChannelClosed as exc:
        raise RealtimeError(f"connection closed before session.updated: {exc}") from exc

    log.info("Realtime session acknowledged.")
    return acknowledgement


@asynccontextmanager
async def realtime_session(
    api_key: str,
    model: str,
    instructions: str,
    voice: str,
    *,
    connect_timeout: float = CONNECT_TIMEOUT,
    session_timeout: float = SESSION_READY_TIMEOUT,
):
    """Open a connection, configure the session, and guarantee cleanup.

    Yields ``(channel, session)``. The channel is closed on exit whether the
    call ended cleanly, raised, or was cancelled -- an orphaned realtime socket
    keeps billing.
    """
    channel = await open_realtime_channel(
        api_key, model, connect_timeout=connect_timeout
    )
    try:
        session = rt.RealtimeSession(channel)
        await session.configure(instructions, voice)
        await await_session_ready(session, timeout=session_timeout)
        yield channel, session
    finally:
        await channel.close()
        log.info("Realtime connection closed.")
