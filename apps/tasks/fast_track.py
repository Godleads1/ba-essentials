"""Fast track: start plan-covered work without Triage, Scoping or a quote.

A request the client's plan covers (the service is in their plan, isn't always quoted, and
they have enough tasks or legal reviews left) can start with one click from New or Triage.
The catalogue gives what a quote would have: how much it uses, the usual turnaround and the
included revisions. The allowance is reserved exactly as when a covered quote is accepted.

Anything else (not in the plan, not enough left, bigger than standard, priced on its own,
a paused account, work outside the plan's region) goes through Triage, Scoping and a quote,
as before (Terms 3.4 and 5.6.7: extra-fee work starts only after the client accepts and pays).

Before anyone is assigned, "Move to scoping" undoes it: the allowance is given back and the
request continues on the quote route.
"""
from __future__ import annotations

from django.db import transaction

from apps.audit import services as audit_service
from apps.core.exceptions import ValidationFailure

from .models import Task, TaskStatus
from .transitions import Action, transition

START_STATUSES = (TaskStatus.SUBMITTED, TaskStatus.TRIAGE)


def why_not(task: Task) -> str:
    """Why this request can't be fast tracked, or "" when it can."""
    from apps.billing import plan_rules

    if task.status not in START_STATUSES:
        return "Only a new request, or one in Triage, can start this way."
    if task.held_for_renewal or plan_rules.is_paused(task.organization):
        return "The client's renewal isn't paid yet, so work can't start."
    version = task.service_version
    if getattr(version, "requires_quote", False):
        return "This service is always quoted: use Triage and Scoping."
    lane = plan_rules.lane_for(version)
    if lane == plan_rules.LANE_QUOTED:
        return "This service is priced on its own: send a quote."
    if lane == plan_rules.LANE_SCOPING:
        return "The team works this kind of request out first: use Triage and Scoping."
    if plan_rules.active_subscription(task.organization) is None:
        return "This client has no active plan: send a quote."
    if not plan_rules.category_allowed(task.organization, version.definition.category):
        return "This service isn't in the client's plan: send a quote."
    if plan_rules.outside_plan_region(task):
        return "The work is for a country outside the client's plan: send a quote."
    preview = plan_rules.preview(task.organization, version)
    if lane in (plan_rules.LANE_GENERAL, plan_rules.LANE_LEGAL) and not preview.get("fits"):
        noun = preview.get("noun", "task")
        return (f"Not enough {noun}s left: {preview.get('left', 0)} left, this uses "
                f"{preview.get('units', 1)}. Send a quote instead.")
    return ""


def _uses(task: Task) -> str:
    from apps.billing import plan_rules

    lane = plan_rules.lane_for(task.service_version)
    if lane == plan_rules.LANE_WORKSPACE:
        return "included in your plan"
    units = plan_rules.units_for(task.service_version)
    noun = "legal review" if lane == plan_rules.LANE_LEGAL else "task"
    return f"uses {units} {noun}{'s' if units != 1 else ''} from your plan"


def start(task: Task, actor) -> Task:
    """Reserve the allowance and move the request to Ready for assignment."""
    from apps.billing import services as billing

    reason = why_not(task)
    if reason:
        raise ValidationFailure(reason)
    version = task.service_version
    with transaction.atomic():
        locked = Task.objects.select_for_update().get(pk=task.pk)
        if locked.status not in START_STATUSES:
            raise ValidationFailure("This request has already moved on.")
        if not billing.reserve_allowance(locked):
            raise ValidationFailure("The client's plan no longer has enough left for this. Send a quote instead.")
        uses = _uses(locked)
        task = transition(
            task=locked,
            action=Action.FAST_TRACK,
            actor=actor,
            reason=f"Started on the fast track: covered by plan ({uses}; usually {version.turnaround_days} days)",
            fields={"revision_allowance_remaining": version.revision_allowance},
        )
        audit_service.record(
            action="task.fast_tracked", actor=actor, organization_id=task.organization_id,
            resource_type="task", resource_id=str(task.pk),
            metadata={"turnaround_days": version.turnaround_days, "revisions": version.revision_allowance},
        )
    _tell_client(task, f"Work has started on {task.reference}: it {uses}, usually ready in "
                       f"{version.turnaround_days} days")
    return task


def was_fast_tracked(task: Task) -> bool:
    """The request reached Ready for assignment by the fast track (not by a quote)."""
    latest = task.status_events.filter(to_status=TaskStatus.READY_FOR_ASSIGNMENT).order_by("-created_at").first()
    return latest is not None and latest.action == Action.FAST_TRACK.value


def move_to_scoping(task: Task, actor) -> Task:
    """Undo a fast track before anyone is assigned: give the allowance back, then scope and quote."""
    from apps.billing.services import release_allowance

    if task.status != TaskStatus.READY_FOR_ASSIGNMENT or not was_fast_tracked(task):
        raise ValidationFailure("Only a fast-tracked request that nobody has been assigned yet can move to scoping.")
    with transaction.atomic():
        locked = Task.objects.select_for_update().get(pk=task.pk)
        if locked.status != TaskStatus.READY_FOR_ASSIGNMENT:
            raise ValidationFailure("This request has already moved on.")
        release_allowance(locked)
        task = transition(task=locked, action=Action.MOVE_TO_SCOPING, actor=actor,
                          reason="Moved from the fast track to scoping; plan allowance given back")
    _tell_client(task, f"We're confirming the scope of {task.reference} before work starts")
    return task


def _tell_client(task: Task, title: str) -> None:
    from apps.communications.models import NotificationKind
    from apps.communications.services import _client_recipients, notify

    people = [u for u in _client_recipients(task) if u.is_client_account]
    notify(people, organization_id=task.organization_id, kind=NotificationKind.TASK_MESSAGE, title=title, task=task)
