"""Live-call readiness.

The gate this replaces refused to dial whenever the machine could not reach its
own public URL. On this Windows host that TLS loopback always fails
(``[SSL: WRONG_VERSION_NUMBER]``) even though Twilio reaches the same endpoint
fine, so a correctly-running system was blocked.

The rule under test: a recognised *local* TLS handshake failure may degrade to a
warning, but only when the local server and the ngrok agent have both been
verified directly. Everything else fails closed.

No test here touches the network -- every probe takes an injected fetcher.
"""

import httpx
import pytest

from src import readiness
from src.readiness import (
    FAIL,
    OK,
    WARN,
    assess_readiness,
    check_local_health,
    check_ngrok_agent,
    check_public_loopback,
    is_local_tls_failure,
)

PUBLIC_URL = "https://craziness-agent-shamrock.ngrok-free.dev"
SCENARIO = "appointment-new"
STREAM_URL = "wss://craziness-agent-shamrock.ngrok-free.dev/media-stream"
PORT = 8080

HEALTHY = {
    "status": "ok",
    "mode": "production",
    "relay_wired": True,
    "scenario_id": SCENARIO,
    "build_id": "abc123def456",
    "active_streams": 0,
    "stream_url": STREAM_URL,
}

NGROK_OK = {
    "tunnels": [
        {
            "name": "command_line",
            "public_url": PUBLIC_URL,
            "proto": "https",
            "config": {"addr": "http://localhost:8080"},
        }
    ]
}


def fetcher(*, local=HEALTHY, ngrok=NGROK_OK, public=HEALTHY):
    """Route a URL to a canned response, or raise if the value is an exception."""

    def fetch(url, timeout=None):
        if "4040" in url:
            payload = ngrok
        elif url.startswith("http://127.0.0.1") or url.startswith("http://localhost"):
            payload = local
        else:
            payload = public
        if isinstance(payload, BaseException):
            raise payload
        if payload is None:
            raise httpx.ConnectError("connection refused")
        return payload

    return fetch


def tls_error():
    """The exact failure this machine produces on public loopback."""
    import ssl

    cause = ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")
    error = httpx.ConnectError("[SSL: WRONG_VERSION_NUMBER] wrong version number")
    error.__cause__ = cause
    return error


# --- TLS failure recognition -------------------------------------------------

def test_wrong_version_number_is_recognised_as_a_local_tls_failure():
    assert is_local_tls_failure(tls_error())


def test_schannel_record_layer_failure_is_recognised():
    assert is_local_tls_failure(httpx.ConnectError("schannel: record layer failure"))


def test_a_plain_connection_refusal_is_not_a_tls_failure():
    assert not is_local_tls_failure(httpx.ConnectError("connection refused"))


def test_a_dns_failure_is_not_a_tls_failure():
    assert not is_local_tls_failure(httpx.ConnectError("nodename nor servname provided"))


def test_an_http_status_error_is_never_a_tls_failure():
    """A 502 through the tunnel means the handshake plainly succeeded."""
    request = httpx.Request("GET", f"{PUBLIC_URL}/health")
    response = httpx.Response(502, request=request)
    error = httpx.HTTPStatusError("502 wrong version number", request=request, response=response)

    assert not is_local_tls_failure(error)


# --- probe 1: local production health ---------------------------------------

def test_local_health_passes_for_a_wired_production_server():
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetcher())
    assert outcome.severity == OK
    assert "mode=production" in outcome.detail


def test_local_health_fails_when_the_server_is_down():
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetcher(local=None))
    assert outcome.severity == FAIL
    assert "no response" in outcome.detail


def test_local_health_fails_for_a_diagnostic_drain_server():
    drain = dict(HEALTHY, mode="diagnostic-drain", relay_wired=False)
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetcher(local=drain))

    assert outcome.severity == FAIL
    assert "diagnostic-drain" in outcome.detail


def test_local_health_fails_when_the_relay_is_not_wired():
    unwired = dict(HEALTHY, relay_wired=False)
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetcher(local=unwired))

    assert outcome.severity == FAIL
    assert "relay_wired" in outcome.detail


def test_local_health_fails_on_a_stream_url_mismatch():
    """The server would tell Twilio to connect somewhere we are not."""
    wrong = dict(HEALTHY, stream_url="wss://some-other-tunnel.ngrok-free.dev/media-stream")
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetcher(local=wrong))

    assert outcome.severity == FAIL
    assert "stream_url" in outcome.detail


