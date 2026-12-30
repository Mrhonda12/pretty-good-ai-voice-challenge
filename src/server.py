"""FastAPI application: the endpoints Twilio talks to.

Three routes:

* ``GET  /health``        -- liveness, mode, and per-call counters.
* ``POST /twiml``         -- Twilio fetches this when the call connects; the
                             response tells it to open a media stream to us.
* ``WS   /media-stream``  -- the call's audio, bidirectional.

**Operating modes.** ``AppState.mode`` is explicit because the alternative bit
us: the first two live calls hit a server whose ``stream_handler`` was ``None``,
silently fell through to the diagnostic drain, and produced 2815 and 5677
discarded frames with no relay, no model, and no transcript. There is now no
implicit fallback -- a server with no handler *refuses* the stream loudly
instead of quietly swallowing a real call.

The app holds no allowlist and dials nothing. ``src.orchestrator`` owns call
lifecycle and ``src.safety`` owns authorisation.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect

from src.channels import WebSocketChannel
from src.telephony import build_stream_twiml

log = logging.getLogger(__name__)

TWIML_CONTENT_TYPE = "text/xml"

MODE_PRODUCTION = "production"
MODE_DIAGNOSTIC = "diagnostic-drain"
MODE_UNCONFIGURED = "unconfigured"


@dataclass
class AppState:
    """Wiring the server needs, injected so tests can supply fakes.

    ``stream_handler`` runs a call once Twilio connects -- in production this is
    ``src.live_call.LiveStreamHandler``, which owns the OpenAI connection and
    the relay.

    ``diagnostic_drain`` must be requested deliberately. It reads and counts
    frames without relaying them, which is useful for proving a tunnel works
    and catastrophic if it happens during a call you meant to record.
    """

    stream_url: str = "wss://example.invalid/media-stream"
    #: Which scenario THIS process will run when Twilio connects. Surfaced on
    #: /health so a dialling process can refuse to dial a different one -- a
    #: stale server on the same port once served `smoke` while the operator
    #: believed they had started `appointment-new`, and a real call was billed
    #: against the wrong scenario.
    scenario_id: str | None = None
    build_id: str = ""
    greeting_pause_seconds: int = 0
    stream_handler: Callable[[WebSocket], Any] | None = None
    diagnostic_drain: bool = False

    active_streams: int = 0
    twiml_requests: int = 0
    streams_handled: int = 0
    frames_seen: int = 0
    events_seen: list[str] = field(default_factory=list)

    @property
    def mode(self) -> str:
        if self.diagnostic_drain:
            return MODE_DIAGNOSTIC
        if self.stream_handler is not None:
            return MODE_PRODUCTION
        return MODE_UNCONFIGURED


def build_identifier() -> str:
    """Short git commit for this checkout, or "unknown".

    Read straight out of .git rather than shelling out to git: no subprocess,
    no PATH lookup, nothing to inject, and it works when git is absent.
    """
    try:
        git_dir = Path(__file__).resolve().parent.parent / ".git"
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            ref = head.partition(" ")[2].strip()
            sha = (git_dir / ref).read_text(encoding="utf-8").strip()
        else:
            sha = head
        return sha[:12] or "unknown"
    except Exception:
        return "unknown"


def create_app(state: AppState | None = None) -> FastAPI:
    app = FastAPI(title="Synthetic Patient Voice Caller", version="0.3.0")
    app.state.caller = state or AppState()

    @app.get("/health")
    async def health() -> dict[str, Any]:
        s: AppState = app.state.caller
        # A healthy HTTP response alone proves only that FastAPI answered.
        # Readiness also requires production mode, a wired relay, matching
        # scenario and stream URL. The counters below help locate missing
        # /twiml requests versus a stream that reached this process.
        return {
            "status": "ok",
            "mode": s.mode,
            "relay_wired": s.stream_handler is not None,
            "scenario_id": s.scenario_id,
            "build_id": s.build_id or build_identifier(),
            "active_streams": s.active_streams,
            "streams_handled": s.streams_handled,
            "twiml_requests": s.twiml_requests,
            "stream_url": s.stream_url,
        }

    @app.api_route("/twiml", methods=["GET", "POST"])
    async def twiml(request: Request) -> Response:
        """Return the TwiML that connects call audio to our WebSocket.

        Twilio POSTs here by default but will GET it if misconfigured, so we
        accept both rather than returning a 405 that shows up as a silent
        failed call.
        """
        s: AppState = app.state.caller
        s.twiml_requests += 1
        if s.mode == MODE_UNCONFIGURED:
            # Loud, because this is exactly the state that wasted two live calls.
            log.error(
                "TwiML requested but no relay is wired (mode=%s). The resulting "
                "call would carry no audio.", s.mode,
            )
        log.info(
            "TwiML requested by %s (mode=%s)",
            request.client.host if request.client else "unknown",
            s.mode,
        )
        xml = build_stream_twiml(s.stream_url, s.greeting_pause_seconds)
        return Response(content=xml, media_type=TWIML_CONTENT_TYPE)

    @app.websocket("/media-stream")
    async def media_stream(websocket: WebSocket) -> None:
        s: AppState = app.state.caller
        await websocket.accept()
        s.active_streams += 1
        s.streams_handled += 1
        log.info(
            "Twilio media stream connected (mode=%s, active=%d)", s.mode, s.active_streams
        )

        try:
            if s.diagnostic_drain:
                log.warning(
                    "DIAGNOSTIC DRAIN active: frames will be counted and discarded, "
                    "not relayed. No transcript or recording will be produced."
                )
                await diagnostic_drain_handler(websocket, s)
            elif s.stream_handler is not None:
                await s.stream_handler(websocket)
            else:
                # No silent fallback. A real call reaching this branch is a
                # misconfiguration, and pretending to work costs money.
                log.error(
                    "Media stream connected but no relay is wired and diagnostic "
                    "drain was not requested. Closing the stream immediately."
                )
                await websocket.close(code=1011)
        except WebSocketDisconnect:
            log.info("Twilio media stream disconnected.")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Media stream handler failed.")
        finally:
            s.active_streams -= 1
            log.info("Media stream closed (active=%d)", s.active_streams)

    return app


async def diagnostic_drain_handler(websocket: WebSocket, state: AppState) -> None:
    """Count and discard frames. **Never** the default.

    Exists only to prove the tunnel and the Twilio handshake work without a
    realtime session or an API key. Enabled by ``--serve --diagnostic-drain``.
    """
    channel = WebSocketChannel(websocket)
    while True:
        try:
            message = await channel.receive_json()
        except Exception:
            return
        event = message.get("event", "?")
        state.events_seen.append(event)
        if event == "media":
            state.frames_seen += 1
        elif event == "stop":
            log.info(
                "Diagnostic drain saw stop after %d frames (NO relay ran).",
                state.frames_seen,
            )
            return


# NOTE: there is deliberately no module-level ``app`` here.
#
# ``uvicorn src.server:app`` previously served an AppState with no handler,
# which is how two live calls ended up in the drain. The production ASGI
# entrypoint is ``src.asgi:app``, which builds a fully wired application and
# refuses to start if configuration is incomplete.
