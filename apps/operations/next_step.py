"""The "Next step" box at the top of a staff request page: one plain instruction for the
request's current status, who does it, and whether the person looking can do it."""
from __future__ import annotations

from apps.tasks.models import TaskStatus


def for_task(task, actions: set[str], fast_track_reason: str, person: str | None = None) -> dict:
    """{"text", "who", "yours"}: what happens next, the role that does it, and whether the
    viewer has a button for it on this page (`actions` comes from available_actions)."""
    if person is None:  # callers that already know the specialist pass their name
        assignment = task.active_assignment
        person = (assignment.specialist.full_name or "the specialist") if assignment else "the specialist"
    s = task.status
    if s in (TaskStatus.SUBMITTED, TaskStatus.TRIAGE):
        if not fast_track_reason:
            text = ("Covered by the client's plan. Press Start now, or Start triage if the brief needs a "
                    "closer look first." if s == TaskStatus.SUBMITTED else
                    "Covered by the client's plan: press Start now. Ask the client a question first if "
                    "something is missing.")
            return _step(text, "Operations", "fast_track" in actions)
        if s == TaskStatus.SUBMITTED:
            return _step(f"Press Start triage. {fast_track_reason}", "Operations", "triage" in actions)
        return _step("Ask the client for anything missing, then Begin scoping to prepare a quote. "
                     f"{fast_track_reason}", "Operations", "scope" in actions)
    steps = {
        TaskStatus.NEEDS_INFORMATION: ("Waiting for the client to answer. You'll get a notification when they do.",
                                       "The client", None),
        TaskStatus.SCOPING: (("Prepare the quote and press Save quote draft. A Quote Approver or "
                              "Administrator then sends it."), "Operations · Quote Approver", "scope"),
        TaskStatus.AWAITING_CLIENT_APPROVAL: ("Waiting for the client to accept the quote.", "The client", None),
        TaskStatus.AWAITING_PAYMENT: ("Waiting for the client to pay. The payment is confirmed automatically.",
                                      "The client", None),
        TaskStatus.READY_FOR_ASSIGNMENT: ("Assign a specialist below.", "Operations", "assign"),
        TaskStatus.ASSIGNED: (f"Waiting for {person} to accept the assignment on My Cases.", "Specialist",
                              "accept_assignment"),
        TaskStatus.IN_PROGRESS: (f"{person} does the work, uploads it and presses Submit for review.", "Specialist",
                                 "submit_for_review"),
        TaskStatus.INTERNAL_REVIEW: ("A Reviewer who didn't do the work approves it or sends it back.",
                                     "Reviewer", "approve_deliverable"),
        TaskStatus.REWORK_REQUIRED: (f"{person} fixes it and submits it for review again.", "Specialist",
                                     "resume_work"),
        TaskStatus.APPROVED_FOR_RELEASE: ("Release it to the client.", "Operations", "release"),
        TaskStatus.DELIVERED: ("Waiting for the client to accept it, or ask for changes within 2 days.",
                               "The client", None),
        TaskStatus.REVISION_REQUESTED: ((f"The client asked for changes. {person} presses Start client "
                                         "revision and makes them."), "Specialist", "start_revision"),
        TaskStatus.ON_HOLD: ("On hold. Press Resume when it can continue.", "Operations", "resume"),
        TaskStatus.COMPLETED: ("Finished: the client accepted the work.", "", None),
        TaskStatus.CANCELLED: ("Cancelled. Nothing more to do.", "", None),
    }
    text, who, action = steps.get(s, ("", "", None))
    return _step(text, who, bool(action) and action in actions)


def _step(text: str, who: str, yours: bool) -> dict:
    return {"text": text.strip(), "who": who, "yours": yours}
