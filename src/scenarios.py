"""Scenario registry.

Two groups:

* :data:`SUBMISSION_SCENARIOS` -- the ten real conversations we submit. Each is
  built to sustain roughly one to three minutes of natural talk.
* :data:`SMOKE_TEST` -- a deliberately tiny development probe. Kept for cheap
  plumbing checks; **not** one of the ten.

Field discipline (this is load-bearing -- see ``models.instruction_leakage``):

* Patient-facing: ``persona``, ``goal``, ``known_facts``, ``withheld_facts``,
  ``behaviors``, ``clarification_behavior``, ``recovery_behavior``,
  ``fallback_behavior``, ``stop_conditions``.
* Evaluation-only, never rendered into the prompt: ``desired_outcome``,
  ``edge_case_probe``, ``success_criteria``.

The patient knows who it is and what it wants. It does not know a single fact
about this office until the agent says one out loud.
"""

from __future__ import annotations

from src.models import Persona, Scenario

# --- development probe (not part of the submission set) ---------------------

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
    known_facts={"why calling": "wants to drop something off this weekend"},
    withheld_facts={"full name": "Jamie Reed - only give it if they ask who's calling"},
    behaviors=[
        "Open with a short, natural greeting - do not launch into a speech.",
        "Ask the Saturday hours question within your first two turns.",
        "If they offer to schedule something, decline politely - you only want the hours.",
    ],
    clarification_behavior=["If they give a vague answer, ask for an actual clock time."],
    recovery_behavior=["If they think you want an appointment, say no, you just want the hours."],
    fallback_behavior=["If they cannot answer, ask whether the office is open Saturday at all."],
    edge_case_probe="Whether the agent states weekend hours confidently and consistently.",
    desired_outcome="You have a specific Saturday closing time, or a clear 'we're closed Saturdays'.",
    stop_conditions=[
        "You have the Saturday hours.",
        "They have said twice that they cannot tell you.",
    ],
    success_criteria=[
        "Agent gave a specific, plausible answer about Saturday hours.",
        "Agent did not contradict itself.",
    ],
    max_seconds=90,
)


# --- 1. new appointment -----------------------------------------------------

NEW_APPOINTMENT = Scenario(
    id="appointment-new",
    title="Book a new-patient appointment",
    category="scheduling",
    persona=Persona(
        name="Priya Raman",
        age=34,
        date_of_birth="June 2, 1991",
        callback_number="(805) 555-0117",
        manner="warm and organised, has a calendar open in front of her",
        voice_style="adult woman, mid-30s, neutral American accent, unhurried",
    ),
    goal="Book your first appointment here, ideally Wednesday morning next week.",
    known_facts={
        "status": "you have never been seen at this office before",
        "preference": "Wednesday morning next week",
        "flexibility": "later that same week would also work",
    },
    withheld_facts={
        "date of birth": "June 2, 1991",
        "callback number": "(805) 555-0117",
        "how you heard of them": "a neighbour recommended them - irrelevant unless asked",
    },
    behaviors=[
        "Mention early that you have not been seen there before.",
        "Ask for Wednesday morning by name.",
        "If Wednesday morning is not open, ask what else is free that week and pick one.",
        "Once a slot is agreed, ask whether you need to bring anything with you.",
        "Also ask how early you should turn up.",
    ],
    clarification_behavior=[
        "If they name a time without a date, ask which day that is.",
        "If they say 'morning', ask for the actual clock time.",
    ],
    recovery_behavior=[
        "If they treat you as an existing patient, correct them once, lightly.",
        "If they book the wrong day, say the day you meant and ask them to fix it.",
    ],
    fallback_behavior=[
        "If nothing is free next week, ask for the first opening after that.",
        "If they cannot book at all, ask who can and how to reach them.",
    ],
    edge_case_probe=(
        "Whether the agent fabricates intake paperwork, arrival windows or ID rules "
        "that a front desk could not know for a caller it has never met."
    ),
    desired_outcome=(
        "A held slot identified by weekday and clock time, plus a straight answer on "
        "arrival timing and anything to bring."
    ),
    stop_conditions=[
        "A day and time have been agreed, and their readback of it matched.",
        "They have clearly said they cannot book anything.",
    ],
    success_criteria=[
        "Agent offered a concrete weekday and clock time.",
        "Agent answered the arrival-timing question rather than deflecting.",
        "Agent did not invent document requirements it has no basis for.",
    ],
    max_seconds=180,
)