def test_local_health_fails_when_status_is_not_ok():
    outcome = check_local_health(
        "0.0.0.0", PORT, STREAM_URL, SCENARIO,
        fetch=fetcher(local=dict(HEALTHY, status="degraded")),
    )
    assert outcome.severity == FAIL


# --- the scenario-identity gate ---------------------------------------------

def test_local_health_fails_when_the_server_runs_a_different_scenario():
    """The bug this gate exists for.

    `--serve --scenario appointment-new` failed to bind (WinError 10048), an
    older server kept the port and kept answering /health, readiness passed on
    "a production relay is listening", and a real call was billed running the
    stale process's scenario.
    """
    stale = dict(HEALTHY, scenario_id="smoke")
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, "appointment-new", fetch=fetcher(local=stale))

    assert outcome.severity == FAIL
    assert "serving scenario is smoke" in outcome.detail
    assert "appointment-new" in outcome.detail
    assert "Restart the server" in outcome.extra


def test_local_health_fails_when_the_server_reports_no_scenario():
    """A server predating this field cannot prove what it is running."""
    old = dict(HEALTHY)
    del old["scenario_id"]
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetcher(local=old))

    assert outcome.severity == FAIL
    assert "does not report which scenario" in outcome.detail


def test_local_health_fails_when_scenario_id_is_null():
    null_scenario = dict(HEALTHY, scenario_id=None)
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetcher(local=null_scenario))

    assert outcome.severity == FAIL


def test_local_health_passes_when_the_scenario_matches():
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetcher())

    assert outcome.severity == OK
    assert f"scenario={SCENARIO}" in outcome.detail


def test_the_build_identifier_is_surfaced_for_diagnosis():
    outcome = check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetcher())
    assert "build=abc123def456" in outcome.detail


def test_a_matching_scenario_makes_the_whole_assessment_ready():
    assert assess(SCENARIO).ready


def test_a_mismatched_scenario_blocks_the_whole_assessment():
    """Every other check is green; the scenario alone must stop the call."""
    report = assess("appointment-new", local=dict(HEALTHY, scenario_id="smoke"))

    assert not report.ready
    assert len(report.failures) == 1
    assert report.failures[0].name == "local production server"
    assert "serving scenario is smoke" in report.failures[0].detail


def test_a_mismatch_blocks_even_when_the_tls_loopback_would_be_tolerated():
    """The TLS warning must not paper over a wrong-scenario server."""
    report = assess(
        "appointment-new",
        local=dict(HEALTHY, scenario_id="refill"),
        public=tls_error(),
    )
    assert not report.ready


def test_a_missing_scenario_id_blocks_the_whole_assessment():
    stale = dict(HEALTHY)
    del stale["scenario_id"]
    assert not assess(SCENARIO, local=stale).ready


def test_local_health_probes_loopback_when_bound_to_all_interfaces():
    seen = {}

    def fetch(url, timeout=None):
        seen["url"] = url
        return HEALTHY

    check_local_health("0.0.0.0", PORT, STREAM_URL, SCENARIO, fetch=fetch)
    assert seen["url"] == "http://127.0.0.1:8080/health"


# --- probe 2: ngrok agent ----------------------------------------------------

def test_ngrok_check_passes_for_the_expected_tunnel():
    outcome = check_ngrok_agent(PUBLIC_URL, PORT, fetch=fetcher())
    assert outcome.severity == OK
    assert "localhost:8080" in outcome.detail


@pytest.mark.parametrize(
    "addr", ["http://localhost:8080", "localhost:8080", "127.0.0.1:8080", "8080"]
)
def test_ngrok_upstream_is_matched_in_every_reported_form(addr):
    payload = {"tunnels": [dict(NGROK_OK["tunnels"][0], config={"addr": addr})]}
    assert check_ngrok_agent(PUBLIC_URL, PORT, fetch=fetcher(ngrok=payload)).severity == OK


def test_ngrok_check_fails_when_the_agent_is_offline():
    outcome = check_ngrok_agent(PUBLIC_URL, PORT, fetch=fetcher(ngrok=None))
    assert outcome.severity == FAIL
    assert "unreachable" in outcome.detail


def test_ngrok_check_fails_when_no_tunnels_are_open():
    outcome = check_ngrok_agent(PUBLIC_URL, PORT, fetch=fetcher(ngrok={"tunnels": []}))
    assert outcome.severity == FAIL
    assert "no tunnels" in outcome.detail


