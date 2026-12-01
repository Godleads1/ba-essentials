"""Tell Operations when a client sends a new request.

Operations picks every new request up from the Operations Queue (under New). Without an
alert they only find it by checking the queue, so each active Operations person gets an
email and an in-app notification. If nobody holds the Operations role, Administrators get
it instead, so a request is never left unseen.

Like the client notification emails, the email names the reference, business, service and
plan, and links to the request; it never carries the client's brief, title or files.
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
