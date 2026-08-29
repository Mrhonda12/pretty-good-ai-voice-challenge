# Synthetic Patient Voice Caller

An automated caller that phones a healthcare voice agent, plays a realistic
patient with a goal, and records both sides of the conversation for QA analysis.

**This program can only dial one number: `+1-805-439-8008` (the assessment
line).** The number is hardcoded in `src/safety.py` and cannot be overridden by
an environment variable or a CLI flag. See [Safety](#safety).

## Status

| Phase | State |
|-------|-------|
| 1 - Skeleton, config, safety guard | Done |
| 2A - Transport architecture, mocked end to end | Done |
| 2A.1 - Realtime GA compatibility audit | Done |
| 2B pre-live - Real transports wired, validated without dialling | Done |
| 2B live - First two smoke calls | Done (both drained; defect found) |
| 2B fix - Production relay wired, ledger, status polling | Done |
| 2B retest - Third smoke call | Awaiting approval |
| 3 - Recording + transcript | Not started |
| 4 - Goal-driven scenarios | Not started |
| 5 - 10 calls + metadata | Not started |
| 6 - Docs + bug report | Not started |

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -e ".[dev]"
copy .env.example .env          # then fill in your credentials
```

External tools needed for Phase 2B+ (live calls only):

```bash
winget install Gyan.FFmpeg
winget install ngrok.ngrok
```

Twilio must be able to reach this app over the public internet. Run a tunnel
yourself and paste its forwarding URL into `PUBLIC_BASE_URL`:

```bash
ngrok http 8080
```

The app never launches or manages ngrok, so no ngrok credential is stored in
this project's configuration.

## Usage

```bash
python run.py --list                              # show scenarios
python run.py --preflight                         # check config + safety guard
python run.py --dry-run --scenario 01-reschedule  # render a scenario offline
python run.py --mock-call --scenario smoke        # full pipeline, mocked peers
python run.py --serve                             # run the FastAPI app locally
pytest -q                                         # the whole test suite
```

Every one of those costs $0.00 and dials nothing.

Pre-live validation (still free, still dials nothing):

```bash
python run.py --live-preflight --scenario smoke
python run.py --check-twilio        # reads account metadata; creates no call
python run.py --check-openai        # lists models; no audio, no realtime session
python run.py --check-public-url    # fetches PUBLIC_BASE_URL/health
```

### Running a live call (two processes)

The serving process owns the tunnel and runs the relay; the dialling process
only dials and polls. They are separate on purpose -- coupling them is what
sent the first two live calls into the diagnostic drain.

```bash
ngrok http 8080                                   # terminal 1
python run.py --serve --scenario smoke            # terminal 2, PRODUCTION mode
python run.py --live-call --scenario smoke --confirm-live-call   # terminal 3
```

`--live-call` runs a readiness assessment first and refuses to dial unless it
passes. Check it independently at any time:

```bash
python run.py --check-readiness
```

Three probes, in order of trustworthiness:

| Probe | Requires |
|---|---|
| local production server | `127.0.0.1:<port>/health` reports `status=ok`, `mode=production`, `relay_wired=true`, and a `stream_url` matching `PUBLIC_BASE_URL` |
| ngrok agent tunnel | `127.0.0.1:4040/api/tunnels` shows exactly the expected HTTPS tunnel forwarding to our port, with no ambiguous sibling |
| public loopback HTTPS | `PUBLIC_BASE_URL/health` reachable from this machine |

The third probe is the weakest. Some hosts (this one included) cannot complete a
TLS handshake back to their own ngrok endpoint -- `[SSL: WRONG_VERSION_NUMBER]`
-- while Twilio reaches the same URL fine. So a **recognised local TLS handshake
failure degrades to a warning**, but only when the first two probes both pass
completely. Any other failure, including any HTTP status error, fails closed.

Readiness proves our own serving path is sound. It does not, and does not claim
to, prove Twilio can reach us.

To prove a tunnel works without relaying anything:

```bash
python run.py --serve --diagnostic-drain
```

That mode counts and DISCARDS frames. It is never the default, and a server with
no relay wired now refuses the stream rather than silently draining it.

### Persistent call ledger

`safety.CallBudget` resets on every process start, so it cannot stop a repeat
dial from a second `run.py`. `runtime/state/live_calls.json` (gitignored) records
each live call with a hashed destination and enforces a cooldown plus a rolling
cap across invocations.

```bash
python run.py --ledger-status
```

A live call requires an explicit confirmation flag on top of every other guard:

```bash
python run.py --live-call --scenario smoke --confirm-live-call
```

`python run.py` or `python run.py --scenario smoke` never dials.

`--mock-call` is the important one: it runs the real orchestrator, relay,
transcript recorder, and both protocol handlers against fake Twilio and fake
OpenAI peers, then writes real artifacts. Use it to verify pipeline changes
before spending money on a live call.

`--dry-run` prints the exact system prompt that would be sent to the realtime
voice model without spending anything. Use it to iterate on patient behaviour
before paying for a call.

## Safety

Three layers, all in `src/safety.py`:

1. **Allowlist.** `assert_call_allowed()` normalises any input to E.164 and
   raises unless it is exactly `+18054398008`. It fails closed: anything
   ambiguous is rejected. A leading `+` is taken literally, so a foreign number
   sharing the same trailing digits can never be coerced into the US number.
2. **Call budget.** `MAX_CALLS_PER_RUN` caps dials per invocation, so a retry
   loop cannot hammer the assessment line.
3. **Duration ceiling.** `MAX_CALL_SECONDS` forces a hangup.

Every dial path must route through `assert_call_allowed()` - it is the single
authorisation point in the codebase, and `tests/test_safety.py` covers it.

## Layout

```
src/
  safety.py        allowlist + call budget + authorisation   <- the important one
  config.py        env loading, secret redaction
  logging_setup.py console/file logs, credential scrubbing
  models.py        Scenario / TranscriptTurn / CallMetadata + prompt template
  scenarios.py     scenario registry
  errors.py        shared exception hierarchy
  audio.py         codec constants + payload validation
  channels.py      duplex JSON channel abstraction (real + in-memory)
  telephony.py     TwiML, Twilio Media Streams protocol, call placer
  realtime.py      OpenAI Realtime protocol + session config
  relay.py         the bridge: audio passthrough + barge-in
  transcript.py    two-speaker transcript accumulation
  orchestrator.py  call lifecycle and artifacts
  server.py        FastAPI: /health, /twiml, /media-stream
  realtime_client.py live WebSocket to the Realtime GA endpoint
  asgi.py          production ASGI entrypoint (uvicorn src.asgi:app)
  call_ledger.py   persistent cross-process live-call ledger
  call_status.py   Twilio call-status polling
  recording.py     mu-law decode, timeline placement, WAV output
  audio_export.py  derives combined.mp3 from the WAV master
  readiness.py     local health + ngrok agent + public loopback assessment
  live_call.py     the live path: dial, then run the relay on Twilio's callback
  preflight.py     pre-dial validation + free external checks
  mocks.py         fake Twilio and fake realtime peers
  mock_call.py     scripted end-to-end run with no network
run.py             CLI
tests/             150 tests, all offline
calls/             per-call recording.mp3 + transcript.txt + metadata.json
reports/bugs.md    findings about the target agent
```

### Layering

Each layer knows only about the one below it:

```
run.py / server.py        entry points
  orchestrator.py         call lifecycle, artifacts
    relay.py              audio bridge, barge-in
      telephony.py        Twilio protocol      realtime.py   OpenAI protocol
        channels.py       duplex JSON transport
          audio.py        codec validation
  safety.py               authorisation (referenced, never bypassed)
```

Architecture rationale lives in `ARCHITECTURE.md` (written in Phase 6).

## Realtime API (GA)

Verified against OpenAI's current GA documentation, August 2026. Most Realtime
tutorials online still show the beta shape, which a GA session rejects.

**Connection**

```
wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1
Authorization: Bearer $OPENAI_API_KEY
```

No `OpenAI-Beta: realtime=v1` header -- that belonged to the beta interface.
`test_connection_headers_never_include_the_obsolete_beta_header` guards against
it being restored from an old tutorial.

**Session config** is nested under `session.audio.{input,output}`, with a
structured format object rather than the beta's flat codec string:

| beta | GA |
|---|---|
| *(no field)* | `session.type: "realtime"` |
| `input_audio_format: "g711_ulaw"` | `session.audio.input.format: {"type": "audio/pcmu"}` |
| `output_audio_format: "g711_ulaw"` | `session.audio.output.format: {"type": "audio/pcmu"}` |
| `modalities` | `output_modalities` |
| `input_audio_transcription` | `session.audio.input.transcription` |
| `turn_detection` at session root | `session.audio.input.turn_detection` |
| `voice` at session root | `session.audio.output.voice` |
| `temperature` | *(removed)* |

**Canonical server events** (beta aliases still accepted defensively):

| GA | beta alias |
|---|---|
| `response.output_audio.delta` | `response.audio.delta` |
| `response.output_audio.done` | `response.audio.done` |
| `response.output_audio_transcript.delta` | `response.audio_transcript.delta` |
| `response.output_audio_transcript.done` | `response.audio_transcript.done` |
| `input_audio_buffer.speech_started` | *(unchanged)* |
| `conversation.item.input_audio_transcription.completed` | *(unchanged)* |
| `response.done` / `response.cancelled` | *(unchanged)* |

`conversation.item.truncate` is unchanged in GA: `item_id`, `content_index`,
`audio_end_ms`.

The model is set by `OPENAI_REALTIME_MODEL`, defaulting to `gpt-realtime-2.1`,
so a newer snapshot needs no code change.

## Call recordings

Every call writes three WAV files alongside its transcript:

```
calls/<call_id>/
  transcript.txt
  metadata.json
  events.json
  audio/
    agent.wav       the target phone system's voice  (mono, master)
    patient.wav     our synthetic caller's voice     (mono, master)
    combined.wav    both, on one timeline            (stereo, master)
    combined.mp3    the challenge-facing deliverable (stereo, derived)
```

The WAV files are **local lossless masters** for debugging and re-derivation.
`combined.mp3` is the **challenge-facing artifact** -- the challenge asks for
MP3 or OGG, and it is what a reviewer should listen to. Both carry the same
two-sided conversation with the same channel layout: **left = agent, right =
patient**.

| | |
|---|---|
| Format | 16-bit linear PCM WAV, 8000 Hz |
| Channels | mono for the per-speaker masters, 2 for `combined.wav` |
| Source | the mu-law frames that actually crossed the relay |

**Why 8 kHz.** That is what the call carried. Telephony is G.711 mu-law at
8 kHz; upsampling would invent detail that was never on the line.

**Why `combined.wav` is stereo.** Reviewers judge turn-taking and barge-in by
ear, and a mono sum makes overlapping speech muddy and unattributable.
Interleaving is lossless -- same rate, same bit depth, no gain change, no
clipping risk from summing -- and the per-speaker mono masters remain available.

**Timing is real.** Frames are placed on a shared millisecond timeline, not
concatenated, so silences, gaps and simultaneous speech survive. A 60-second
call produces 60 seconds of audio.

**Barge-in is honest.** When the caller is interrupted, Twilio discards its
buffered playback; the recorder drops that same undelivered tail, so
`patient.wav` contains what was actually heard rather than what was generated.

### Compressed export

`combined.mp3` is derived from `combined.wav` **after** every other artifact is
on disk, so a broken encoder can never cost a call, a master, or a transcript.

| | |
|---|---|
| Codec | MP3 (LAME), 32 kbps, 8000 Hz, stereo |
| Size | roughly a sixth of the WAV |
| Encoder | `lameenc`, installed by `pip install -e .` |
| Fallback | system `ffmpeg`, used automatically if `lameenc` is missing |

**No setup needed** -- `lameenc` is a normal dependency and binds LAME into the
process, so there is no subprocess, no PATH lookup and nothing to install by
hand. If neither encoder is available the export is *skipped*: the call still
succeeds, the WAVs remain valid, `recording_path` falls back to
`audio/combined.wav`, and `recording_export_status` records why.

Metadata always points at files that exist:

```json
"recording_path": "audio/combined.mp3",
"recording_master_path": "audio/combined.wav",
"agent_recording_path": "audio/agent.wav",
"patient_recording_path": "audio/patient.wav",
"recording_format": "mp3",
"recording_export_status": "completed"
```

`recording_path` is the best listenable artifact that actually exists, so a
consumer can follow it blindly.

### Listening

```bash
python -c "import webbrowser;webbrowser.open('calls/CALL-ID/audio/combined.wav')"
```

Or open the file in any player. `calls/` is **local private test output and is
gitignored** -- recordings of the assessment line never leave the machine.

## Reading artifacts on Windows

`transcript.txt` is written as UTF-8 without a BOM. **PowerShell 5.1's
`Get-Content` defaults to the system ANSI codepage**, which renders UTF-8 as
mojibake (`espaÃ±ol`, `Iâ€™m`, `helpâ€”have`). The file is fine; the reader is
not. Use:

```powershell
Get-Content calls\CALL-ID	ranscript.txt -Encoding UTF8
```

PowerShell 7+, `python`, VS Code, and every other UTF-8-aware tool read it
correctly with no flag.

## Scenario fields: patient-facing vs evaluation-only

A scenario carries both what the patient knows and what a correct answer looks
like. These must not mix.

| Reaches the model | Never reaches the model |
|---|---|
| `persona`, `goal`, `known_facts`, `withheld_facts`, `behaviors`, `fallback_behavior`, `stop_conditions` | `desired_outcome`, `edge_case_probe`, `success_criteria` |

`Scenario.EVALUATION_ONLY_FIELDS` names the second column and
`models.instruction_leakage()` fails the build if any of it appears in the
rendered prompt. On live call #3 `desired_outcome` ("...or a clear 'we're closed
Saturdays'") was rendered into the prompt next to "read the outcome back to
confirm it", and the patient confirmed a closure the agent had never mentioned.

## Secrets

Credentials are read from `.env`, which is gitignored. `Config.__repr__` redacts
anything whose name contains token/key/secret/sid, so logging a config object
cannot leak a credential. `.env.example` contains placeholder names only.
