#!/usr/bin/env python
"""CLI entry point for the synthetic-patient caller.

Offline, always safe, always free:

    python run.py --list
    python run.py --preflight
    python run.py --dry-run      --scenario smoke
    python run.py --mock-call    --scenario smoke
    python run.py --serve

Pre-live validation (no dialling, no billable usage):

    python run.py --live-preflight --scenario smoke
    python run.py --check-twilio
    python run.py --check-openai
    python run.py --check-public-url

Live calling (requires an explicit confirmation flag):

    python run.py --live-call --scenario smoke --confirm-live-call
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from src import scenarios
from src.config import Config, ConfigError, missing_env_keys
from src.logging_setup import setup_logging
from src.safety import ASSESSMENT_NUMBER, CallBudget, assert_call_allowed

#: Flag the operator must type in full before anything dials.
CONFIRM_FLAG = "--confirm-live-call"


def cmd_list() -> int:
    submission = scenarios.SUBMISSION_SCENARIOS
    development = scenarios.DEVELOPMENT_SCENARIOS
    width = max(len(sid) for sid in scenarios.ALL_SCENARIOS)

    print(f"\nSUBMISSION SCENARIOS ({len(submission)})\n")
    for index, (sid, scenario) in enumerate(submission.items(), start=1):
        print(f"  {index:>2}. {sid:<{width}}  {scenario.title}")
        print(f"      {'':<{width}}  {scenario.category}, up to {scenario.max_seconds}s")

    print(f"\nDEVELOPMENT ONLY (not part of the {len(submission)})\n")
    for sid, scenario in development.items():
        print(f"      {sid:<{width}}  {scenario.title}")

    print("\nInspect one without calling anything:")
    print("  python run.py --dry-run --scenario appointment-new\n")
    return 0


def cmd_preflight() -> int:
    print("\n=== Preflight ===\n")

    destination = assert_call_allowed(ASSESSMENT_NUMBER)
    print(f"  [ok]   Allowlist guard active. Only destination: {destination}")
    print("  [ok]   Logging to logs/caller.log (credentials auto-redacted)")

    missing = missing_env_keys()
    if missing:
        print("  [--]   Credentials not configured yet:")
        for key in missing:
            print(f"           - {key}")
        print("\n  Offline work (--list, --dry-run, --mock-call) is available now.")
        print("  Live calls need the values above in .env (copy .env.example).\n")
        return 0

    cfg = Config.load()
    print(f"  [ok]   Twilio from-number: {cfg.twilio_from_number}")
    print(f"  [ok]   Realtime model:     {cfg.openai_realtime_model} (voice={cfg.openai_voice})")
    print(f"  [ok]   Media stream URL:   {cfg.websocket_url}")
    print(f"  [ok]   Budget:             {cfg.max_calls_per_run} call(s), "
          f"{cfg.max_call_seconds}s max each")
    print("\n  Run --live-preflight for the full pre-dial validation.\n")
    return 0


def cmd_dry_run(scenario_id: str) -> int:
    scenario = scenarios.get(scenario_id)
    destination = assert_call_allowed(ASSESSMENT_NUMBER)
    budget = CallBudget(max_calls=1, max_call_seconds=scenario.max_seconds)
    budget.reserve()

    print("\n" + "=" * 72)
    print("DRY RUN - no call will be placed, no API calls, $0.00 spent")
    print("=" * 72)
    print(f"\nScenario : {scenario.id} - {scenario.title}")
    print(f"Category : {scenario.category}")
    print(f"Patient  : {scenario.persona.name}")
    print(f"Dialing  : {destination}  (allowlist check passed)")
    print(f"Budget   : {budget.placed}/{budget.max_calls} calls, "
          f"{budget.max_call_seconds}s ceiling")

    print("\n" + "-" * 72)
    print("SYSTEM PROMPT that will be sent to the realtime voice model")
    print("-" * 72)
    print(scenario.to_instructions())

    print("-" * 72)
    print("SUCCESS CRITERIA the analyzer will grade this call against")
    print("-" * 72)
    for criterion in scenario.success_criteria:
        print(f"  - {criterion}")
    print()
    return 0


def cmd_mock_call(scenario_id: str) -> int:
    """Run the whole pipeline against mock peers. No dialling, no API spend."""
    from src.config import PROJECT_ROOT
    from src.mock_call import run_mock_call

    scenario = scenarios.get(scenario_id)
    calls_dir = PROJECT_ROOT / "calls"

    print("\n" + "=" * 72)
    print("MOCK CALL - fake Twilio + fake realtime peers, real relay")
    print("no number dialled, no API contacted, $0.00 spent")
    print("=" * 72 + "\n")

    result = asyncio.run(run_mock_call(scenario, calls_dir))

    print("\n" + "-" * 72)
    print("TwiML that Twilio would have been served")
    print("-" * 72)
    print(result["twiml"])

    print("\n" + "-" * 72)
    print("RESULT")
    print("-" * 72)
    for key in ("call_id", "status", "duration_seconds", "turns",
                "frames_to_model", "frames_to_caller", "interruptions"):
        print(f"  {key:<20} {result[key]}")
    print(f"  {'authorized dial':<20} {result['dialed']}")
    if result["errors"]:
        print(f"  {'tolerated errors':<20} {len(result['errors'])}")
        for problem in result["errors"]:
            print(f"  {'':<20}   - {problem}")

    transcript_path = Path(result["artifacts"]["transcript"])
    print("\n" + "-" * 72)
    print(f"TRANSCRIPT  ({transcript_path})")
    print("-" * 72)
    print(transcript_path.read_text(encoding="utf-8"))

    print("-" * 72)
    print("ARTIFACTS")
    print("-" * 72)
    for name, path in result["artifacts"].items():
        print(f"  {name:<12} {path}")
    print()
    return 0


def cmd_serve(host: str, port: int, scenario_id: str, diagnostic_drain: bool) -> int:
    """Run the app that Twilio's tunnel points at.

    Production by default. The diagnostic drain must be asked for explicitly --
    it was the silent default once, and it cost two live calls.
    """
    import uvicorn

    from src.server import AppState, create_app

    cfg = Config.load(require_secrets=False)

    # Refuse before printing a banner for a server that will not bind. An
    # earlier process left on this port keeps answering /health, so everything
    # downstream looks healthy while running someone else's scenario.
    existing = occupant_of(host, port)
    if existing is not None:
        running = existing.get("scenario_id") or "unknown"
        mode = existing.get("mode") or "unknown"
        print(
            f"\nRefusing to start: {host}:{port} is already in use.\n\n"
            f"  Something is already listening there:\n"
            f"    mode        {mode}\n"
            f"    scenario    {running}\n"
            f"    build       {existing.get('build_id') or 'unknown'}\n\n"
            f"  You asked to serve '{scenario_id}'. Stop the existing server first,\n"
            f"  or use a different --port. Starting here would leave the old\n"
            f"  process handling calls under the wrong scenario.\n",
            file=sys.stderr,
        )
        return 2

    if diagnostic_drain:
        stream_url = cfg.websocket_url or "wss://public-base-url-not-set.invalid/media-stream"
        app = create_app(AppState(stream_url=stream_url, diagnostic_drain=True))
        print("\n  *** DIAGNOSTIC DRAIN MODE ***")
        print("  Frames will be counted and DISCARDED. No relay, no transcript,")
        print("  no recording. Use this only to prove the tunnel works.\n")
    else:
        missing = missing_env_keys()
        if missing:
            print("\nCannot serve in production mode; missing configuration:")
            for key in missing:
                print(f"  - {key}")
            print("\nEither fill these in .env, or run a tunnel check with:")
            print("  python run.py --serve --diagnostic-drain\n")
            return 2

        from src.live_call import build_production_app

        scenario = scenarios.get(scenario_id)
        app, handler = build_production_app(cfg, scenario)
        stream_url = cfg.websocket_url
        print(f"\n  PRODUCTION MODE - relay wired, scenario={scenario.id}")
        print(f"  Realtime model: {cfg.openai_realtime_model}")

    print(f"\nServing on http://{host}:{port}")
    print("  GET  /health   (reports mode)")
    print("  POST /twiml")
    print("  WS   /media-stream")
    print(f"\nTwiML will point Twilio at: {stream_url}")
    print("\nNo call is placed by running this server.\n")

    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    except SystemExit:
        # uvicorn catches a bind failure itself, logs it, and exits. Without
        # this the operator sees a full "PRODUCTION MODE ... Serving on ..."
        # banner for a process that never bound, which is exactly how a stale
        # server on the same port ended up serving a real call.
        print(
            f"\n  THIS SERVER DID NOT START. Something else owns {host}:{port}.\n"
            f"  Whatever is listening there may be running a different scenario.\n\n"
            f"  Stop it, then re-run. Check what is there with:\n"
            f"    python run.py --check-readiness --scenario {scenario_id}\n",
            file=sys.stderr,
        )
        return 2
    return 0


def occupant_of(host: str, port: int) -> dict | None:
    """What, if anything, is already serving on this port.

    Returns its /health body, an empty dict if something is listening but not
    answering, or None if the port is free.
    """
    import socket

    probe_host = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        if sock.connect_ex((probe_host, port)) != 0:
            return None

    try:
        import httpx

        return httpx.get(f"http://{probe_host}:{port}/health", timeout=3.0).json()
    except Exception:
        return {}


def cmd_ledger_status() -> int:
    """Show the persistent live-call ledger."""
    from src.call_ledger import default_ledger

    ledger = default_ledger()
    entries = ledger.entries()

    print(f"\n=== Persistent live-call ledger ===\n  {ledger.path}\n")
    if not entries:
        print("  (no live calls recorded)\n")
        return 0

    for entry in entries[-20:]:
        print(f"  {entry.at}  scenario={entry.scenario_id:<16} "
              f"dest={entry.destination_hash}  sid={entry.call_sid or '-'}")

    wait = ledger.seconds_until_ready()
    print(f"\n  {len(entries)} call(s) recorded.")
    if wait > 0:
        print(f"  Cooldown active: {wait:.0f}s remaining before another live call.\n")
    else:
        print("  Cooldown satisfied; a live call would be permitted.\n")
    return 0


# --- pre-live validation ----------------------------------------------------


def cmd_live_preflight(scenario_id: str) -> int:
    """Every check possible without dialling. Consumes no budget, costs nothing."""
    from src import preflight

    cfg = Config.load(require_secrets=False)
    budget = CallBudget(
        max_calls=cfg.max_calls_per_run, max_call_seconds=cfg.max_call_seconds
    )

    print("\n" + "=" * 72)
    print("LIVE PREFLIGHT - validation only, nothing is dialled")
    print("=" * 72 + "\n")

    results = preflight.run_preflight(scenario_id, cfg, budget)
    width = max(len(r.name) for r in results)
    for result in results:
        print(f"  [{result.marker:>4}] {result.name:<{width}}  {result.detail}")

    passed = preflight.all_passed(results)
    print()
    print(f"  budget after preflight: {budget.placed}/{budget.max_calls} used "
          "(a validation pass is not a call)")

    if passed:
        print("\n  All checks passed. The system is ready for a live call.")
        print(f"  To actually dial, run:\n")
        print(f"    python run.py --live-call --scenario {scenario_id} {CONFIRM_FLAG}\n")
        return 0

    failures = [r for r in results if not r.passed and r.fatal]
    print(f"\n  {len(failures)} blocking issue(s). No call may be placed.\n")
    return 1


def cmd_external_checks(cfg: Config, *, twilio: bool, openai: bool, public: bool) -> int:
    """Explicit, free, side-effect-free connectivity probes."""
    from src import preflight

    print("\n=== External connectivity checks ===\n")
    results = []
    if twilio:
        print("  Reading Twilio account metadata (no call is created)...")
        results.append(preflight.check_twilio_credentials(cfg))
    if openai:
        print("  Listing OpenAI models (no audio, no realtime session)...")
        results.append(preflight.check_openai_credentials(cfg))
    if public:
        print("  Fetching PUBLIC_BASE_URL/health...")
        results.append(preflight.check_public_url_reachable(cfg))

    print()
    width = max((len(r.name) for r in results), default=10)
    for result in results:
        print(f"  [{result.marker:>4}] {result.name:<{width}}  {result.detail}")
    print()
    return 0 if all(r.passed for r in results) else 1


# --- live call --------------------------------------------------------------


def cmd_live_call(scenario_id: str, confirmed: bool) -> int:
    """Place the real call. Guarded by preflight AND an explicit confirmation."""
    from src import preflight
    from src.live_call import LiveCallRunner, build_live_orchestrator

    if not confirmed:
        print(
            f"\nRefusing to dial.\n\n"
            f"  A live call costs money and rings a real assessment line, so it\n"
            f"  requires the confirmation flag in addition to everything else:\n\n"
            f"    python run.py --live-call --scenario {scenario_id} {CONFIRM_FLAG}\n\n"
            f"  Run --live-preflight first if you have not already.\n"
        )
        return 2

    # Diagnose in order: configuration/preflight, serving process/tunnel,
    # then the ledger reservation in LiveCallRunner.dial. A refusal here is
    # not a carrier failure; do not bypass it by calling the placer directly.
    cfg = Config.load()
    budget = CallBudget(
        max_calls=cfg.max_calls_per_run, max_call_seconds=cfg.max_call_seconds
    )

    # Preflight is a hard gate, not advisory: a live call that fails validation
    # burns money to learn something we already knew.
    results = preflight.run_preflight(scenario_id, cfg, budget)
    if not preflight.all_passed(results):
        print("\nLive preflight failed. Not dialling.\n")
        for result in results:
            if not result.passed:
                print(f"  [FAIL] {result.name}: {result.detail}")
        print()
        return 1

    # The serving process is what Twilio actually reaches. Confirm it is wired
    # for production BEFORE dialling -- this is precisely the check whose
    # absence sent two live calls into the diagnostic drain.
    print("\n--- Live-call readiness ---")
    report = build_readiness_report(cfg, scenario_id)
    print(report.render())

    if not report.ready:
        print(
            "\nRefusing to dial.\n\n"
            "  Twilio must be able to reach a production server through the tunnel.\n"
            "  In other terminals:\n"
            "    ngrok http 8080\n"
            f"    python run.py --serve --scenario {scenario_id}\n"
        )
        return 1

    if report.warnings:
        print(
            "\n  Readiness passed with warnings. Note that this machine's own\n"
            "  loopback result says nothing about Twilio's reachability -- that\n"
            "  is only proven by the tunnel and server evidence above.\n"
        )

    scenario = scenarios.get(scenario_id)
    orchestrator = build_live_orchestrator(cfg, budget)
    runner = LiveCallRunner(scenario, cfg, orchestrator)

    return asyncio.run(_run_live_call(cfg, runner, scenario))


def build_readiness_report(cfg: Config, scenario_id: str):
    """Assess whether a live call could actually be carried, without dialling.

    ``scenario_id`` is the one about to be dialled; the serving process must be
    running that exact scenario, not merely *a* production relay.
    """
    from src import readiness
    from src.preflight import derive_stream_url

    return readiness.assess_readiness(
        cfg.public_base_url,
        cfg.server_host,
        cfg.server_port,
        derive_stream_url(cfg.public_base_url),
        scenario_id,
    )


def cmd_check_readiness(scenario_id: str) -> int:
    """Run the readiness probes on their own. Dials nothing, costs nothing."""
    cfg = Config.load(require_secrets=False)
    scenarios.get(scenario_id)  # fail early on a typo

    print("\n=== Live-call readiness ===\n")
    if not cfg.public_base_url:
        print("  [FAIL] PUBLIC_BASE_URL is not set; nothing to check.\n")
        return 1

    print(f"  checking against scenario: {scenario_id}\n")
    report = build_readiness_report(cfg, scenario_id)
    print(report.render())

    if report.ready:
        print(f"\n  READY. The serving path can carry an '{scenario_id}' call.")
        if report.warnings:
            print("  (with warnings above -- this says nothing about Twilio's own")
            print("   reachability, which only the tunnel evidence speaks to)")
        print()
        return 0

    print(f"\n  BLOCKED: {len(report.failures)} failing check(s). No call may be placed.\n")
    return 1


async def _run_live_call(cfg: Config, runner, scenario) -> int:
    """Dial, then poll Twilio until the call reaches a terminal status.

    We do NOT start a server here. The serving process owns the media stream,
    and Twilio's call resource -- not an in-process event -- is the authority on
    whether the call ended.
    """
    from src import call_status
    from src.call_ledger import LiveBudgetExceeded

    try:
        call_sid = await runner.dial()
    except LiveBudgetExceeded as exc:
        print(f"\nPersistent call ledger refused this call:\n  {exc}\n")
        return 3

    print(f"\n  Dialled. Twilio call SID: {call_sid}")
    print(f"  Polling Twilio for the outcome (ceiling {scenario.max_seconds + 120}s)...\n")

    outcome = await runner.await_outcome(call_sid)
    print("-" * 72)
    print(f"  {call_status.describe(outcome)}")
    print(f"  final status   {outcome.status}")
    print(f"  polls          {outcome.polls}")
    if outcome.duration_seconds is not None:
        print(f"  duration       {outcome.duration_seconds:.0f}s")
    print(f"\n  Artifacts are written by the SERVING process into {cfg.calls_dir}")
    print("  Check its console for the OBSERVABILITY line.\n")

    return 0 if outcome.answered else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Synthetic-patient voice caller (assessment line only)."
    )
    parser.add_argument(
        "--list",
        "--list-scenarios",
        dest="list",
        action="store_true",
        help="List available scenarios.",
    )
    parser.add_argument("--preflight", action="store_true", help="Check config and safety guard.")
    parser.add_argument("--dry-run", action="store_true", help="Render a scenario offline.")
    parser.add_argument(
        "--mock-call",
        action="store_true",
        help="Run the full pipeline against mock peers. No dialling, no spend.",
    )
    parser.add_argument("--serve", action="store_true", help="Run the FastAPI app locally.")
    parser.add_argument(
        "--diagnostic-drain",
        action="store_true",
        help="With --serve: count and DISCARD frames instead of relaying. Never production.",
    )
    parser.add_argument("--ledger-status", action="store_true", help="Show the persistent call ledger.")
    parser.add_argument(
        "--check-readiness",
        action="store_true",
        help="Probe local health + ngrok agent + public loopback. Dials nothing.",
    )
    parser.add_argument(
        "--live-preflight",
        action="store_true",
        help="Validate everything needed for a live call, without dialling.",
    )
    parser.add_argument("--check-twilio", action="store_true", help="Read Twilio account metadata.")
    parser.add_argument("--check-openai", action="store_true", help="Validate the OpenAI key.")
    parser.add_argument("--check-public-url", action="store_true", help="Fetch PUBLIC_BASE_URL/health.")
    parser.add_argument(
        "--live-call",
        action="store_true",
        help=f"Place the real call. Requires {CONFIRM_FLAG}.",
    )
    parser.add_argument(
        CONFIRM_FLAG,
        dest="confirm_live_call",
        action="store_true",
        help="Explicit confirmation that a real, billable call may be placed.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--scenario", default="smoke", help="Scenario id (default: smoke).")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    log_file = setup_logging(args.verbose)
    if args.verbose:
        print(f"(logging to {log_file})")

    if args.list:
        return cmd_list()
    if args.preflight:
        return cmd_preflight()
    if args.dry_run:
        return cmd_dry_run(args.scenario)
    if args.mock_call:
        return cmd_mock_call(args.scenario)
    if args.serve:
        return cmd_serve(args.host, args.port, args.scenario, args.diagnostic_drain)
    if args.ledger_status:
        return cmd_ledger_status()
    if args.check_readiness:
        return cmd_check_readiness(args.scenario)
    if args.live_preflight:
        return cmd_live_preflight(args.scenario)
    if args.check_twilio or args.check_openai or args.check_public_url:
        return cmd_external_checks(
            Config.load(require_secrets=False),
            twilio=args.check_twilio,
            openai=args.check_openai,
            public=args.check_public_url,
        )
    if args.live_call:
        return cmd_live_call(args.scenario, args.confirm_live_call)

    # Bare invocation, or a scenario with no verb, must never dial.
    print(
        "\nNo action requested. Nothing was dialled.\n"
        "Offline:\n"
        "  python run.py --list\n"
        "  python run.py --preflight\n"
        "  python run.py --dry-run --scenario smoke\n"
        "  python run.py --mock-call --scenario smoke\n"
        "  python run.py --serve\n"
        "Pre-live validation:\n"
        "  python run.py --live-preflight --scenario smoke\n"
        "  python run.py --check-twilio | --check-openai | --check-public-url\n"
        "Live (guarded):\n"
        f"  python run.py --live-call --scenario smoke {CONFIRM_FLAG}\n"
    )
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ConfigError, KeyError) as exc:
        print(f"\nError: {exc}\n", file=sys.stderr)
        sys.exit(2)
