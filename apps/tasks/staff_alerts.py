"""Tell staff when a client sends a new request, or answers a "needs information" question.

Operations picks every new request up from the Operations Queue (under New). Without an
alert they only find it by checking the queue, so each active Operations person gets an
email and an in-app notification. If nobody holds the Operations role, Administrators get
it instead, so a request is never left unseen.

When a client answers a question, the staff member who asked it, Operations (or
Administrators, as above) and the specialist assigned to the request are told, so the
answer doesn't sit unseen in Triage.

Like the client notification emails, the emails name the reference, business, service and
plan, and link to the request; they never carry the client's brief, title, files or answer.
"""
from __future__ import annotations

from django.conf import settings
from django.utils import timezone

from apps.accounts.models import StaffRole, User


def recipients() -> list[User]:
    active = User.objects.filter(is_active=True).exclude(email="")
    ops = list(active.filter(staff_role=StaffRole.OPERATIONS).order_by("email"))
    return ops or list(active.filter(staff_role=StaffRole.ADMIN).order_by("email"))


def new_request(task) -> int:
    """Queue the alert for a just-submitted request. Returns how many people it went to."""
    from apps.communications import services as communications
    from apps.communications.models import NotificationKind
    from apps.communications.service_levels import PLAN_LABELS, plan_rank
    from apps.core.models import OutboxEvent

    people = recipients()
    if not people:
        return 0
    organization = task.organization
    plan = PLAN_LABELS.get(plan_rank(organization), "No plan")
    service = task.service_version.definition.name
    sent = timezone.localtime(task.created_at).strftime("%-d %b %Y, %-I:%M %p")
    link = f"{settings.APP_BASE_URL.rstrip('/')}/staff/tasks/{task.pk}/"
    held = ("\nHeld until the client's renewal is paid: start it once the payment arrives.\n"
            if task.held_for_renewal else "")
    title = f"New request {task.reference} from {organization.name}"

    communications.notify(people, organization_id=organization.pk, kind=NotificationKind.TASK_MESSAGE,
                          title=title, task=task)
    OutboxEvent.objects.bulk_create([
        OutboxEvent(topic=OutboxEvent.Topic.EMAIL, payload={
            "to": [person.email],
            "subject": f"banda: {title}"[:200],
            "body": (
                f"Hello {person.full_name or ''},\n\n"
                f"A new request has arrived and is waiting in the Operations Queue under New.\n\n"
                f"Reference: {task.reference}\n"
                f"Business: {organization.name}\n"
                f"Service: {service}\n"
                f"Plan: {plan}\n"
                f"Priority: {task.get_priority_display()}\n"
                f"Sent: {sent}\n"
                f"{held}\n"
                f"Open it: {link}\n\n"
                "You get this email because you have the Operations role on banda.\n"
            ),
        })
        for person in people
    ])
    return len(people)


def _who_asked(task):
    from .models import TaskStatus

    event = (task.status_events.filter(to_status=TaskStatus.NEEDS_INFORMATION)
             .select_related("actor").order_by("-created_at").first())
    asker = event.actor if event else None
    return asker if asker and asker.is_active and (asker.is_staff or asker.staff_role) else None


def _assigned_specialist(task):
    from .models import AssignmentStatus

    assignment = (task.assignments.filter(status=AssignmentStatus.ACTIVE)
                  .select_related("specialist").first())
    return assignment.specialist if assignment and assignment.specialist.is_active else None


def information_provided(task, client) -> int:
    """Queue alerts for a client's answer to a "needs information" question.
    Returns how many people were told."""
    from apps.communications import services as communications
    from apps.communications.models import NotificationKind
    from apps.core.models import OutboxEvent

    asker = _who_asked(task)
    people = {p.pk: p for p in [asker, *recipients(), _assigned_specialist(task)] if p and p.email}
    people.pop(getattr(client, "pk", None), None)  # never the client who answered
    if not people:
        return 0
    organization = task.organization
    service = task.service_version.definition.name
    link = f"{settings.APP_BASE_URL.rstrip('/')}/staff/tasks/{task.pk}/"
    answered = timezone.localtime().strftime("%-d %b %Y, %-I:%M %p")

    def title_for(person) -> str:
        whose = "your question" if asker and person.pk == asker.pk else "the question"
        return f"{organization.name} answered {whose} on {task.reference}"

    for person in people.values():
        communications.notify([person], organization_id=organization.pk, kind=NotificationKind.TASK_MESSAGE,
                              title=title_for(person), task=task)
    OutboxEvent.objects.bulk_create([
        OutboxEvent(topic=OutboxEvent.Topic.EMAIL, payload={
            "to": [person.email],
            "subject": f"banda: {title_for(person)}"[:200],
            "body": (
                f"Hello {person.full_name or ''},\n\n"
                f"The client has answered the question on this request. It is back in Triage, "
                f"ready for the next step. Their answer is on the request under Client information.\n\n"
                f"Reference: {task.reference}\n"
                f"Business: {organization.name}\n"
                f"Service: {service}\n"
                f"Answered: {answered}\n\n"
                f"Open it: {link}\n\n"
                "You get this email because you asked the question, hold the Operations role, "
                "or are assigned to this request on banda.\n"
            ),
        })
        for person in people.values()
    ])
    return len(people)
