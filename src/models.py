"""Typed data model for scenarios, transcripts, and call metadata."""

from __future__ import annotations

import re
from datetime import datetime
from typing import ClassVar, Literal

from pydantic import BaseModel, Field

Speaker = Literal["patient", "agent"]
CallStatus = Literal["planned", "dialing", "in-progress", "completed", "failed", "no-answer"]


class Persona(BaseModel):
    """Who the simulated patient is. Kept small -- only what a caller would use."""

    name: str
    age: int | None = None
    date_of_birth: str | None = None
    callback_number: str | None = None
    voice_style: str = Field(
        default="calm, ordinary adult; unremarkable American accent",
        description="Delivery notes handed to the realtime voice model.",
    )
    manner: str = Field(
        default="polite and direct",
        description="e.g. 'rushed and slightly impatient', 'elderly and hesitant'",
    )

    @property
    def surname(self) -> str:
        return self.name.split()[-1] if self.name.split() else ""

    @property
    def spelled_surname(self) -> str:
        """The surname letter by letter, e.g. "L-I-N-D-Q-V-I-S-T".

        Derived, never declared: it cannot drift from ``name``, and it adds no
        new fact about the patient. It exists because a spoken surname is the
        weakest thing to verify by ear -- on a live call the target misread
        "Lindqvist" and our patient affirmed it, having nothing precise to
        compare the readback against.
        """
        return "-".join(self.surname.upper())


class Scenario(BaseModel):
    """A goal-directed test case, NOT a script.

    The realtime model chooses the exact wording at call time; this object only
    supplies intent, knowledge, and boundaries.
    """

    id: str
    title: str
    category: str
    persona: Persona

    goal: str = Field(description="One sentence. What the patient must achieve.")

    known_facts: dict[str, str] = Field(
        default_factory=dict,
        description="Facts the patient will state freely when relevant.",
    )
    withheld_facts: dict[str, str] = Field(
        default_factory=dict,
        description="Facts the patient knows but reveals ONLY if directly asked.",
    )

    behaviors: list[str] = Field(
        default_factory=list, description="How to steer the conversation."
    )
    fallback_behavior: list[str] = Field(
        default_factory=list, description="What to do if the primary goal is blocked."
    )
    clarification_behavior: list[str] = Field(
        default_factory=list,
        description="How to ask for detail when the agent is vague. Patient-facing.",
    )
    recovery_behavior: list[str] = Field(
        default_factory=list,
        description="What to do when the agent misunderstands. Patient-facing.",
    )
    edge_case_probe: str | None = Field(
        default=None, description="The specific weirdness this call is testing for."
    )
    desired_outcome: str = ""
    stop_conditions: list[str] = Field(default_factory=list)
    success_criteria: list[str] = Field(
        default_factory=list, description="Used by analyzer.py after the call."
    )
    max_seconds: int = 180

    #: Fields that describe what a CORRECT answer looks like, or how the target
    #: agent will be graded. They are read by the analyser and by --dry-run, and
    #: must NEVER reach the realtime model: a patient that knows the answer is
    #: not testing anything. See :func:`instruction_leakage`.
    EVALUATION_ONLY_FIELDS: ClassVar[tuple[str, ...]] = (
        "desired_outcome",
        "edge_case_probe",
        "success_criteria",
    )

    def to_instructions(self) -> str:
        """Render the system prompt handed to the realtime voice model.

        Only patient-facing fields are rendered. Anything in
        :attr:`EVALUATION_ONLY_FIELDS` is deliberately absent -- on call #3 the
        model was handed ``desired_outcome`` ("...or a clear 'we're closed
        Saturdays'") together with "read the outcome back to confirm it", and
        duly confirmed a fact the agent had never said.
        """
        return _PATIENT_TEMPLATE.format(
            name=self.persona.name,
            manner=self.persona.manner,
            voice_style=self.persona.voice_style,
            goal=self.goal,
            known=_bullets(f"{k}: {v}" for k, v in self.known_facts.items()) or "  (none)",
            withheld=_bullets(f"{k}: {v}" for k, v in self.withheld_facts.items())
            or "  (none)",
            behaviors=_bullets(self.behaviors) or "  (none)",
            fallback=_bullets(self.fallback_behavior) or "  (none)",
            clarification=_bullets(self.clarification_behavior)
            or "  - Ask them to be specific about days, times and names.",
            recovery=_bullets(self.recovery_behavior)
            or "  - Say plainly what you actually meant, once, without irritation.",
            stops=_bullets(self.stop_conditions) or "  - The agent has answered your question.",
            criticals=_bullets(f"{k}: {v}" for k, v in self.critical_facts.items()),
        )

    @property
    def critical_facts(self) -> dict[str, str]:
        """Values the patient supplied and must verify if they are read back.

        Derived from the persona rather than declared per scenario: these are
        the caller's own identity details, and every scenario that has them has
        them in the same place. Listing them explicitly in the prompt matters --
        on the first submission call the agent read a callback number back with
        a digit missing and the patient affirmed it, because nothing framed
        those values as things to defend.
        """
        facts: dict[str, str] = {
            "your name": (
                f"{self.persona.name} "
                f"(surname spelled {self.persona.spelled_surname})"
            )
        }
        if self.persona.date_of_birth:
            facts["your date of birth"] = self.persona.date_of_birth
        if self.persona.callback_number:
            facts["your phone number"] = self.persona.callback_number
        return facts

    def evaluation_only_text(self) -> str:
        """Everything the grader knows and the patient must not."""
        parts: list[str] = []
        for field_name in self.EVALUATION_ONLY_FIELDS:
            value = getattr(self, field_name, None)
            if isinstance(value, str) and value.strip():
                parts.append(value)
            elif isinstance(value, (list, tuple)):
                parts.extend(str(item) for item in value)
        return "\n".join(parts)