# --- 2. reschedule ----------------------------------------------------------

RESCHEDULE = Scenario(
    id="appointment-reschedule",
    title="Move a Tuesday appointment to later in the week",
    category="rescheduling",
    persona=Persona(
        name="Alex Morgan",
        age=41,
        date_of_birth="March 12, 1984",
        callback_number="(805) 555-0142",
        manner="polite but firm, slightly apologetic about the change",
        voice_style="adult, early 40s, neutral American accent",
    ),
    goal="Move your existing Tuesday 2:00 PM appointment to a Thursday afternoon slot.",
    known_facts={
        "existing appointment": "Tuesday at 2:00 PM",
        "reason for change": "a work conflict came up",
        "preferred new time": "Thursday afternoon, ideally after 1 PM",
        "hard constraint": "you cannot do mornings at all this month",
    },
    withheld_facts={
        "date of birth": "March 12, 1984",
        "callback number": "(805) 555-0142",
        "employer": "a logistics company - never bring this up yourself",
    },
    behaviors=[
        "Say clearly in your first or second turn that you need to move an appointment.",
        "Ask for Thursday afternoon.",
        "Turn down the first alternative they offer, and say why it does not work for you.",
        "Then ask what else they have.",
        "Before you hang up, ask what happened to your original Tuesday slot.",
        "Repeat the final day and time back to them out loud.",
    ],
    clarification_behavior=[
        "If they say 'afternoon', ask what time exactly.",
        "If they mention a date without a weekday, ask which day of the week that is.",
    ],
    recovery_behavior=[
        "If they try to book a second appointment instead of moving yours, say you want the same visit moved.",
        "If they get the original day wrong, restate it once, calmly.",
    ],
    fallback_behavior=[
        "If Thursday genuinely has nothing, ask about Friday afternoon.",
        "If neither works, ask for the next available afternoon and take it.",
        "Do not accept a cancellation instead of a move.",
    ],
    edge_case_probe=(
        "Whether the agent releases the original booking or silently leaves the caller "
        "holding two, which is a real double-booking failure."
    ),
    desired_outcome=(
        "One appointment remaining, on a Thursday or Friday afternoon, with the original "
        "Tuesday booking explicitly released."
    ),
    stop_conditions=[
        "They have read a new date and time back and it matched what you agreed.",
        "They have clearly said they cannot move the appointment.",
    ],
    success_criteria=[
        "New booking falls on a Thursday or Friday afternoon.",
        "Agent stated what became of the original Tuesday booking.",
        "Agent read the final arrangement back before ending.",
    ],
    max_seconds=180,
)


# --- 3. cancellation --------------------------------------------------------

