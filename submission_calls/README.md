# Submission calls

These are the ten reviewed calls for the Pretty Good AI voice challenge. Each
one is a real outbound phone call placed by the automated caller in this
repository to the assessment line, recorded end to end.

Every call runs a different scenario, with a different simulated patient and a
different objective. The caller decides what to say turn by turn — nothing is
scripted — and steers toward its goal while responding to whatever the target
agent actually says.

Smoke tests and diagnostic runs are deliberately excluded; only the ten
reviewed calls appear here.

## The calls

| # | Scenario | Transcript | Audio |
|---|----------|------------|-------|
| 01 | New appointment | [transcript.txt](01-appointment-new/transcript.txt) | [combined.mp3](01-appointment-new/combined.mp3) |
| 02 | Reschedule | [transcript.txt](02-appointment-reschedule/transcript.txt) | [combined.mp3](02-appointment-reschedule/combined.mp3) |
| 03 | Cancellation | [transcript.txt](03-appointment-cancel/transcript.txt) | [combined.mp3](03-appointment-cancel/combined.mp3) |
| 04 | Medication refill | [transcript.txt](04-refill/transcript.txt) | [combined.mp3](04-refill/combined.mp3) |
| 05 | Insurance | [transcript.txt](05-insurance/transcript.txt) | [combined.mp3](05-insurance/combined.mp3) |
| 06 | Hours and location | [transcript.txt](06-hours-location/transcript.txt) | [combined.mp3](06-hours-location/combined.mp3) |
| 07 | Ambiguous scheduling | [transcript.txt](07-ambiguous-scheduling/transcript.txt) | [combined.mp3](07-ambiguous-scheduling/combined.mp3) |
| 08 | Interruption / barge-in | [transcript.txt](08-interruption/transcript.txt) | [combined.mp3](08-interruption/combined.mp3) |
| 09 | Conflicting information | [transcript.txt](09-conflicting-info/transcript.txt) | [combined.mp3](09-conflicting-info/combined.mp3) |
| 10 | Edge case | [transcript.txt](10-edge-case/transcript.txt) | [combined.mp3](10-edge-case/combined.mp3) |

## Format

**`combined.mp3`** is the whole conversation on one timeline, in stereo:

- **left channel** — the target agent
- **right channel** — the simulated patient

8 kHz, the rate the phone line actually carried, so nothing has been
upsampled or invented. Silences, pauses and moments where both sides talk at
once are preserved as they happened; the audio is not stitched together from
separate halves.

**`transcript.txt`** carries both speakers with timestamps from the start of
the call, so a line in the transcript can be found in the audio.

## A note on the patient details

Every name, date of birth, phone number and appointment in these calls is
invented for testing. The personas are fictional, the numbers are reserved
`555` test numbers, and no real patient information appears anywhere in this
folder.
