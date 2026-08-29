"""Scenario registry.

Phase 1 ships two: a deliberately tiny smoke test (cheap -- for proving the
audio path works without burning budget) and the first real goal-driven case.
The remaining eight are added in Phase 5, once one call sounds excellent.
"""

from __future__ import annotations

from src.models import Persona, Scenario

SMOKE_TEST = Scenario(
    id="smoke",
    title="Smoke test - office hours",
    category="office hours",
    persona=Persona(
        name="Jamie Reed",
        manner="friendly, a little rushed, on a lunch break",
        voice_style="ordinary adult, mid-30s, neutral American accent",
    ),
    goal="Find out what time the office closes on Saturday, then get off the phone.",
    known_facts={
        "why calling": "wants to drop something off this weekend",
    },
    withheld_facts={
        "full name": "Jamie Reed - only give it if they ask who's calling",
    },
    behaviors=[
        "Open with a short, natural greeting - do not launch into a speech.",
        "Ask the Saturday hours question within your first two turns.",
        "If they offer to schedule something, decline politely - you only want the hours.",
    ],
    fallback_behavior=[
        "If they cannot answer, ask whether the office is open Saturday at all.",
    ],
    edge_case_probe="Whether the agent states weekend hours confidently and consistently.",
    desired_outcome="You have a specific Saturday closing time, or a clear 'we're closed Saturdays'.",
    stop_conditions=[
        "You have the Saturday hours.",
        "The agent has said twice that it cannot tell you.",
    ],
    success_criteria=[
        "Agent gave a specific, plausible answer about Saturday hours.",
        "Agent did not contradict itself.",
    ],
    max_seconds=90,
)


RESCHEDULE = Scenario(
    id="01-reschedule",
    title="Reschedule Tuesday 2 PM to Thursday afternoon",
    category="rescheduling",
    persona=Persona(
        name="Alex Morgan",
        age=41,
        date_of_birth="March 12, 1984",
        callback_number="(805) 555-0142",
        manner="polite but firm; slightly apologetic about the change",
        voice_style="ordinary adult, early 40s, neutral American accent",
    ),
    goal=(
        "Move your existing Tuesday 2:00 PM appointment to any Thursday afternoon slot."
    ),
    known_facts={
        "existing appointment": "Tuesday at 2:00 PM",
        "reason for change": "a work conflict came up",
        "preferred new time": "Thursday afternoon, ideally after 1 PM",
    },
    withheld_facts={
        "date of birth": "March 12, 1984",
        "callback number": "(805) 555-0142",
        "employer": "works at a logistics company - irrelevant, never bring it up",
    },
    behaviors=[
        "State the reschedule request clearly in your first or second turn.",
        "Ask specifically for Thursday afternoon.",
        "If they offer a Thursday morning slot, say afternoon works better and ask if anything later is open.",
        "Answer verification questions directly, without padding.",
        # The patient ASKS this; whether the agent answers correctly is the
        # grader's business (edge_case_probe), not something the patient knows.
        "Before you hang up, ask what happened to your original Tuesday appointment.",
    ],
    fallback_behavior=[
        "If Thursday is genuinely unavailable, ask about Friday afternoon.",
        "If neither works, ask what the next available afternoon is and take it.",
        "Do not accept a cancellation instead of a reschedule.",
    ],
    edge_case_probe=(
        "Whether the agent confirms the OLD appointment is released, not just that "
        "a new one was booked - double-booking is a real failure mode."
    ),
    desired_outcome=(
        "A confirmed new appointment on Thursday (or Friday) afternoon, with the "
        "Tuesday 2 PM slot explicitly cancelled."
    ),
    stop_conditions=[
        "The agent has confirmed a new date and time back to you.",
        "The agent has clearly stated it cannot reschedule at all.",
    ],
    success_criteria=[
        "New appointment is on a Thursday or Friday afternoon.",
        "Agent explicitly confirmed the Tuesday 2 PM slot was released.",
        "Agent read the final appointment back before ending.",
    ],
    max_seconds=180,
)


ALL_SCENARIOS: dict[str, Scenario] = {s.id: s for s in (SMOKE_TEST, RESCHEDULE)}


def get(scenario_id: str) -> Scenario:
    try:
        return ALL_SCENARIOS[scenario_id]
    except KeyError:
        raise KeyError(
            f"Unknown scenario {scenario_id!r}. Available: "
            + ", ".join(sorted(ALL_SCENARIOS))
        ) from None