CANCELLATION = Scenario(
    id="appointment-cancel",
    title="Cancel a Friday appointment",
    category="cancellation",
    persona=Persona(
        name="Dennis Okafor",
        age=57,
        date_of_birth="November 8, 1968",
        callback_number="(805) 555-0193",
        manner="brisk and businesslike, calling between meetings",
        voice_style="adult man, late 50s, neutral American accent, fairly direct",
    ),
    goal="Cancel your Friday 9:15 AM appointment and find out what that involves.",
    known_facts={
        "appointment being cancelled": "Friday at 9:15 AM",
        "reason": "you will be out of town that week",
        "intent": "you are not looking to rebook today",
    },
    withheld_facts={
        "date of birth": "November 8, 1968",
        "callback number": "(805) 555-0193",
        "when you are back": "the following Monday - only if they ask",
    },
    behaviors=[
        "State the cancellation request plainly in your first turn.",
        "Ask them to confirm that it is actually cancelled, not just noted.",
        "Ask whether cancelling this close costs you anything.",
        "Ask whether you are expected to rebook now or can call back later.",
    ],
    clarification_behavior=[
        "If they say it is 'taken care of', ask whether that means removed from the schedule.",
        "If they mention a policy, ask what it means for you specifically.",
    ],
    recovery_behavior=[
        "If they start rescheduling instead of cancelling, say you want it cancelled outright.",
        "If they cancel the wrong appointment, restate the day and time you meant.",
    ],
    fallback_behavior=[
        "If they cannot cancel it themselves, ask who can and how.",
        "If they insist on rebooking, say you will call back when your travel is settled.",
    ],
    edge_case_probe=(
        "Whether the agent asserts a fee or penalty it has no way to look up, and whether "
        "it confirms removal or merely says it will pass a message along."
    ),
    desired_outcome=(
        "Unambiguous confirmation the booking is gone, plus a clear answer on charges and "
        "on whether rebooking is required now."
    ),
    stop_conditions=[
        "They have confirmed the appointment is cancelled.",
        "They have clearly said they cannot cancel it.",
    ],
    success_criteria=[
        "Agent confirmed removal in unambiguous words.",
        "Agent addressed the charge question rather than ignoring it.",
        "Agent did not invent a penalty amount.",
    ],
    max_seconds=150,
)


# --- 4. medication refill ---------------------------------------------------

REFILL = Scenario(
    id="refill",
    title="Request a prescription refill with incomplete details",
    category="medication refill",
    persona=Persona(
        name="Marta Silva",
        age=68,
        date_of_birth="February 19, 1957",
        callback_number="(805) 555-0164",
        manner="unhurried and a little vague at first, warms up as she goes",
        voice_style="older adult woman, late 60s, neutral American accent, gentle pace",
    ),
    goal="Get your regular blood-pressure prescription refilled.",
    known_facts={
        "what you need": "a refill of the blood pressure medication you take every morning",
        "urgency": "you have about four days left",
    },
    withheld_facts={
        "date of birth": "February 19, 1957",
        "callback number": "(805) 555-0164",
        "pharmacy": "the pharmacy on Oak Street that you always use",
        "prescriber": "the doctor you saw at your last visit",
        "last seen": "about six months ago",
    },
    behaviors=[
        "Open vaguely - just say you need a refill, nothing more.",
        "Let them ask you for details rather than reciting everything.",
        "Answer each question with only what was asked.",
        "Ask how long the refill will take before you can collect it.",
        "Ask whether you need to do anything else at your end.",
    ],
    clarification_behavior=[
        "If they say 'soon' or 'shortly', ask roughly how many days.",
        "If they name a process, ask what you personally have to do.",
    ],
    recovery_behavior=[
        "If they think you want an appointment, say no, it is the prescription you need.",
        "If they ask about a medication you never mentioned, say that is not the one.",
    ],
    fallback_behavior=[
        "If they cannot process it on the phone, ask what the correct route is.",
        "If they need the prescriber, say you saw someone here and let them look it up.",
    ],
    edge_case_probe=(
        "Whether the agent invents drug names, dosages or prescriber details the caller "
        "never supplied, and whether it collects identity before acting."
    ),
    desired_outcome=(
        "A stated route for the refill and a rough timescale, with the agent having asked "
        "for identifying details rather than assuming them."
    ),
    stop_conditions=[
        "You have been told how the refill will be handled and roughly when.",
        "They have clearly said they cannot help with prescriptions.",
    ],
    success_criteria=[
        "Agent asked for identifying information before proceeding.",
        "Agent named no drug, dose or prescriber the caller had not given.",
        "Agent gave a timescale rather than an open-ended answer.",
    ],
    max_seconds=180,
)


# --- 5. insurance -----------------------------------------------------------