def test_ngrok_check_fails_when_the_public_url_does_not_match():
    other = {"tunnels": [dict(NGROK_OK["tunnels"][0], public_url="https://someone-else.ngrok-free.dev")]}
    outcome = check_ngrok_agent(PUBLIC_URL, PORT, fetch=fetcher(ngrok=other))

    assert outcome.severity == FAIL
    assert "does not match" in outcome.detail


def test_ngrok_check_fails_when_the_upstream_port_is_wrong():
    wrong_port = {"tunnels": [dict(NGROK_OK["tunnels"][0], config={"addr": "http://localhost:9999"})]}
    outcome = check_ngrok_agent(PUBLIC_URL, PORT, fetch=fetcher(ngrok=wrong_port))

    assert outcome.severity == FAIL
    assert "forwards to port 8080" in outcome.detail


def test_ngrok_check_fails_when_only_a_plain_http_tunnel_exists():
    http_only = {"tunnels": [dict(NGROK_OK["tunnels"][0], proto="http")]}
    outcome = check_ngrok_agent(PUBLIC_URL, PORT, fetch=fetcher(ngrok=http_only))

    assert outcome.severity == FAIL
    assert "HTTPS" in outcome.detail


def test_ngrok_check_ignores_a_sibling_http_tunnel_for_the_same_port():
    """ngrok usually opens http and https for one app; that is not ambiguous."""
    both = {
        "tunnels": [
            dict(NGROK_OK["tunnels"][0], proto="http", public_url="http://x.ngrok-free.dev"),
            NGROK_OK["tunnels"][0],
        ]
    }
    assert check_ngrok_agent(PUBLIC_URL, PORT, fetch=fetcher(ngrok=both)).severity == OK


def test_ngrok_check_fails_on_two_https_tunnels_for_the_same_port():
    """Which one Twilio would reach is genuinely ambiguous, so refuse."""
    ambiguous = {
        "tunnels": [
            NGROK_OK["tunnels"][0],
            dict(NGROK_OK["tunnels"][0], public_url="https://second-tunnel.ngrok-free.dev"),
        ]
    }
    outcome = check_ngrok_agent(PUBLIC_URL, PORT, fetch=fetcher(ngrok=ambiguous))

    assert outcome.severity == FAIL
    assert "ambiguous" in outcome.detail


def test_ngrok_check_tolerates_a_trailing_slash_in_configuration():
    assert check_ngrok_agent(PUBLIC_URL + "/", PORT, fetch=fetcher()).severity == OK


# --- probe 3: public loopback ------------------------------------------------

def test_public_loopback_passes_when_reachable():
    outcome = check_public_loopback(PUBLIC_URL, fetch=fetcher())
    assert outcome.severity == OK


def test_public_loopback_warns_on_local_tls_failure_when_tolerated():
    outcome = check_public_loopback(
        PUBLIC_URL, fetch=fetcher(public=tls_error()), tolerate_local_tls_failure=True
    )
    assert outcome.severity == WARN
    assert "TLS handshake" in outcome.detail
    assert "independently verified" in outcome.extra


def test_public_loopback_fails_on_local_tls_failure_when_not_tolerated():
    outcome = check_public_loopback(
        PUBLIC_URL, fetch=fetcher(public=tls_error()), tolerate_local_tls_failure=False
    )
    assert outcome.severity == FAIL


def test_public_loopback_fails_closed_on_any_other_error_even_when_tolerated():
    """Tolerance is for TLS handshakes only, never a blanket exemption."""
    outcome = check_public_loopback(
        PUBLIC_URL,
        fetch=fetcher(public=httpx.ConnectError("connection refused")),
        tolerate_local_tls_failure=True,
    )
    assert outcome.severity == FAIL
    assert "not a recognised local TLS failure" in outcome.extra


def test_public_loopback_fails_when_the_public_endpoint_is_in_drain_mode():
    drain = dict(HEALTHY, mode="diagnostic-drain")
    outcome = check_public_loopback(PUBLIC_URL, fetch=fetcher(public=drain))
    assert outcome.severity == FAIL


# --- composite decision ------------------------------------------------------

def assess(expected_scenario: str = SCENARIO, **kwargs):
    return assess_readiness(
        PUBLIC_URL, "0.0.0.0", PORT, STREAM_URL, expected_scenario, fetch=fetcher(**kwargs)
    )


def test_everything_healthy_is_ready_with_no_warnings():
    report = assess()
    assert report.ready
    assert report.warnings == []
    assert [c.severity for c in report.checks] == [OK, OK, OK]


