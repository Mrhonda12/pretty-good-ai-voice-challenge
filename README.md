# Pretty Good AI Voice Challenge

An automated voice caller that phones a healthcare voice agent, plays a
realistic patient with a goal, and records both sides of the conversation for
quality analysis.

**This program can only dial one number — the assessment line.** The
destination is hardcoded in [`src/safety.py`](src/safety.py) and cannot be
overridden by an environment variable, a CLI flag, or a request. See
[Safety controls](#safety-controls).

## What this project does

It is a realtime voice testing harness. Ten scenarios each describe a different
caller with a different objective — book an appointment, cancel one, chase a
refill, check an insurance plan, work out directions. Each is a *goal*, not a
script: the simulated patient decides its own wording turn by turn, steers
toward its objective, pushes back when an answer does not make sense, and
corrects the agent when its own details are read back wrongly.

Every call produces a transcript with both speakers, a stereo recording of the
conversation, and metadata. Those artifacts are the evidence behind
[BUG_REPORT.md](BUG_REPORT.md).

A deliberate constraint runs through the scenario design: the patient knows who
it is and what it wants, and **nothing about the clinic**. Fields describing
what a correct answer looks like are excluded from the prompt entirely, and a
test fails the build if any of them leak in. A patient that already knows the
answer is not testing anything.

## Architecture

Twilio Programmable Voice places the call and streams the audio over a
WebSocket to a FastAPI server, which relays it to an OpenAI Realtime session
and returns the model's speech to Twilio. Both legs carry 8 kHz G.711 μ-law, so
audio passes through with no resampling or transcoding. Recording is a passive
tap on that same relay, placing both directions on a shared timeline so
silences and overlapping speech survive.

Full detail in **[ARCHITECTURE.md](ARCHITECTURE.md)**.

For a local diagnostic checklist and code-file map, see
**[TROUBLESHOOTING.md](TROUBLESHOOTING.md)**.

## Tech stack

| | |
|---|---|
| Language | Python 3.11+ (developed on 3.14) |
| Telephony | Twilio Programmable Voice + Media Streams |
| Server | FastAPI + Uvicorn |
| Transport | `websockets` (Twilio and OpenAI legs) |
| Voice model | OpenAI Realtime API, `gpt-realtime-2.1` |
| Audio | 8 kHz G.711 μ-law end to end; `wave` for WAV, `lameenc` for MP3 |
| Config / models | `python-dotenv`, Pydantic |
| Public tunnel | ngrok (run separately; no ngrok credential is stored here) |
| Tests | pytest, `pytest-asyncio`, `httpx` |

No ffmpeg required — MP3 encoding is in-process, with system ffmpeg used only
as an automatic fallback if present.

## Challenge test set

| # | Scenario | Purpose |
|---|---|---|
| 01 | `appointment-new` | Book a first appointment, negotiate if the preferred slot is unavailable, ask what to bring and when to arrive |
| 02 | `appointment-reschedule` | Move an existing appointment, reject the first alternative, confirm what happened to the original slot |
| 03 | `appointment-cancel` | Cancel an appointment and establish whether it is actually removed, whether a fee applies, and whether rebooking is required |
| 04 | `refill` | Request a prescription refill starting with deliberately incomplete information, revealed only when asked |
| 05 | `insurance` | Ask whether a specific named plan is accepted, and probe whether the agent overclaims coverage it cannot verify |
| 06 | `hours-location` | Weekend availability, then exact hours, latest weekday arrival, address, and parking |
| 07 | `ambiguous-scheduling` | Open with "sometime after work next week" and narrow only under questioning |
| 08 | `interruption` | Say the wrong date, correct it mid-conversation, and check the correction survives |
| 09 | `conflicting-info` | Claim the office previously said something different, and ask it to reconcile the conflict |
| 10 | `edge-case` | Book for a family member with wheelchair access and a language preference |

```bash
python run.py --list-scenarios
```

## Submission call artifacts

The ten reviewed calls are under **[`submission_calls/`](submission_calls/README.md)**.
Each contains:

- `transcript.txt` — both speakers, timestamped from the start of the call
- `combined.mp3` — the conversation as a **stereo** recording, **agent on the
  left channel, simulated patient on the right**, at the 8 kHz the phone line
  actually carried

Smoke tests and diagnostic runs are excluded.

## Running locally

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
```

Copy [`.env.example`](.env.example) to `.env` and fill in your own values — it
contains placeholder names only, and `.env` is gitignored:

```bash
copy .env.example .env
```

Everything below is free and dials nothing:

```bash
python run.py --list-scenarios                     # the 10 scenarios
python run.py --dry-run --scenario appointment-new # render a patient prompt
python run.py --mock-call --scenario smoke         # full pipeline, mocked peers
python run.py --preflight                          # config + safety guard
pytest -q                                          # the test suite
```

`--mock-call` is the useful one: it runs the real relay, transcript recorder
and both protocol handlers against fake Twilio and OpenAI peers, then writes
real artifacts.

Pre-live validation, still dialling nothing:

```bash
python run.py --live-preflight --scenario appointment-new
python run.py --check-readiness --scenario appointment-new
python run.py --ledger-status
```

A live call needs two processes plus a tunnel, because the serving process owns
the media stream and the dialling process only dials and polls:

```bash
ngrok http 8080                                              # terminal 1
python run.py --serve --scenario appointment-new             # terminal 2
python run.py --live-call --scenario appointment-new --confirm-live-call
```

Paste the tunnel's HTTPS forwarding URL into `PUBLIC_BASE_URL`. `--live-call`
refuses to dial unless the running server reports `mode: production` **and the
same scenario** you asked for.

## Safety controls

- **Hard destination allowlist.** One number, hardcoded in
  [`src/safety.py`](src/safety.py). Every dial path must obtain a
  `CallAuthorization` from that module, and the guard fails closed — anything
  it cannot parse unambiguously is refused.
- **Explicit live-call confirmation.** `--live-call` does nothing without
  `--confirm-live-call`. A bare `python run.py` cannot dial.
- **Readiness and preflight.** Preflight validates configuration without
  consuming budget. Readiness additionally confirms the local server is wired
  for production and is running the exact scenario being dialled, and that the
  tunnel points at it.
- **Per-run call budget and duration ceiling**, plus a carrier-side time limit.
- **Persistent call ledger.** A gitignored on-disk record enforces a cooldown
  and a rolling cap *across separate process invocations*, which a per-process
  budget cannot do. Destinations are stored hashed, not in the clear.
- **Secrets stay in `.env`**, which is gitignored. Config redacts credential
  fields in `__repr__`, and a logging filter scrubs known secret values out of
  every log record.

The real destination number and all credentials are deliberately absent from
this README.

## Testing

```bash
pytest -q
```

**1019 tests, ~9 seconds**, all offline — no network, no telephony, no API
calls. Alongside ordinary unit coverage, the suite pins the things that
actually went wrong during development: that the allowlist cannot be bypassed,
that artifacts survive task cancellation, that answer keys cannot leak into a
patient prompt, that a stale server running a different scenario blocks a
dial, and that credentials never reach an artifact or a log.

## Evaluation findings

**[BUG_REPORT.md](BUG_REPORT.md)** — 19 findings and 3 observations drawn from
the ten accepted transcripts, with severities, evidence, impact and suggested
fixes, plus the cross-call patterns and the target agent's genuine strengths.

## AI-assisted development

AI coding assistants were used throughout building and debugging this project,
which is expected for the challenge. The work was directed, reviewed and tested
by a human at each step: architecture options were compared and chosen
deliberately, every phase was run and inspected before moving on, and several
defects found here — the diagnostic-drain fallback swallowing two live calls,
an answer key leaking into the patient prompt, an unbounded correction loop
consuming a call, a readiness gate that passed against the wrong server — were
caught by reading real call output and real logs, then fixed and pinned with
regression tests. The repository did not write itself, and the commit history
shows the sequence.

## Repository safety

- `calls/` — raw output from every call, including diagnostics and smoke
  tests — **is gitignored** and stays local.
- `submission_calls/` holds only the ten reviewed calls, containing transcripts
  and MP3s and nothing else. No metadata, event logs, or runtime state.
- `.env`, `logs/` and `runtime/` (the call ledger) are gitignored. No
  credential, token, account SID or API key is committed.

## Loom videos

- Project walkthrough: *[Add public Loom URL]*
- AI debugging walkthrough: *[Add public Loom URL]*
