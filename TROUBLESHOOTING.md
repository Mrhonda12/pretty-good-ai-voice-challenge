# Troubleshooting the voice testing harness

This is a synthetic-patient assessment tool, not a healthcare service. Start
with a no-dial test. Never place another paid call just to collect debugging
evidence, and never change the destination guard, call budget, ledger or
certificate checks to get past a refusal.

## 1. Establish a local baseline

From the project directory, use Python 3.11 or later. On a clean development
checkout, the README describes the virtual environment and dependencies.
Check the Python interpreter and package installation in that same environment.

These are local checks (mock peers, not provider calls):

```sh
python run.py --list-scenarios
python run.py --dry-run --scenario smoke
python run.py --mock-call --scenario smoke
python -m pytest -q
```

The mock run exercises the actual relay, recording and transcript code with
fake peers. It creates artifacts under the ignored `calls/` directory; it must
not open a paid call or consume live call budget. A successful mock narrows the
problem to configuration, connectivity, provider behavior or live
orchestration. It does not prove that the remote services are reachable.

If starting fails before any output, check Python dependencies and read the
first traceback. `run.py` is the command entry point; `src/config.py` loads the
environment. A missing live credential is expected in an offline checkout.
Do not print or commit your .env file.

## 2. Find the failing stage

| Symptom | Evidence to check | Code to open |
|---|---|---|
| Configuration/preflight refusal | Run `python run.py --live-preflight --scenario appointment-new` (validation only, no dial). Read the failing named check. Confirm the credential fields and public base URL privately. | `src/config.py`, `src/preflight.py`, `run.py` |
| Server looks ready but another scenario loads | Check the local server's `/health` metadata; status alone is insufficient. Inspect the mode, scenario, stream URL and whether relay is wired. Identify an existing process on the configured port before stopping anything. | `run.py` (`cmd_serve`, `occupant_of`), `src/server.py`, `src/readiness.py` |
| Tunnel or localhost unreachable | With the intended server already running, compare the current ngrok forwarding URL, upstream port and configured `PUBLIC_BASE_URL`. Reload configuration in both processes after tunnel changes. `--check-readiness` makes HTTP probes but never dials. Treat any blocking failure as a stop condition; do not disable TLS validation. | `src/config.py`, `src/readiness.py` |
| No media reaches server | Compare `twiml_requests`, `streams_handled` and `active_streams` in serving-process `/health`. If TwiML was never requested, investigate provider-to-server routing. If it was requested but no stream arrived, inspect the stream URL and tunnel. | `src/server.py`, `src/telephony.py` |
| Connected but silence, only one speaker or dropped call | Read local serving logs for the realtime connection outcome, relay termination reason and both frame counts. Zero inbound frames and zero outbound frames are distinct symptoms. Diagnostic drain mode intentionally discards audio; it must never be used for a normal call. | `src/live_call.py`, `src/realtime_client.py`, `src/realtime.py`, `src/relay.py` |
| Call reports timeout/unknown after dialing | Check the carrier call status privately; the local poller may have stopped without confirming a terminal outcome. Confirm that any existing call really ended before considering another. | `src/call_status.py`, `src/live_call.py` |
| Ledger rejects a live call | `python run.py --ledger-status` reads the local ledger and remaining cooldown. Keep the ledger intact. Pending entries may indicate uncertain call outcomes. If unreadable, preserve the file for investigation and reconcile carrier history before any repair; never delete it just to repeat a call. | `src/safety.py`, `src/call_ledger.py`, `src/live_call.py` |
| Missing transcript or recording | Look in the serving process's per-call directory under `calls/`, not the dialing process's console. Compare metadata, events, audio tracks and recording failures; a transcript is not sample-accurate proof of what was heard. | `src/orchestrator.py`, `src/transcript.py`, `src/recording.py` |
| WAV exists but MP3 is absent | Check encoder availability and the export outcome in metadata. Preserve the WAV master. The MP3 is a derived artifact, and an export failure is not a reason to repeat a call. | `src/audio_export.py`, `src/orchestrator.py` |
| Patient seems to know answers or loses corrections | Review scenario instructions offline and run prompt/readback regression tests. Grading fields belong in evaluation, not the model prompt. | `src/scenarios.py`, `src/models.py`, `tests/test_prompt_safety.py`, `tests/test_readback_verification.py` |

The default local port is 8080; use the actual configured port. For instance,
if your intended server is already running on 8080, open
`http://127.0.0.1:8080/health` locally. Do not start a public tunnel or production
server just to run the mocked tests.

## 3. Evidence and privacy

Logs are under `logs/` (including `caller.log`), runtime budget state is under
`runtime/`, and per-call material is under `calls/`. These are intentionally
ignored by Git. In a recording, the agent is on the left and the patient on
the right. An MP3 is generated after the WAV recordings and transcript.

Capture a timestamp, scenario ID, failing check or sanitized error, and the
relevant file/function name in your bug report. Keep real credentials, account
identifiers, raw transcripts, audio, event dumps, ledger contents and .env
files local. Credential filtering in logging is not a complete privacy check.
Do not upload raw diagnostic material to GitHub.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the component diagram and
[README.md](README.md) for installation details and the safety policy.