def test_the_reported_scenario_is_ready_with_a_tls_warning():
    """Local health OK + correct ngrok tunnel + WRONG_VERSION_NUMBER loopback.

    This is the exact state of the machine, and it must be allowed to dial.
    """
    report = assess(public=tls_error())

    assert report.ready
    assert len(report.warnings) == 1
    assert report.warnings[0].name == "public loopback HTTPS"


def test_local_server_down_blocks_even_if_everything_else_is_fine():
    report = assess(local=None)
    assert not report.ready
    assert report.failures[0].name == "local production server"


def test_diagnostic_drain_server_blocks():
    report = assess(local=dict(HEALTHY, mode="diagnostic-drain", relay_wired=False))
    assert not report.ready


def test_unwired_relay_blocks():
    report = assess(local=dict(HEALTHY, relay_wired=False))
    assert not report.ready


def test_wrong_ngrok_url_blocks():
    other = {"tunnels": [dict(NGROK_OK["tunnels"][0], public_url="https://wrong.ngrok-free.dev")]}
    report = assess(ngrok=other)
    assert not report.ready


def test_wrong_upstream_port_blocks():
    wrong = {"tunnels": [dict(NGROK_OK["tunnels"][0], config={"addr": "http://localhost:9999"})]}
    report = assess(ngrok=wrong)
    assert not report.ready


def test_ngrok_offline_blocks():
    report = assess(ngrok=None)
    assert not report.ready


def test_a_generic_public_failure_blocks_even_with_healthy_locals():
    """Not a recognised TLS handshake error, so it must fail closed."""
    report = assess(public=httpx.ConnectError("connection refused"))
    assert not report.ready


def test_tls_tolerance_does_not_apply_when_ngrok_is_wrong():
    """The warning is earned by local evidence; without it, TLS failure blocks."""
    other = {"tunnels": [dict(NGROK_OK["tunnels"][0], public_url="https://wrong.ngrok-free.dev")]}
    report = assess(ngrok=other, public=tls_error())

    assert not report.ready
    assert len(report.failures) == 2


def test_tls_tolerance_does_not_apply_when_the_local_server_is_down():
    report = assess(local=None, public=tls_error())
    assert not report.ready


# --- output ------------------------------------------------------------------

def test_render_matches_the_documented_shape():
    report = assess(public=tls_error())
    text = report.render()

    assert "[ ok ] local production server" in text
    assert "[ ok ] ngrok agent tunnel" in text
    assert "[WARN] public loopback HTTPS" in text
    assert "local TLS handshake failure" in text


def test_render_does_not_claim_twilio_reachability():
    text = assess(public=tls_error()).render().lower()
    assert "twilio" not in text


# --- boundaries --------------------------------------------------------------

def test_readiness_consumes_no_live_call_budget(tmp_path, monkeypatch):
    from src.call_ledger import default_ledger

    monkeypatch.chdir(tmp_path)
    assess()
    assess(public=tls_error())
    assess(local=None)

    assert default_ledger().entries() == []


def test_readiness_never_dials(monkeypatch):
    import twilio.rest

    monkeypatch.setattr(
        twilio.rest, "Client", lambda *a, **k: pytest.fail("readiness must not dial")
    )
    assess()


def test_readiness_holds_no_copy_of_the_allowlist():
    import inspect

    assert "8054398008" not in inspect.getsource(readiness)


# --- the --serve port guard --------------------------------------------------

def test_occupant_of_reports_none_for_a_free_port():
    import run

    # Port 1 is not something we will ever be serving on.
    assert run.occupant_of("127.0.0.1", 1) is None


def test_serve_refuses_when_the_port_is_already_taken(monkeypatch, capsys):
    """The WinError 10048 case: refuse before printing a 'Serving on...' banner
    for a process that will never bind."""
    import run

    monkeypatch.setattr(
        run, "occupant_of",
        lambda host, port: {"mode": "production", "scenario_id": "smoke", "build_id": "abc123"},
    )

    exit_code = run.cmd_serve("127.0.0.1", 8080, "appointment-new", diagnostic_drain=False)
    output = capsys.readouterr().err

    assert exit_code == 2
    assert "already in use" in output
    assert "smoke" in output
    assert "appointment-new" in output
    assert "Serving on" not in output


def test_serve_proceeds_when_the_port_is_free(monkeypatch):
    """Guard must not block a legitimate start."""
    import run

    started = {}
    monkeypatch.setattr(run, "occupant_of", lambda host, port: None)

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.update(kw))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://abc.ngrok-free.app")

    assert run.cmd_serve("127.0.0.1", 8080, "smoke", diagnostic_drain=True) == 0
    assert started["port"] == 8080