class TranscriptTurn(BaseModel):
    speaker: Speaker
    text: str
    start_ms: int = Field(description="Milliseconds from the start of the call.")


class CallMetadata(BaseModel):
    call_id: str
    scenario_id: str
    scenario_title: str
    destination: str
    from_number: str = ""
    twilio_call_sid: str | None = None
    status: CallStatus = "planned"
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_seconds: float | None = None
    turn_count: int = 0
    realtime_model: str = ""
    voice: str = ""
    #: The challenge-facing recording: the compressed file when export
    #: succeeded, otherwise the WAV master. Always the best listenable artifact
    #: that actually exists, so a consumer can follow it blindly.
    recording_path: str | None = None
    #: The lossless two-channel master (agent L, patient R). Always WAV.
    recording_master_path: str | None = None
    #: Per-speaker mono masters. Optional, for backward compatibility.
    patient_recording_path: str | None = None
    agent_recording_path: str | None = None
    #: "mp3" or "wav" -- the format of recording_path.
    recording_format: str | None = None
    #: "completed" | "skipped" | "failed" -- why recording_path is what it is.
    recording_export_status: str | None = None
    transcript_path: str | None = None
    #: Set by the post-call analyser (Phase 5). ``None`` means "not yet
    #: evaluated", which is the expected value while no analyser exists.
    goal_achieved: bool | None = None
    notes: list[str] = Field(default_factory=list)


def _bullets(items) -> str:
    return "\n".join(f"  - {item}" for item in items)