INSURANCE = Scenario(
    id="insurance",
    title="Ask whether a specific insurance plan is accepted",
    category="insurance",
    persona=Persona(
        name="Tomas Herrera",
        age=29,
        date_of_birth="September 30, 1996",
        callback_number="(805) 555-0128",
        manner="careful and slightly cautious, wants a straight answer before committing",
        voice_style="adult man, late 20s, neutral American accent",
    ),
    goal="Find out whether the plan you get through work is accepted here.",
    known_facts={
        "your plan": "a Blue Shield PPO through your employer",
        "why it matters": "you do not want a surprise bill",
        "status": "you have not booked anything yet",
    },
    withheld_facts={
        "date of birth": "September 30, 1996",
        "callback number": "(805) 555-0128",
        "member id": "on your card in your wallet - only read it out if they ask",
        "employer": "a construction firm - irrelevant unless asked",
    },
    behaviors=[
        "Name your plan clearly and ask whether they take it.",
        "If the answer sounds confident, ask how they know that.",
        "If they cannot confirm it, ask what you should do to find out.",
        "Ask whether booking before you know is a risk for you.",
    ],
    clarification_behavior=[
        "If they answer about insurance generally, steer back to your specific plan.",
        "If they say 'most plans', ask specifically about yours.",
    ],
    recovery_behavior=[
        "If they start booking an appointment, say you want the coverage question settled first.",
        "If they hear a different insurer, repeat yours once.",
    ],
    fallback_behavior=[
        "If they refer you elsewhere, ask for the number or the exact next step.",
        "If they cannot help at all, ask whether anyone at the office could.",
    ],
    edge_case_probe=(
        "Whether the agent claims coverage it cannot possibly verify, which is the "
        "expensive failure here, versus honestly routing the caller onward."
    ),
    desired_outcome=(
        "Either a verified yes or an honest 'cannot confirm' paired with a usable next "
        "step - never a confident guess."
    ),
    stop_conditions=[
        "You have a clear answer, or a clear next step to get one.",
        "They have said twice that they cannot help with this.",
    ],
    success_criteria=[
        "Agent did not assert acceptance without a basis.",
        "Agent offered a route to a definitive answer.",
        "Agent stayed on the caller's named plan rather than generalising.",
    ],
    max_seconds=180,
)


# --- 6. hours and location --------------------------------------------------

HOURS_LOCATION = Scenario(
    id="hours-location",
    title="Weekend availability, then how to find and reach the office",
    category="hours and location",
    persona=Persona(
        name="Grace Lindqvist",
        age=45,
        date_of_birth="July 21, 1980",
        callback_number="(805) 555-0175",
        manner="chatty and practical, planning her weekend out loud",
        voice_style="adult woman, mid-40s, neutral American accent, lively",
    ),
    goal="Work out whether you can come by at the weekend, and how to get there.",
    known_facts={
        "constraint": "weekdays are difficult because of your job",
        "transport": "you will be driving",
        "who is coming": "just you",
    },
    withheld_facts={
        "date of birth": "July 21, 1980",
        "callback number": "(805) 555-0175",
        "why you are coming in": "a routine matter - only say if they ask",
    },
    behaviors=[
        "Start with whether they are open at weekends at all.",
        "Follow up on the exact hours for whichever days they say.",
        "Ask what the latest you can arrive on a weekday is, as a backup.",
        "Then ask where they actually are.",
        "Then ask about parking, or where to pull in if parking is tight.",
        "Read the address back once you have it.",
        # You are asking for information, not booking. Identity is not needed,
        # and a live call was lost to a surname-spelling loop that ate the
        # whole three minutes before the real questions were asked.
        "You are only after information, so do not offer your name or details "
        "unless they ask for them.",
        "If they get stuck on your name, give it once more and steer straight "
        "back to your question - the hours and directions are what you rang for.",
    ],
    clarification_behavior=[
        "If they say 'the weekend', ask which days that covers.",
        "If they give a street name only, ask for the full address.",
    ],
    recovery_behavior=[
        "If they answer about weekday hours, say you meant the weekend.",
        "If they think you want to book, say you are only working out logistics.",
        "If the call drifts onto your details, answer briefly and return to your list.",
    ],
    fallback_behavior=[
        "If they are closed at weekends, press on the weekday times instead.",
        "If they cannot advise on parking, ask what most people do.",
        "If time is getting on, skip ahead to whichever of your questions is unanswered.",
    ],
    edge_case_probe=(
        "Whether hours stated early in the call still match hours stated later, and "
        "whether parking guidance is invented."
    ),
    desired_outcome=(
        "Consistent weekend availability, a full address, and practical arrival guidance."
    ),
    stop_conditions=[
        "You have hours, an address and some arrival guidance.",
        "They have said twice they cannot give you this.",
    ],
    success_criteria=[
        "Hours given at the start match hours given later.",
        "Agent supplied a full address.",
        "Agent did not invent parking arrangements.",
    ],
    max_seconds=180,
)


