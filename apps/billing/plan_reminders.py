"""Reminders for businesses that signed up but never started a plan (cron, deploy/banda.cron).

Who: a client business set up within the last 30 days that has never had a plan (and isn't
in the Founders Pilot), while PLAN_REQUIRED is on. The emails go to its owners whose email is
confirmed. Three emails at most, 1, 3 and 7 days after the business was set up, at least two
days apart. They stop for good once a plan starts, the business is closed or suspended, or
anyone clicks the stop link in an email. Each one is queued through the outbox and audited.

The links open "Start your plan", which asks for sign-in first. Nothing signs anyone in.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger("ba.billing")

DAYS = (1, 3, 7)  # after the business was set up
MIN_GAP = timedelta(days=2)  # between two reminders, so a late start never sends them back to back
LOOK_BACK = timedelta(days=30)  # older sign-ups are left alone
STOP_SALT = "banda.plan-reminders.stop"


def _base() -> str:
    return settings.APP_BASE_URL.rstrip("/")


def stop_token(organization) -> str:
    return signing.dumps(str(organization.pk), salt=STOP_SALT)


def stop_url(organization) -> str:
    return _base() + reverse("plan-reminders-stop", args=[stop_token(organization)])


def organization_for_token(token: str):
    from apps.organizations.models import Organization

    try:
        pk = signing.loads(token, salt=STOP_SALT)
    except signing.BadSignature:
        return None
    return Organization.objects.filter(pk=pk).first()


def stop(organization, reason: str, actor=None) -> bool:
    """Stop the reminders for good. True if this call stopped them."""
    from apps.audit import services as audit_service

    from .models import PlanReminder

    with transaction.atomic():
        reminder, _ = PlanReminder.objects.select_for_update().get_or_create(organization=organization)
        if reminder.stopped_at:
            return False
        reminder.stopped_at, reminder.stop_reason = timezone.now(), reason
        reminder.save(update_fields=["stopped_at", "stop_reason"])
        audit_service.record(action="billing.plan_reminders_stopped", actor=actor, organization=organization,
                             resource_type="organization", resource_id=str(organization.pk),
                             metadata={"reason": reason})
    return True


def _first_name(user) -> str:
    return (user.full_name or "").split(" ")[0].strip() or "there"


def message(step: int, user, organization) -> tuple[str, str]:
    """Subject and plain-text body of reminder `step` (0, 1 or 2)."""
    name, business = _first_name(user), organization.name
    plan = _base() + reverse("start-plan")
    support = settings.SUPPORT_EMAIL
    footer = ("\n\n--\nYou're getting this because you started signing up at bandaessentials.com.\n"
              f"Stop these reminders: {stop_url(organization)}\n")
    if step == 0:
        subject = "Your banda account is ready. One step left"
        body = (
            f"Hi {name},\n\n"
            f"Thanks for setting up {business} on B & A Essentials.\n\n"
            "You're one step away. Choose your plan and our team can start on your first request: "
            "business admin, documents, filings and more, handled by real specialists and checked "
            "before it reaches you.\n\n"
            f"Choose your plan: {plan}\n\n"
            f"Not sure which plan fits? Write to us at {support} and we'll help you pick.\n\n"
            "The B & A Essentials team"
        )
    elif step == 1:
        subject = f"Any questions before you start, {name}?"
        body = (
            f"Hi {name},\n\n"
            f"You set up {business} on banda a few days ago but haven't started a plan yet. That's fine, "
            "and we want to make sure nothing is in your way.\n\n"
            "- How does it work? You send a request, a specialist does the work, a reviewer checks it, "
            "and you get the finished result in your account.\n"
            "- What does it cost? Plans are a fixed monthly price, and your plan page shows every plan "
            "and what it covers.\n"
            f"- Can I talk to someone first? Yes. Write to {support}.\n\n"
            f"See the plans: {plan}\n\n"
            "The B & A Essentials team"
        )
    else:
        subject = f"We'll keep {business}'s account ready for you"
        body = (
            f"Hi {name},\n\n"
            f"This is our last reminder. Your banda account for {business} is still set up, and you can "
            "pick up where you left off any time.\n\n"
            f"Start your plan: {plan}\n\n"
            "If banda isn't right for you just now, you don't need to do anything. We won't send more "
            f"reminders. If you'd like us to delete your account, write to {support}.\n\n"
            "The B & A Essentials team"
        )
    return subject, body + footer


def _recipients(organization) -> list:
    from apps.organizations.models import Membership, MembershipRole

    owners = Membership.objects.filter(organization=organization, role=MembershipRole.OWNER).select_related("user")
    return [m.user for m in owners if m.user.is_active and m.user.is_client_account
            and m.user.email_verified and m.user.email]


def candidates(now):
    """Businesses that may be due a reminder: set up recently, never on a plan, still open."""
    from apps.organizations.models import Organization, OrganizationStatus

    from .models import PlanReminder, Subscription

    return (Organization.objects.filter(
        status=OrganizationStatus.ACTIVE, closed_at__isnull=True, closure_requested_at__isnull=True,
        founders_pilot_at__isnull=True, created_at__gte=now - LOOK_BACK, created_at__lte=now - timedelta(days=DAYS[0]))
        .exclude(Exists(Subscription.objects.filter(organization=OuterRef("pk"))))
        .exclude(Exists(PlanReminder.objects.filter(organization=OuterRef("pk"), stopped_at__isnull=False)))
        .exclude(Exists(PlanReminder.objects.filter(organization=OuterRef("pk"), sent__gte=len(DAYS))))
        .order_by("created_at"))


def send_due(now=None) -> dict:
    """Queue every reminder that is due. Safe to run as often as you like."""
    from apps.audit import services as audit_service
    from apps.core.models import OutboxEvent

    from .models import PlanReminder

    now = now or timezone.now()
    counts = {"queued": 0, "not_due": 0, "no_recipient": 0}
    if not getattr(settings, "PLAN_REQUIRED", False):
        return {"skipped": "PLAN_REQUIRED is off"}
    for organization in candidates(now):
        users = _recipients(organization)
        if not users:
            counts["no_recipient"] += 1
            continue
        with transaction.atomic():
            reminder, _ = PlanReminder.objects.select_for_update().get_or_create(organization=organization)
            step = reminder.sent
            if (reminder.stopped_at or step >= len(DAYS)
                    or now < organization.created_at + timedelta(days=DAYS[step])
                    or (reminder.last_sent_at and now - reminder.last_sent_at < MIN_GAP)):
                counts["not_due"] += 1
                continue
            events = []
            for user in users:
                subject, body = message(step, user, organization)
                events.append(OutboxEvent(topic=OutboxEvent.Topic.EMAIL,
                                          payload={"to": [user.email], "subject": subject, "body": body}))
            OutboxEvent.objects.bulk_create(events)
            reminder.sent, reminder.last_sent_at = step + 1, now
            reminder.save(update_fields=["sent", "last_sent_at"])
            audit_service.record(action="billing.plan_reminder_sent", organization=organization,
                                 resource_type="organization", resource_id=str(organization.pk),
                                 metadata={"reminder": step + 1, "recipients": len(users)})
        counts["queued"] += 1
    logger.info("plan_reminders %s", counts)
    return counts
