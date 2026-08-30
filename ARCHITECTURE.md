# Architecture

This is a Python harness that places real outbound phone calls and plays a
simulated patient on them. Twilio Programmable Voice dials the assessment line
and fetches TwiML from a FastAPI server, which answers with
`<Connect><Stream>` — the bidirectional form, so Twilio both sends us the
callee's audio and plays back whatever we send. Twilio then opens a WebSocket
to `/media-stream`, and for the life of the call a relay pumps audio in both
directions: inbound frames go to an OpenAI Realtime session over a second
WebSocket, and the model's speech is returned to Twilio. Both legs carry 8 kHz
G.711 μ-law — Twilio calls it `audio/x-mulaw`, the Realtime GA API calls it
`audio/pcmu` — so base64 payloads are forwarded **verbatim with no resampling
or transcoding**, which is the main reason this design was chosen over a
cascaded speech-to-text → LLM → text-to-speech pipeline. The model is
`gpt-realtime-2.1`, configured per call with instructions generated from a
scenario object; server-side voice-activity detection handles turn-taking, and
barge-in is handled explicitly by clearing Twilio's buffered playback and
truncating the model's response to the audio Twilio's own clock says was
actually heard. Twilio must be able to reach the server, so a public tunnel
(ngrok) fronts it and its forwarding URL is the only source of the media-stream
URL.

Because every frame already passes through the relay, recording is a passive
tap rather than a separate service: inbound and outbound frames are decoded from
μ-law to 16-bit PCM and *placed* on a shared millisecond timeline — Twilio's
media timestamps for the agent, a playback cursor for the patient — so silence,
gaps and overlapping speech survive rather than being concatenated away. Each
call writes `agent.wav`, `patient.wav` and a stereo `combined.wav` (agent left,
patient right), and after those are safely on disk a compressed
`combined.mp3` is derived from the master; the encoder runs last precisely so a
failure there cannot cost the call, the masters, or the transcript. Transcripts
carry both speakers — the agent's side from the Realtime API's input
transcription, the patient's from its own output transcript — timestamped
against the same call clock. Dialling is gated by several independent controls:
the destination is hardcoded in a single module and every dial path must obtain
an authorisation from it, a readiness check confirms the serving process is in
production mode and running the scenario about to be dialled, and a persistent
on-disk ledger enforces a cooldown across separate process invocations. All ten
patient scenarios are goal-driven rather than scripted — the model chooses its
own wording — and fields describing what a *correct* answer looks like are
deliberately excluded from the prompt so the simulated patient cannot know the
answers it is calling to obtain.

## Data flow

```
Twilio call
  -> FastAPI  POST /twiml        (<Connect><Stream>)
  -> Twilio Media Stream         WS /media-stream        8 kHz mu-law
  -> Python realtime relay       verbatim passthrough, both directions
  -> OpenAI Realtime API         gpt-realtime-2.1, audio/pcmu
  -> relay back to Twilio        + barge-in clear / truncate

artifacts, per call:
  transcript.txt   both speakers, timestamped
  metadata.json    call id, scenario, duration, termination reason
  events.json      relay event log
  audio/agent.wav      mono   16-bit 8 kHz
  audio/patient.wav    mono   16-bit 8 kHz
  audio/combined.wav   stereo 16-bit 8 kHz   (agent L, patient R)
  audio/combined.mp3   stereo 32 kbps        (derived from the master)
```