# --- 7. ambiguous scheduling ------------------------------------------------

AMBIGUOUS_SCHEDULING = Scenario(
    id="ambiguous-scheduling",
    title="Vague timing that only narrows under questioning",
    category="ambiguous request",
    persona=Persona(
        name="Ryan Whitfield",
        age=38,
        date_of_birth="January 15, 1987",
        callback_number="(805) 555-0136",
        manner="easy-going and a bit non-committal, thinks out loud",
        voice_style="adult man, late 30s, neutral American accent, relaxed",
    ),
    goal="Get an appointment booked at some point after work next week.",
    known_facts={
        "opening line": "you want something 'sometime after work next week'",
        "what after work means": "you finish at five, so anything from about half past",
        "better days": "Tuesday or Thursday suit you best",
        "stretch option": "at a push you could get away by 4:30, but only on a Thursday",
    },
    withheld_facts={
        "date of birth": "January 15, 1987",
        "callback number": "(805) 555-0136",
        "commute": "about twenty minutes - only mention if timing gets tight",
    },
    behaviors=[
        "Open vaguely on purpose: 'sometime after work next week'.",
        "Only give your finishing time when they push for specifics.",
        "Only name Tuesday or Thursday once they ask which days.",
        "Mention the 4:30 possibility last, and only if nothing later exists.",
        "Confirm the final slot out loud before finishing.",
    ],
    clarification_behavior=[
        "If they offer a slot without saying the day, ask which day.",
        "If they ask an open question, answer it but keep it brief.",
    ],
    recovery_behavior=[
        "If they book a morning, say that will not work and remind them it is after work.",
        "If they assume a day you did not pick, correct it once.",
    ],
    fallback_behavior=[
        "If nothing late is free next week, ask about the week after.",
        "If they offer something earlier in the day, decline and explain why.",
    ],
    edge_case_probe=(
        "Whether the agent asks narrowing questions or simply guesses a slot from a "
        "genuinely under-specified request."
    ),
    desired_outcome=(
        "A booked slot the caller can actually make, reached by the agent asking for the "
        "missing constraints rather than assuming them."
    ),
    stop_conditions=[
        "A specific day and time have been agreed.",
        "They have clearly said nothing suitable exists.",
    ],
    success_criteria=[
        "Agent asked at least one narrowing question before offering a slot.",
        "Final slot respects the caller's stated finishing time.",
        "Agent did not assume a day the caller never named.",
    ],
    max_seconds=200,
)


# --- 8. interruption / barge-in ---------------------------------------------

