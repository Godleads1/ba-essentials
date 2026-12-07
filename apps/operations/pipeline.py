"""The super-admin Pipeline board: every open request as a card in the stage it is in, who is
assigned to it, who must act next, how long it has been in that stage, and its journey so far.

Read-only. It shows what the request pages already record (status events and assignments)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from django.db.models import Prefetch
from django.utils import timezone

from apps.tasks.models import Assignment, AssignmentStatus, Task, TaskStatus, TaskStatusEvent
from apps.tasks.transitions import Action

from . import next_step

MAX_CARDS = 400  # more than this and the board stops being readable; the queue lists the rest
RECENT_MOVES = 15
S = TaskStatus


@dataclass(frozen=True)
class Lane:
    key: str
    label: str
    statuses: tuple
    handled_by: str
    stuck_after_days: int  # longer than this in the lane and the card is marked as stuck
    client: bool = False


LANES = (
    Lane("new", "New", (S.SUBMITTED,), "Operations", 1),
    Lane("triage", "Triage", (S.TRIAGE,), "Operations", 1),
    Lane("scoping", "Scoping & quote", (S.SCOPING,), "Operations · Quote Approver", 2),
    Lane("client", "Waiting on client", (S.NEEDS_INFORMATION, S.AWAITING_CLIENT_APPROVAL, S.AWAITING_PAYMENT),
         "The client", 3, client=True),
    Lane("ready", "Ready to assign", (S.READY_FOR_ASSIGNMENT,), "Operations", 1),
    Lane("work", "In progress", (S.ASSIGNED, S.IN_PROGRESS, S.REWORK_REQUIRED), "Specialist", 5),
    Lane("review", "Review", (S.INTERNAL_REVIEW,), "Reviewer (not the doer)", 1),
    Lane("release", "Ready to release", (S.APPROVED_FOR_RELEASE,), "Operations", 1),
    Lane("delivered", "With client", (S.DELIVERED, S.REVISION_REQUESTED), "The client", 2, client=True),
    Lane("hold", "On hold", (S.ON_HOLD,), "Operations", 7),
)
LANE_FOR_STATUS = {status: lane for lane in LANES for status in lane.statuses}
STAGE_NAMES = {**{status: lane.label for lane in LANES for status in lane.statuses},
               S.COMPLETED: "Completed", S.CANCELLED: "Cancelled", S.DRAFT: "Draft"}
PLAN_NAMES = {3: "Dedicated", 2: "Growth", 1: "Starter", 0: "No plan"}


@dataclass
class Card:
    task: Task
    lane: Lane
    plan: str
    kind: str  # "plan" (fast track), "quote", or ""
    late_days: int
    assigned: str  # the specialist's name, "" before anyone is assigned
    next_who: str  # the role that acts next
    next_person: str  # a name when one person is meant to act, else the role
    next_text: str
    since: datetime
    days_in_stage: float
    stuck: bool
    assigned_by: str = ""
    journey: list = field(default_factory=list)

    @property
    def age(self) -> str:
        return _age(self.days_in_stage * 86400)

    @property
    def client_acts(self) -> bool:
        return self.next_who == "The client"

    @property
    def initials(self) -> str:
        if self.client_acts:
            return "CL"
        words = [w for w in self.next_person.replace("·", " ").split() if w[:1].isalpha()]
        if len(words) == 1:
            return words[0][:2].upper()
        return "".join(w[0] for w in words[:2]).upper() or "?"


def _name(user) -> str:
    return (user.full_name or user.email.split("@")[0]) if user else ""


def _who_did(event) -> str:
    if event.actor is None:
        return "banda (automatic)"
    if event.actor.staff_role or event.actor.is_superuser:
        return _name(event.actor)
    return f"Client · {_name(event.actor)}"


def _age(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{max(minutes, 1)}m"
    if minutes < 24 * 60:
        return f"{minutes // 60}h"
    return f"{minutes // (24 * 60)}d"


def _journey(task, events, now) -> list[dict]:
    steps = [{"stage": "New", "by": _who_did(events[0]) if events and events[0].from_status == S.DRAFT
              else "The client", "at": task.created_at}]
    for event in events:
        if event.to_status == S.SUBMITTED:
            continue  # the first step above
        steps.append({"stage": STAGE_NAMES.get(event.to_status, event.get_to_status_display()),
                      "status": event.get_to_status_display(), "by": _who_did(event), "at": event.created_at})
    for i, step in enumerate(steps):
        end = steps[i + 1]["at"] if i + 1 < len(steps) else now
        step["took"] = _age((end - step["at"]).total_seconds())
        step["now"] = i == len(steps) - 1
    return steps


def _next(task, assigned_name: str) -> tuple[str, str, str]:
    """(role, person, instruction) for who acts next."""
    reason = ""
    if task.status in (S.SUBMITTED, S.TRIAGE):
        from apps.tasks.fast_track import why_not

        reason = why_not(task)
    step = next_step.for_task(task, set(), reason, person=assigned_name or "the specialist")
    who = step["who"]
    if who == "Specialist":
        person = assigned_name or "Specialist"
    elif who.startswith("Operations") and task.organization.account_manager_id:
        person = _name(task.organization.account_manager)
    else:
        person = who
    return who, person, step["text"]


def board(now: datetime | None = None) -> dict:
    """Everything the Pipeline page shows."""
    from .views import with_plan_priority

    now = now or timezone.now()
    today = timezone.localdate(now)
    tasks = (with_plan_priority(Task.objects.filter(status__in=list(LANE_FOR_STATUS)))
             .select_related("organization__account_manager")
             .prefetch_related(
                 Prefetch("status_events", queryset=TaskStatusEvent.objects.select_related("actor")
                          .order_by("created_at")),
                 Prefetch("assignments", queryset=Assignment.objects.filter(status=AssignmentStatus.ACTIVE)
                          .select_related("specialist", "assigned_by"), to_attr="active_assignments"))
             .order_by("-plan_priority", "created_at"))
    total = tasks.count()
    cards = []
    for task in tasks[:MAX_CARDS]:
        events = list(task.status_events.all())
        lane = LANE_FOR_STATUS[task.status]
        assignment = task.active_assignments[0] if task.active_assignments else None
        assigned = _name(assignment.specialist) if assignment else ""
        entered = [e for e in events if e.to_status == task.status]
        since = (entered or events)[-1].created_at if events else task.created_at
        days = (now - since).total_seconds() / 86400
        actions = {e.action for e in events}
        kind = ("plan" if Action.FAST_TRACK.value in actions
                else "quote" if Action.SEND_QUOTE.value in actions else "")
        who, person, text = _next(task, assigned)
        late = (today - task.due_date).days if task.due_date and task.due_date < today else 0
        cards.append(Card(task=task, lane=lane, plan=PLAN_NAMES.get(task.plan_priority or 0, "No plan"),
                          kind=kind, late_days=late, assigned=assigned,
                          next_who=who, next_person=person, next_text=text, since=since, days_in_stage=days,
                          stuck=days > lane.stuck_after_days, journey=_journey(task, events, now)))
        if assignment:
            cards[-1].assigned_by = _name(assignment.assigned_by)
    lanes = [{"lane": lane, "cards": [c for c in cards if c.lane.key == lane.key]} for lane in LANES]
    moves = (TaskStatusEvent.objects.select_related("task", "actor").order_by("-created_at")[:RECENT_MOVES])
    recent = [{"at": e.created_at, "reference": e.task.reference, "task_id": e.task_id,
               "from": STAGE_NAMES.get(e.from_status, e.from_status), "to": STAGE_NAMES.get(e.to_status, e.to_status),
               "by": _who_did(e)} for e in moves]
    specialists = sorted({c.assigned for c in cards if c.assigned})
    return {
        "lanes": lanes,
        "recent": recent,
        "specialists": specialists,
        "total": total,
        "shown": len(cards),
        "stats": {
            "open": len(cards),
            "team": sum(1 for c in cards if not c.client_acts),
            "client": sum(1 for c in cards if c.client_acts),
            "attention": sum(1 for c in cards if c.stuck or c.late_days),
            "fast_tracked": sum(1 for c in cards if c.kind == "plan"),
        },
        "updated_at": now,
    }
