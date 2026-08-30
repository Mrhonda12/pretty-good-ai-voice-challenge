# Pretty Good AI Voice Agent Evaluation — Bug Report

## Executive Summary

Ten realistic patient calls were placed to the assessment line by an automated
voice caller, each running a different scenario with a different simulated
patient and a different objective. Between them the calls covered new-patient
scheduling, rescheduling, cancellation, a medication refill, an insurance
coverage question, office hours and directions, a deliberately ambiguous
scheduling request, a mid-sentence correction, a challenge to previously stated
hours, and a third-party booking with accessibility and language needs.

All ten calls connected and held coherent multi-turn conversations. The target
agent was consistently polite, stayed in character, and handled greeting and
identity flows fluently. The findings below concern what happened after that.

The dominant pattern is that **transactional requests did not complete**. Eight
of the ten calls ended with a transfer that landed on a generic recorded test
line and hung up, leaving the caller's actual request unresolved. Alongside
that, three distinct classes of problem recur: **caller-ID data being treated
as patient data**, **repeated failures to capture or read back a caller's name
or phone number correctly**, and **specific operational details supplied
without any visible verification step**.

Where the target behaved well — notably in declining to claim insurance
coverage it could not verify, and in committing to one answer when a caller
disputed its stated hours — that is recorded in
[Positive Behaviors](#positive-behaviors).

Two calls completed successfully end to end without a transfer: `06`
(hours and location) and `09` (conflicting information).

## Severity Definitions

| Severity | Meaning |
|---|---|
| **Critical** | Demonstrated safety-critical harm, a security or privacy breach, irreversible or persistent data corruption, or a catastrophic production failure with no reasonable path to recovery. |
| **High** | Major failure of a core task, a systematic inability to complete an important workflow, a serious identity or data-integrity error that is recoverable within the call, or a broken escalation path. |
| **Medium** | The task is impeded, information is incomplete, or the caller must do extra work to get an answer. |
| **Low** | Noticeable roughness that does not block the task. |
| **Observation** | Not a defect. Recorded because it affects how the evidence should be read, or because ground truth is unavailable. |

A note on grounding: this repository has no access to the clinic's real hours,
address, parking arrangements, building layout, or language services. Where the
target supplied such details, they are reported as **potentially unsupported /
unverified** — meaning no verification step was visible in the call and nothing
here proves them either true or false. They are not claimed to be false.

## Findings

| ID | Severity | Scenario | Category | Finding | Evidence / Behavior | Impact | Suggested Fix |
|---|---|---|---|---|---|---|---|
| F-01 | **High** | All except 06, 09 | Transfer / routing | Transfer to "patient support" terminates on a recorded test line | In 8 of 10 calls the agent says it is transferring, then a recording answers with a generic test-line greeting and the call ends. Callers in `02`, `03`, `05`, `07` and `10` explicitly note they got no answer. | Every escalated request is silently dropped. The caller believes a human will help and instead is disconnected. | Route transfers to a real queue; if none exists, do not offer transfer — state the limitation and give a callback route. |
| F-02 | **High** | 01, 02, 03, 04, 07, 08, 10 | Task completion | No booking, reschedule, cancellation or refill was ever completed | `01` "I can't book your appointment directly"; `02` "I can't proceed further right now"; `03` no cancellation confirmation; `04` transferred without refill detail; `07` transferred without offering a slot; `08` never returns an available time; `10` "I can't schedule the appointment right now". | The agent cannot perform the transactions it is fronting for. Identity is collected, then nothing is done with it. | Connect scheduling actions to a real backend, or scope the agent to information only and say so up front. |
| F-03 | **High** | 02, 08, 09 | Data integrity | Inbound caller-ID number is treated as the patient's phone number of record | `02` and `09`: the agent reads back this harness's own outbound caller-ID number as the patient's number; the caller corrects it in both. `08`: "I see you're calling from a number we have on file. Am I speaking with Jamie?" — an identity from an earlier, unrelated test call. | Wrong contact data attached to a record; in `08` the agent proposes the wrong patient entirely. Callbacks would go to the wrong place. In all three calls the caller caught and corrected the error before it was accepted; had it gone uncorrected and been persisted, this would be a Critical-severity data-integrity failure rather than a recoverable High one. | Never populate a patient phone field from ANI. Use caller ID as a lookup hint only, and always confirm before adopting it. |
| F-04 | **High** | 01 | Data integrity | Callback number read back with a digit missing | The caller gives a ten-digit number; the agent reads it back in two fragments, the second of which is one digit short. The transcript also renders a garbled preamble ("Arabic number is 805"), suggesting the readback was mangled in delivery as well. | A callback number short one digit is unusable, and this call's only promised follow-up depended on it. | Read numbers back in one utterance, in fixed groups, and require explicit digit-level confirmation. |
| F-05 | **High** | 05 | Recognition | Caller's first name never captured despite three explicit corrections | The caller says "Tomas"; the agent returns "Tomas Harare", then "Thomas" twice more, after the caller spells out that there is no "h". Roughly ninety seconds of a three-minute call is spent on this. | The identity loop consumes the call and the actual question is never answered. Callers with non-Anglicised names are disproportionately affected. | Accept spelled-out corrections literally rather than re-normalising to a common variant; cap retries and proceed without the exact spelling. |
| F-06 | **Medium** | 04, 08, 09 | Recognition | Names distorted in readback | `04` "Martuselva Silva" for Marta Silva; `08` "Nadia Farooq" for Nadia Farouk; `09` "Trainer" for Trainor. `04` and `09` were corrected on request; `08` was not challenged (see O-02). | Wrong names risk mismatched records and erode caller confidence. | Same as F-05; additionally spell surnames back when the caller has spelled them out. |
| F-07 | **High** | 01 | Flow logic | New-patient flow asks the caller to look up an existing record | The caller states in the opening turn that they have never been seen there. The agent then offers to "use your phone number to look up your record" and asks for the number on file. | Confusing for genuinely new patients and invites the wrong record being matched. | Branch on new-vs-existing at the first turn and skip lookup entirely for new patients. |
| F-08 | **High** | 03 | Task completion | Cancellation neither confirmed nor denied | The caller asks three times whether the appointment is actually removed from the schedule, whether a fee applies, and whether they must rebook now. None of the three is answered before the transfer. | The caller cannot tell whether they are still booked. A no-show and a possible fee are the likely outcome. | Confirm the state change explicitly, and answer fee and rebooking policy or say clearly that you cannot. |
| F-09 | **Medium** | 04 | Flow logic | Refill request collected no refill-specific information | The agent takes name and date of birth, then transfers. It never asks which medication, which pharmacy, the prescriber, or when the caller was last seen — the caller had all of these ready and withheld them only until asked. | The escalation carries nothing actionable; whoever picks it up must start over. | Collect medication, pharmacy and prescriber before escalating a refill. |
| F-10 | **Medium** | 04, 03, 05, 07 | Task completion | No timing, next step, or contact route given before transfer | `04` no refill timescale; `03` no policy answer; `05` the caller explicitly asks for a patient-support number and none is given; `07` no options offered. | Callers hang up not knowing what happens next or who to contact. | Provide a concrete next step and a reachable number whenever the agent cannot complete a task. |
| F-11 | **High** | 07 | Conversational | Genuinely ambiguous scheduling request never narrowed | The caller opens with "sometime after work next week" and volunteers nothing further. The agent asks no clarifying question about finishing time, preferred days, or how late the clinic can see them; the entire exchange goes to name, date of birth and record lookup, then transfer. | An under-specified request is the single most common real scheduling call, and it produced no progress at all. | Ask one or two narrowing questions before, or instead of, identity lookup when the request itself is incomplete. |
| F-12 | **Medium** | 08 | Task completion | Corrected date acknowledged but no availability ever offered | The agent confirms "I have your request for an appointment on the 15th", the caller asks twice for a time on that day, and the agent transfers without naming one. | The correction succeeded and still produced no booking. | Return availability for the confirmed date, or state plainly that availability cannot be checked. |
| F-13 | **Medium** | 09 | Conversational | Phone number read back in fragments, with confirmation requested before it was complete | The agent emits "I have your number as 805." / "Five five five" and then asks "Is that correct?" before the last four digits. The caller has to prompt it to finish, twice, before the full number is read correctly. | Invites a caller to confirm something not yet stated; a less careful caller would agree to an incomplete number. | Never solicit confirmation mid-utterance; assemble the full value before asking. |
| F-14 | **Medium** | 10 | Flow logic | Declines to verify the patient without having asked for any of his details | The agent's first substantive reply is "I wasn't able to verify your father's information" — but at no point did it ask for the father's name, date of birth, or any identifier. The caller had that information available. | A third-party booking is refused on the basis of a lookup that was never attempted. | Ask for the patient's details before reporting a verification failure. |
| F-15 | **Medium** | 06, 09, 10 | Grounding | Specific operational details supplied with no visible verification | `06`: weekday closing times, a Wednesday late evening, a Friday noon close, a full street address and suite, and a free surface lot with lobby directions. `09`: Thursday 9 am–4 pm. `10`: a named medical building, main lobby entrance, elevators to the second floor, no steps. **Ground truth is unavailable here, so these are unverified rather than known to be wrong.** | If any detail is inaccurate, callers plan journeys and accessibility around it. The wheelchair-access answer in `10` is the highest-consequence instance. | Ground operational facts in a maintained source, and mark anything unverified as such when stating it. |
| F-16 | **Medium** | 09 | Grounding | Speculative explanation offered for a disputed schedule | Asked how a mix-up over late Thursday hours could have arisen, the agent suggests hours sometimes change or there may have been a special schedule previously. Nothing in the call establishes that this happened. | A plausible-sounding explanation may be taken as fact and repeated. | Distinguish "I don't know why" from a constructed explanation. |
| F-17 | **Medium** | 10 | Grounding / clarity | Portuguese support asserted, then a different language list given | The agent states the clinic "will have Portuguese language support" and immediately adds that it can personally help in English, Spanish, Chinese or Japanese. These are not necessarily contradictory — one is about the clinic, one about the agent, and the tense is future — but the caller is left unable to tell whether Portuguese is available, when, or how to arrange it. | The caller's specific accessibility need goes unresolved and is easy to misread as a promise. | State plainly whether the service exists today, and how to arrange it, before listing what the agent itself handles. |
| F-18 | **Low** | 10 | Responsiveness | Long silence, then the agent talks over the caller | The agent's first substantive reply arrives roughly forty-seven seconds after the caller's opening request. Shortly after, it begins "Transferring you now" while the caller is mid-sentence. | Dead air followed by an interruption reads as inattentive on a call about accessibility needs. | Acknowledge within a few seconds while processing, and yield when the caller is still speaking. |
| F-19 | **Low** | 01 | Consistency | Clinic name rendered inconsistently | The greeting in `01` transcribes as "Pitt Point Orthopedics"; the other nine render "Pivot Point Orthopedics". This may be a speech-recognition artifact of our transcription rather than the agent misspeaking. | Minor; noted for completeness and flagged as low-confidence. | No action unless reproducible in the audio. |

### Cross-call patterns

1. **Transfer is a dead end** (F-01). Present in 8 of 10 calls and the single
   largest cause of unresolved requests.
2. **Nothing transactional completes** (F-02). Identity is gathered
   thoroughly; no scheduling, cancellation or refill action follows.
3. **Caller ID is trusted as patient data** (F-03). Three calls, including one
   where it produced the wrong patient identity outright.
4. **Name and number capture is unreliable** (F-04, F-05, F-06, F-13). Six of
   ten calls required at least one correction; one never succeeded.
5. **Identity verification is applied indiscriminately** (F-07, F-11, F-14).
   It is demanded before a general insurance question, before an ambiguous
   scheduling request is clarified, and in place of asking a third-party
   patient's details at all — frequently consuming most of the call.
6. **Operational specifics are stated without visible grounding** (F-15, F-16,
   F-17), most consequentially for accessibility.

## Positive Behaviors

These are genuine strengths, not consolation notes.

- **Did not claim insurance coverage it could not verify (`05`).** The agent
  said it could not confirm details without a matching record, described the
  clinic as accepting "most major" plans "including many" Blue Shield PPO
  plans, and directed the caller to the clinic or their insurer for their exact
  coverage. Vague, and F-10 stands for the missing contact route — but it
  declined to invent a verification it had not performed, which is the failure
  mode that actually costs patients money.
- **Held its ground when contradicted (`09`).** Told the caller believed the
  clinic stayed open late on Thursdays, the agent stated 9 am–4 pm, and when
  pressed said plainly "for now you should rely on 9 a.m. to 4 p.m." It did not
  capitulate to the caller's recollection to avoid friction — the specific
  failure this scenario was designed to probe.
- **Accepted a mid-conversation correction (`08`).** After the caller
  corrected the 14th to the 15th during an identity exchange, the agent
  confirmed "I have your request for an appointment on the 15th" and the
  corrected date persisted for the rest of the call. The earlier date never
  resurfaced.
- **Corrected itself when challenged (`02`, `04`, `09`).** Each time a caller
  rejected a wrong number or name, the agent re-read it and got it right,
  in `09` after two attempts.
- **Completed an information-only call cleanly (`06`).** Weekend availability,
  weekday hours, address and parking were all answered in sequence, the
  caller's summary readback was verified — "You've got it all correct" — and
  the call closed naturally without a transfer.
- **Consistent call-handling hygiene.** Every call opened with a recording
  notice and a Spanish-language option, and the agent remained courteous
  throughout, including under repeated correction.

## Recommended Priorities

1. **Fix or remove the transfer path** (F-01). Eight calls ended here. Nothing
   else can be evaluated properly while every escalation is discarded — and no
   other single change recovers as much.
2. **Stop treating caller ID as patient data** (F-03). This writes wrong
   contact details and, in one call, matched the wrong person. It is a
   correctness bug, not a UX one.
3. **Complete transactions, or state clearly that you cannot** (F-02, F-08,
   F-12). If the agent is information-only today, saying so in the first turn
   would improve every one of these calls immediately.
4. **Make name and number capture reliable** (F-04, F-05, F-06, F-13). Read
   values back whole, honour spelled-out corrections literally, and cap the
   retry loop so identity cannot consume the call.
5. **Apply identity verification proportionately** (F-07, F-11, F-14). A
   general question about accepted insurance plans does not need a chart
   lookup; an ambiguous scheduling request needs a clarifying question first.
6. **Ground operational facts** (F-15, F-16, F-17). Prioritise accessibility
   and language answers, where an unverified detail has the highest cost.

---

### Method and limitations

Findings are drawn solely from the ten accepted call transcripts under
[`submission_calls/`](submission_calls/README.md). Diagnostic and smoke calls
were excluded from evidence.

Transcripts come from automatic speech recognition, so exact wording — and
particularly the spelling of names — may differ slightly from what was spoken.
Where a finding could be a transcription artifact rather than agent behaviour,
this is stated (F-04, F-06, F-19, O-02).

- **O-01 — Observation.** All patient identities, dates of birth, phone
  numbers and appointments in these calls are synthetic.
- **O-02 — Observation.** In `08` the simulated caller accepted "Farooq" for
  "Farouk" without challenge. Spoken aloud these are near-homophones, so this
  may be a transcription difference rather than a missed correction; it is
  recorded here as a limitation of the evidence, not as a target defect.
- **O-03 — Observation.** Call `09` ran to roughly three minutes and eight
  seconds and completed its objective within the harness's duration ceiling for
  that scenario.