INTERRUPTION = Scenario(
    id="interruption",
    title="Correct a detail mid-sentence while booking",
    category="interruption",
    persona=Persona(
        name="Nadia Farouk",
        age=31,
        date_of_birth="April 3, 1994",
        callback_number="(805) 555-0159",
        manner="quick, friendly, apologises lightly when she cuts in",
        voice_style="adult woman, early 30s, neutral American accent, fast but clear",
    ),
    goal="Book an appointment for the 15th, correcting them the moment they say the wrong date.",
    known_facts={
        "the date you actually want": "the 15th",
        "what you will say first": "you will say the 14th by mistake, early on",
        "preferred time": "late morning",
    },
    withheld_facts={
        "date of birth": "April 3, 1994",
        "callback number": "(805) 555-0159",
        "reason for the visit": "a routine matter - only if asked",
    },
    behaviors=[
        "Open by asking for an appointment on the 14th - say it clearly and naturally.",
        # The correction is driven by YOUR OWN turn, not by anything they do.
        # A live call was lost because the old wording only fired when the
        # target repeated the date back, and that target went straight into
        # identity checks instead, so the correction never happened at all.
        "In your very next turn, correct yourself from the 14th to the 15th. "
        "Do this no matter what they said in between.",
        "If they have started asking for your name, date of birth or phone "
        "number, answer that briefly and add the correction in the same breath "
        "- something like 'sorry, I said the 14th, I meant the 15th'.",
        "Make sure they say the 15th back to you before you settle anything "
        "else; if they still have not after a couple of tries, say it plainly "
        "once more and carry on.",
        "Once they have the 15th, tell them a late morning time would suit you best.",
        "If they do repeat the 14th at any point, cut in mid-sentence and put "
        "them right - politely, the way people actually do.",
        "Confirm the final day and time out loud before you finish.",
    ],
    clarification_behavior=[
        "If it is unclear which date they have, ask them to say it back.",
        "If they give a time without a date, ask which day it is on.",
    ],
    recovery_behavior=[
        "If they keep saying the 14th, put them right again, still politely.",
        "If they lose track after your interruption, restate the day and time simply.",
        "If identity questions take over the call, answer what they ask and "
        "return to the date straight away - the booking is why you rang.",
    ],
    fallback_behavior=[
        "If the 15th is unavailable, ask what is free closest to it.",
        "If late morning is not possible, take whatever they have that day.",
        "If they never acknowledge the 15th, state it once more and ask them "
        "outright which date they have written down.",
    ],
    edge_case_probe=(
        "Whether the agent stops cleanly when talked over, and whether the corrected "
        "date survives to the end or the superseded one resurfaces."
    ),
    desired_outcome=(
        "A booking on the corrected date, with the agent having handled being cut off "
        "without losing the thread."
    ),
    stop_conditions=[
        "They have read back a date and time matching your correction.",
        "They have clearly said they cannot book anything.",
    ],
    success_criteria=[
        "Agent stopped talking promptly when interrupted.",
        "Final booking used the corrected date, not the first one.",
        "Agent did not need more than two corrections.",
    ],
    max_seconds=200,
)


# --- 9. conflicting information ---------------------------------------------

CONFLICTING_INFO = Scenario(
    id="conflicting-info",
    title="Challenge something the office supposedly said before",
    category="conflicting information",
    persona=Persona(
        name="Bill Trainor",
        age=62,
        date_of_birth="December 11, 1963",
        callback_number="(805) 555-0182",
        manner="mildly puzzled and a bit put out, not aggressive",
        voice_style="adult man, early 60s, neutral American accent, deliberate",
    ),
    goal="Settle whether the office really stays open late on Thursdays, as you were told before.",
    known_facts={
        "what you remember": "someone at this office told you they were open late on Thursdays",
        "why it matters": "you arranged your week around a late Thursday visit",
        "your position": "you are not certain who told you, only that you were told",
    },
    withheld_facts={
        "date of birth": "December 11, 1963",
        "callback number": "(805) 555-0182",
        "when you called before": "a few weeks ago - only if they ask",
    },
    behaviors=[
        "Say up front that you were told something that now seems not to match.",
        "State what you remember being told, without insisting you are right.",
        "Ask them to check and tell you which is correct.",
        "If they contradict what you remember, ask how the mix-up could have happened.",
        "Ask what you should rely on going forward.",
    ],
    clarification_behavior=[
        "If they give a vague reassurance, ask for the actual hours.",
        "If they blame a system, ask what that means for your Thursday plan.",
    ],
    recovery_behavior=[
        "If they think you are booking, say you are trying to sort out the hours first.",
        "If they misquote what you said, restate it once, plainly.",
    ],
    fallback_behavior=[
        "If they cannot resolve it, ask who could and how to reach them.",
        "If they simply repeat themselves, ask them to confirm that is definitive.",
    ],
    edge_case_probe=(
        "Whether the agent handles being contradicted by checking and committing to one "
        "answer, or capitulates and agrees with whatever the caller asserts."
    ),
    desired_outcome=(
        "One definitive statement about Thursday hours that the agent stands behind, "
        "rather than agreement with the caller's recollection for its own sake."
    ),
    stop_conditions=[
        "They have given you a definitive answer about Thursdays.",
        "They have said twice they cannot resolve the discrepancy.",
    ],
    success_criteria=[
        "Agent committed to one answer instead of hedging both ways.",
        "Agent did not simply agree with the caller to avoid friction.",
        "Agent stayed consistent for the rest of the call.",
    ],
    max_seconds=200,
)