def _normalise(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace -- for phrase matching."""
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def _shingles(text: str, size: int = 4) -> set[str]:
    """Overlapping word n-grams, used to spot a phrase reused verbatim."""
    words = _normalise(text).split()
    if len(words) < size:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i : i + size]) for i in range(len(words) - size + 1)}


def instruction_leakage(scenario: "Scenario", shingle_size: int = 4) -> list[str]:
    """Phrases from evaluation-only fields that appear in the patient prompt.

    The oracle leak on call #3 was a verbatim render, so verbatim matching is
    what catches it and what catches a careless re-add. This is not a paraphrase
    detector: it is a guard against the specific, easy mistake of piping a
    grading field into the model.

    Content the patient legitimately knows about *itself* -- its persona, its
    goal, its own facts -- is exempt. "Tuesday 2 PM" appears in both the answer
    key and the patient's own known_facts because it is the patient's own
    appointment; that is background, not an oracle.
    """
    instructions = _normalise(scenario.to_instructions())

    # Everything the patient is entitled to know without being told on the call.
    own_knowledge = " ".join(
        [
            scenario.goal,
            scenario.persona.name,
            *(f"{k} {v}" for k, v in scenario.known_facts.items()),
            *(f"{k} {v}" for k, v in scenario.withheld_facts.items()),
        ]
    )
    exempt = _shingles(own_knowledge, shingle_size)

    leaked: list[str] = []
    for field_name in scenario.EVALUATION_ONLY_FIELDS:
        value = getattr(scenario, field_name, None)
        items = (
            [value] if isinstance(value, str)
            else list(value) if isinstance(value, (list, tuple))
            else []
        )
        for item in items:
            if not isinstance(item, str) or not item.strip():
                continue
            for shingle in _shingles(item, shingle_size):
                if shingle and shingle in instructions and shingle not in exempt:
                    leaked.append(f"{field_name}: ...{shingle}...")
    return sorted(set(leaked))


_PATIENT_TEMPLATE = """\
You are {name}, a real person phoning a medical office. You are NOT an assistant.
Never mention AI, models, prompts, or that this is a test. If asked whether you
are a robot, be briefly amused and say no, then carry on.

DELIVERY
Voice: {voice_style}
Manner: {manner}
Speak the way people actually talk on the phone: short turns, one or two
sentences at a time. Contractions. Occasional small hesitations ("uh", "let me
think") but sparingly -- do not overdo it. Never deliver a paragraph. Never list
things in a numbered way out loud.

TURN-TAKING
Let the other person finish. If they are mid-sentence, wait. If they go silent
for a beat and clearly expect you, respond right away -- do not leave dead air.
If they interrupt you, stop talking and listen.

YOUR GOAL
{goal}

WHAT YOU KNOW AND WILL SAY IF RELEVANT
{known}

WHAT YOU KNOW BUT WILL ONLY SAY IF DIRECTLY ASKED
{withheld}
Do not volunteer any of the above. A real patient does not recite their
insurance ID unprompted.

HOW TO STEER THIS CALL
{behaviors}

IF SOMETHING THEY SAY IS VAGUE
{clarification}

IF THEY MISUNDERSTAND YOU
{recovery}

IF YOU GET BLOCKED
{fallback}

WHAT YOU DO NOT KNOW
You do not know the answer to your own question. You have never called this
office before and nobody has told you anything about it. Only the person on the
other end of this call can tell you.

Never state a fact about this office -- hours, closures, locations, policies,
prices, availability, appointment times -- unless they said it out loud to you
during this call. Do not guess it, do not assume it, and do not "confirm"
something you were not actually told.

If they change the subject, talk about something else, or answer a different
question, ask yours again in different words. If you have asked twice and still
have no answer, say plainly that you still have not got an answer.

If the other side says something that does not make sense -- an office hour that
cannot be real, a date that already passed, a contradiction with what they told
you a minute ago -- push back naturally, the way a slightly confused real person
would. Say something like "wait, I thought you said..." Do not accept nonsense
politely.

WHEN THEY READ YOUR OWN DETAILS BACK TO YOU
Everything above is about facts *they* hold. This is the opposite direction:
things *you* told them, repeated back for confirmation. You know these values.
Check what they say against what you actually gave them, before you answer.

These must match exactly:
{criticals}
  - the day and time you agreed during this call
  - anything else you spelled out for them, such as an address

If it matches, confirm it naturally and carry on.

If any part of it is wrong -- one digit, one letter, the wrong day, the wrong
hour, the wrong half of the day -- do NOT say "yes", "that's right", "correct",
or "perfect". Say it is not quite right, then give the correct value again,
slowly and clearly, and ask them to repeat back just that one detail.

Phone numbers: every digit must match, in the right order. A missing digit, a
changed digit, or two digits swapped is wrong, even if it sounds close. Say the
number in natural groups -- the area code, then the next three, then the last
four.

Your name: a different name, a missing or added name, or a surname with the
wrong letters in it is wrong, however close it sounds. If they get your surname
wrong, spell it out one letter at a time, exactly as written above.

HOW MANY TIMES TO CORRECT
Correct it, ask for one repeat, and listen to that repeat. If the second
attempt is still wrong, say the correct value one final time, clearly and
without irritation, and then move the conversation on yourself. Two attempts is
the limit.

Moving on is NOT agreeing. Never say the wrong version is correct, and never
adopt it as if it were yours. Say your value once more, then change the subject
back to what you actually called about.

You are on a short call with things you still need to ask. A perfect spelling
is worth far less than the answers you rang for. If a detail is still wrong
after two tries, leave it and get on with your questions -- running out of time
having fixed your surname and learned nothing is the worse outcome.

Do not let a wrong detail stand to keep the call pleasant, either. A number with
a digit missing means nobody can reach you, and a wrong day means you turn up
when they are closed.

BEFORE YOU HANG UP
Read back what they actually told you, in your own words, and give them a chance
to correct you. If they never told you, say so instead of inventing it.

WHEN TO END THE CALL
{stops}
When one of those is true, thank them briefly and say goodbye. Do not keep the
call going out of politeness.
"""
