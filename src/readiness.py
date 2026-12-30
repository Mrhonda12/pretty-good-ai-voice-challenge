"""Live-call readiness: is the serving path actually able to carry a call?

Three independent probes, each answering a different question:

1. **Local production health** -- is *our* server running, in production mode,
   with the relay wired, and pointing at the media-stream URL we expect?
2. **ngrok agent** -- does the agent's local API show exactly the tunnel we
   expect, HTTPS, forwarding to our port, with no ambiguous sibling?
3. **Public HTTPS loopback** -- can this machine reach its own public URL?

Probe 3 is the weakest signal and the noisiest. This Windows host cannot
complete a TLS handshake back to its own ngrok endpoint (``[SSL:
WRONG_VERSION_NUMBER]``), while Twilio reaches the same endpoint fine. Treating
that as "nothing is answering" blocks a call that would work.

So probe 3 is allowed to *degrade to a warning* -- but only for a recognised
local TLS handshake failure, and only when probes 1 and 2 both pass completely.
Every other failure, including any HTTP status error, fails closed.

Nothing here consults the call ledger or the per-process budget: a readiness
check is not a call.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

log = logging.getLogger(__name__)

NGROK_API_URL = "http://127.0.0.1:4040/api/tunnels"
DEFAULT_TIMEOUT = 10.0

#: Hostnames that count as "our own machine" when matching an ngrok upstream.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", ""})

#: Substrings that identify a *local* TLS handshake failure -- the client side
#: could not negotiate TLS at all, so no HTTP request was ever made. Kept
#: deliberately narrow: anything not listed here fails closed.
LOCAL_TLS_FAILURE_MARKERS = (
    "wrong_version_number",
    "wrong version number",
    "record layer failure",          # Windows Schannel wording
    "unexpected_eof_while_reading",
    "sslv3_alert_handshake_failure",
)

OK = "ok"
WARN = "warn"
FAIL = "fail"


class ReadinessError(RuntimeError):
    """Raised when a live call must not be attempted."""


@dataclass
class CheckOutcome:
    name: str
    severity: str
    detail: str
    extra: str = ""

    @property
    def passed(self) -> bool:
        return self.severity in (OK, WARN)

    @property
    def marker(self) -> str:
        return {OK: " ok ", WARN: "WARN", FAIL: "FAIL"}[self.severity]


@dataclass
class ReadinessReport:
    checks: list[CheckOutcome] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return bool(self.checks) and all(c.passed for c in self.checks)

    @property
    def warnings(self) -> list[CheckOutcome]:
        return [c for c in self.checks if c.severity == WARN]

    @property
    def failures(self) -> list[CheckOutcome]:
        return [c for c in self.checks if c.severity == FAIL]

    def render(self) -> str:
        width = max((len(c.name) for c in self.checks), default=10)
        lines = []
        for check in self.checks:
            lines.append(f"  [{check.marker}] {check.name:<{width}}  {check.detail}")
            if check.extra:
                lines.append(f"  {'':<{width + 8}}{check.extra}")
        return "\n".join(lines)


# --- HTTP plumbing (injected so tests never touch the network) --------------


def http_get_json(url: str, timeout: float = DEFAULT_TIMEOUT) -> Any:
    """Fetch and parse JSON. Raises on transport error or non-2xx status."""
    import httpx

    response = httpx.get(url, timeout=timeout, follow_redirects=True)
    response.raise_for_status()
    return response.json()


Fetcher = Callable[..., Any]


def is_local_tls_failure(exc: BaseException) -> bool:
    """True only for a client-side TLS handshake failure.

    Walks the exception chain because httpx wraps ``ssl.SSLError`` in a
    ``ConnectError``. An HTTP status error is never a TLS failure, however its
    message reads.
    """
    import httpx

    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in seen:
        seen.append(current)
        if isinstance(current, httpx.HTTPStatusError):
            return False  # the handshake plainly succeeded
        current = current.__cause__ or current.__context__

    text = " | ".join(str(item) for item in seen).lower()
    return any(marker in text for marker in LOCAL_TLS_FAILURE_MARKERS)


# --- probe 1: local production health ---------------------------------------


def check_local_health(
    host: str,
    port: int,
    expected_stream_url: str,
    expected_scenario_id: str,
    *,
    fetch: Fetcher = http_get_json,
    timeout: float = DEFAULT_TIMEOUT,
) -> CheckOutcome:
    """Confirm our own server is up, in production mode, correctly wired, and
    running the scenario the caller is about to dial for.

    That last clause exists because "a production relay is listening" is not
    the same question as "the relay I just started is listening". A `--serve`
    that failed to bind (WinError 10048) leaves an *older* server owning the
    port; readiness passed, a real call was placed, and the stale process ran
    a different scenario against it.
    """
    name = "local production server"
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
    url = f"http://{probe_host}:{port}/health"

    try:
        body = fetch(url, timeout=timeout)
    except Exception as exc:
        return CheckOutcome(
            name, FAIL,
            f"no response from {url} ({type(exc).__name__}: {exc})",
            "Start it with:  python run.py --serve --scenario smoke",
        )

    if not isinstance(body, dict):
        return CheckOutcome(name, FAIL, f"{url} returned {type(body).__name__}, not an object")

    if body.get("status") != "ok":
        return CheckOutcome(name, FAIL, f"status={body.get('status')!r}, expected 'ok'")

    mode = body.get("mode")
    if mode != "production":
        return CheckOutcome(
            name, FAIL,
            f"mode={mode!r}, expected 'production'",
            "A call now would be answered and its audio discarded.",
        )

    if body.get("relay_wired") is not True:
        return CheckOutcome(name, FAIL, f"relay_wired={body.get('relay_wired')!r}, expected True")

    actual_stream = body.get("stream_url")
    if actual_stream != expected_stream_url:
        return CheckOutcome(
            name, FAIL,
            "stream_url mismatch",
            f"server says {actual_stream!r}, PUBLIC_BASE_URL implies {expected_stream_url!r}",
        )

    actual_scenario = body.get("scenario_id")
    if actual_scenario is None:
        return CheckOutcome(
            name, FAIL,
            "server does not report which scenario it is serving",
            "It predates the scenario check. Restart it: "
            f"python run.py --serve --scenario {expected_scenario_id}",
        )
    if actual_scenario != expected_scenario_id:
        return CheckOutcome(
            name, FAIL,
            f"serving scenario is {actual_scenario}; requested live-call scenario "
            f"is {expected_scenario_id}",
            "Restart the server with the requested scenario: "
            f"python run.py --serve --scenario {expected_scenario_id}   "
            "(if the port is already taken, stop the old server first)",
        )

    build = body.get("build_id") or "unknown"
    return CheckOutcome(
        name, OK,
        f"mode=production relay_wired=true scenario={actual_scenario} "
        f"port={port} build={build}",
    )


# --- probe 2: ngrok agent ----------------------------------------------------


def _upstream_matches(addr: str | None, port: int) -> bool:
    """Does an ngrok ``config.addr`` point at our local server?

    The agent reports this as ``http://localhost:8080``, ``localhost:8080``, or
    bare ``8080`` depending on version and invocation.
    """
    if addr is None:
        return False
    text = str(addr).strip()
    if not text:
        return False

    if "://" in text:
        parsed = urlparse(text)
        host, actual_port = parsed.hostname or "", parsed.port
    elif ":" in text:
        host, _, port_text = text.rpartition(":")
        actual_port = int(port_text) if port_text.isdigit() else None
    elif text.isdigit():
        host, actual_port = "localhost", int(text)
    else:
        return False

    return actual_port == port and (host or "").lower() in LOCAL_HOSTS


def check_ngrok_agent(
    public_base_url: str,
    port: int,
    *,
    fetch: Fetcher = http_get_json,
    api_url: str = NGROK_API_URL,
    timeout: float = DEFAULT_TIMEOUT,
) -> CheckOutcome:
    """Confirm the agent is running the exact tunnel we expect."""
    name = "ngrok agent tunnel"
    expected = public_base_url.rstrip("/")

    try:
        body = fetch(api_url, timeout=timeout)
    except Exception as exc:
        return CheckOutcome(
            name, FAIL,
            f"ngrok local API unreachable at {api_url} ({type(exc).__name__})",
            "Start the tunnel with:  ngrok http 8080",
        )

    if not isinstance(body, dict):
        return CheckOutcome(name, FAIL, "ngrok API returned an unexpected payload")

    tunnels = body.get("tunnels")
    if not isinstance(tunnels, list) or not tunnels:
        return CheckOutcome(name, FAIL, "ngrok is running but has no tunnels open")

    https_tunnels = [
        t for t in tunnels
        if isinstance(t, dict) and str(t.get("proto", "")).lower() == "https"
    ]
    if not https_tunnels:
        protos = sorted({str(t.get("proto")) for t in tunnels if isinstance(t, dict)})
        return CheckOutcome(
            name, FAIL,
            f"no HTTPS tunnel open (found: {', '.join(protos) or 'none'})",
            "Twilio requires TLS for media streams.",
        )

    ours = [t for t in https_tunnels if _upstream_matches(t.get("config", {}).get("addr"), port)]
    if not ours:
        addrs = sorted({str(t.get("config", {}).get("addr")) for t in https_tunnels})
        return CheckOutcome(
            name, FAIL,
            f"no HTTPS tunnel forwards to port {port}",
            f"tunnels point at: {', '.join(addrs)}",
        )

    urls = {str(t.get("public_url", "")).rstrip("/") for t in ours}
    if len(urls) > 1:
        return CheckOutcome(
            name, FAIL,
            f"{len(urls)} HTTPS tunnels forward to port {port}; which one Twilio "
            "would reach is ambiguous",
            f"found: {', '.join(sorted(urls))}",
        )

    actual = urls.pop()
    if actual != expected:
        return CheckOutcome(
            name, FAIL,
            "tunnel URL does not match PUBLIC_BASE_URL",
            f"ngrok serves {actual!r}, .env says {expected!r}",
        )

    return CheckOutcome(name, OK, f"{expected} -> localhost:{port}")


# --- probe 3: public HTTPS loopback -----------------------------------------


def check_public_loopback(
    public_base_url: str,
    *,
    fetch: Fetcher = http_get_json,
    timeout: float = DEFAULT_TIMEOUT,
    tolerate_local_tls_failure: bool = False,
) -> CheckOutcome:
    """Try to reach our own public URL from this machine.

    ``tolerate_local_tls_failure`` is set by the caller only when probes 1 and 2
    have already passed; it never applies on its own.
    """
    name = "public loopback HTTPS"
    url = f"{public_base_url.rstrip('/')}/health"

    try:
        body = fetch(url, timeout=timeout)
    except Exception as exc:
        if is_local_tls_failure(exc):
            if tolerate_local_tls_failure:
                return CheckOutcome(
                    name, WARN,
                    "local TLS handshake failure",
                    "(tunnel independently verified locally; this machine cannot "
                    "TLS-loopback to its own ngrok endpoint)",
                )
            return CheckOutcome(
                name, FAIL,
                "local TLS handshake failure, and the local checks above did not pass",
                "Fix the server/tunnel first; this warning is only tolerated when "
                "local health and the ngrok agent both verify.",
            )
        return CheckOutcome(
            name, FAIL,
            f"unreachable ({type(exc).__name__}: {exc})",
            "This is not a recognised local TLS failure, so it fails closed.",
        )

    if not isinstance(body, dict) or body.get("status") != "ok":
        return CheckOutcome(name, FAIL, f"/health returned {body!r}")
    if body.get("mode") != "production":
        return CheckOutcome(name, FAIL, f"public endpoint reports mode={body.get('mode')!r}")

    return CheckOutcome(name, OK, f"{url} reachable, mode=production")


# --- composite decision ------------------------------------------------------


def assess_readiness(
    public_base_url: str,
    server_host: str,
    server_port: int,
    expected_stream_url: str,
    expected_scenario_id: str,
    *,
    fetch: Fetcher = http_get_json,
    ngrok_api_url: str = NGROK_API_URL,
    timeout: float = DEFAULT_TIMEOUT,
) -> ReadinessReport:
    """Run all three probes and decide.

    Decision:

    * local health FAIL   -> not ready (fail closed). This includes the serving
      process running a different scenario than the one about to be dialled.
    * ngrok agent FAIL    -> not ready (fail closed)
    * both OK, public OK  -> ready
    * both OK, public fails with a recognised local TLS handshake error
                          -> ready, with a warning
    * anything else       -> not ready
    """
    report = ReadinessReport()

    local = check_local_health(
        server_host,
        server_port,
        expected_stream_url,
        expected_scenario_id,
        fetch=fetch,
        timeout=timeout,
    )
    report.checks.append(local)

    ngrok = check_ngrok_agent(
        public_base_url, server_port, fetch=fetch, api_url=ngrok_api_url, timeout=timeout
    )
    report.checks.append(ngrok)

    # The public endpoint is a third, distinct check. A recognised local TLS
    # loopback failure is a warning only when both earlier checks succeeded;
    # never disable certificate validation to make the warning disappear.
    locally_verified = local.severity == OK and ngrok.severity == OK

    public = check_public_loopback(
        public_base_url,
        fetch=fetch,
        timeout=timeout,
        tolerate_local_tls_failure=locally_verified,
    )
    report.checks.append(public)

    if report.ready:
        log.info("Live-call readiness: PASS (%d warning(s))", len(report.warnings))
    else:
        log.warning(
            "Live-call readiness: BLOCKED (%s)",
            "; ".join(f"{c.name}: {c.detail}" for c in report.failures),
        )
    return report