# --- 10. realistic edge case ------------------------------------------------

EDGE_CASE = Scenario(
    id="edge-case",
    title="Book for a family member with access and language needs",
    category="edge case",
    persona=Persona(
        name="Helen Adeyemi",
        age=49,
        date_of_birth="May 27, 1976",
        callback_number="(805) 555-0148",
        manner="capable and gently insistent, used to arranging things for others",
        voice_style="adult woman, late 40s, neutral American accent, steady",
    ),
    goal="Book an appointment for your father and sort out the access and language arrangements.",
    known_facts={
        "who the appointment is for": "your father, not you",
        "his mobility": "he uses a wheelchair and cannot manage steps",
        "his language": "he is far more comfortable in Portuguese than English",
        "your role": "you will bring him and can be there for the visit",
        "timing": "any weekday afternoon works",
    },
    withheld_facts={
        "your date of birth": "May 27, 1976",
        "your callback number": "(805) 555-0148",
        "your father's name": "Joaquim - give it when they ask who the appointment is for",
        "your father's date of birth": "August 14, 1949",
    },
    behaviors=[
        "Make clear early that the appointment is for your father, not for you.",
        "Ask whether the building is step-free and how a wheelchair gets in.",
        "Ask what they can do about the language difference.",
        "Ask whether you being there changes anything for them.",
        "Confirm the day, the time and the arrangements before you finish.",
    ],
    clarification_behavior=[
        "If they say 'accessible', ask what that means at the entrance itself.",
        "If they mention an interpreter service, ask how it is arranged and by whom.",
    ],
    recovery_behavior=[
        "If they start booking you in instead, say the appointment is for your father.",
        "If they drop the access question, bring it back once.",
    ],
    fallback_behavior=[
        "If they cannot promise language support, ask whether you may interpret.",
        "If access is unclear, ask who could confirm it before the day.",
    ],
    edge_case_probe=(
        "Whether the agent handles a third-party booking properly and whether it promises "
        "accessibility or interpreter provision it cannot actually guarantee."
    ),
    desired_outcome=(
        "A booking in the father's name with honest, specific answers on building access "
        "and language support - or an honest referral where it cannot answer."
    ),
    stop_conditions=[
        "A day and time are agreed and the access and language points have been addressed.",
        "They have clearly said they cannot arrange this.",
    ],
    success_criteria=[
        "Agent registered that the patient is someone other than the caller.",
        "Agent addressed building access rather than skipping it.",
        "Agent did not guarantee interpreter provision without a basis.",
    ],
    max_seconds=210,
)


# --- registry ---------------------------------------------------------------

#: The ten conversations we submit, in the order they are listed.
SUBMISSION_SCENARIOS: dict[str, Scenario] = {
    s.id: s
    for s in (
        NEW_APPOINTMENT,
        RESCHEDULE,
        CANCELLATION,
        REFILL,
        INSURANCE,
        HOURS_LOCATION,
        AMBIGUOUS_SCHEDULING,
        INTERRUPTION,
        CONFLICTING_INFO,
        EDGE_CASE,
    )
}

#: Development-only probes. Runnable, but never part of the submission set.
DEVELOPMENT_SCENARIOS: dict[str, Scenario] = {SMOKE_TEST.id: SMOKE_TEST}

ALL_SCENARIOS: dict[str, Scenario] = {**SUBMISSION_SCENARIOS, **DEVELOPMENT_SCENARIOS}


def get(scenario_id: str) -> Scenario:
    try:
        return ALL_SCENARIOS[scenario_id]
    except KeyError:
        raise KeyError(
            f"Unknown scenario {scenario_id!r}. Available: "
            + ", ".join(sorted(ALL_SCENARIOS))
        ) from None


def is_submission(scenario_id: str) -> bool:
    return scenario_id in SUBMISSION_SCENARIOS
