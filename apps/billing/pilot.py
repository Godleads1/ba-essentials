"""The Founders Pilot: a free, 28-day plan for the first founders.

While the pilot is open (FOUNDERS_PILOT_OPENS onwards, until FOUNDERS_PILOT_CLOSES or until
FOUNDERS_PILOT_PLACES businesses have joined), every business created through the normal
sign-up gets the Founders Pilot plan straight away:

- Starter-level services (plan rank 1) and 3 included tasks, for 28 days from joining;
- no plan payment. Quoted work, work beyond the 3 tasks and third-party fees are paid as usual;
- moving to a paid plan is a normal purchase at its full price, and the paid period starts
  the day they pay (it replaces the pilot);
- at the end the pilot simply ends: no renewal, no grace period. The owners are told 3 days
  before, and again when it ends.

Businesses created before the pilot opens never join it, so test accounts don't use places.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit import services as audit_service

SLUG = "founders-pilot"


def _lagos_day_start(value: str):
    if not value:
        return None
    try:
        day = datetime.strptime(value.strip(), "%Y-%m-%d")
    except ValueError:
        return None
    return timezone.make_aware(day, timezone.get_default_timezone())


def opens_at():
    return _lagos_day_start(settings.FOUNDERS_PILOT_OPENS)


def closes_at():
    """The end of the closing day (inclusive), in Lagos time."""
    start = _lagos_day_start(settings.FOUNDERS_PILOT_CLOSES)
    return start + timedelta(days=1) if start else None


def plan():
    from .models import Plan

    return Plan.objects.filter(slug=SLUG, is_active=True).first()


def is_pilot_plan(plan_or_id) -> bool:
    from .models import Plan

    if plan_or_id is None:
        return False
    if isinstance(plan_or_id, Plan):
        return plan_or_id.slug == SLUG
    return Plan.objects.filter(pk=plan_or_id, slug=SLUG).exists()


def is_pilot(subscription) -> bool:
    return subscription is not None and is_pilot_plan(subscription.plan)


def places_used() -> int:
    from apps.organizations.models import Organization

    return Organization.objects.filter(founders_pilot_at__isnull=False).count()


def places_left() -> int:
    return max(0, settings.FOUNDERS_PILOT_PLACES - places_used())


def is_open(now=None) -> bool:
    now = now or timezone.now()
    start, end = opens_at(), closes_at()
    if start is None or now < start or (end is not None and now >= end):
        return False
    return places_left() > 0 and plan() is not None


def summary(now=None) -> dict | None:
    """For staff: whether the pilot is on, and how many places are used. None when it was never set."""
    start = opens_at()
    if start is None:
        return None
    now = now or timezone.now()
    return {"opens": start, "closes": closes_at(), "used": places_used(),
            "places": settings.FOUNDERS_PILOT_PLACES, "open": is_open(now), "started": now >= start}


def enrol(organization, now=None):
    """Put a newly created business on the Founders Pilot if a place is free. Returns the subscription or None."""
    from apps.organizations.models import Organization

    from .models import BillingInterval, Plan, Subscription, SubscriptionStatus

    now = now or timezone.now()
    if not is_open(now):
        return None
    with transaction.atomic():
        # One business at a time takes a place: the pilot plan's row is the lock.
        pilot_plan = Plan.objects.select_for_update().filter(slug=SLUG, is_active=True).first()
        if pilot_plan is None or places_left() <= 0:
            return None
        if Subscription.objects.filter(organization=organization).exists():
            return None  # already on a plan: the pilot is only for new businesses
        subscription = Subscription.objects.create(
            organization=organization, plan=pilot_plan, period_start=now,
            period_end=now + timedelta(days=settings.FOUNDERS_PILOT_DAYS),
            status=SubscriptionStatus.ACTIVE, interval=BillingInterval.MONTH,
        )
        Organization.objects.filter(pk=organization.pk).update(founders_pilot_at=now)
        organization.founders_pilot_at = now
        audit_service.record(action="billing.pilot_joined", actor=None, organization_id=organization.pk,
                             resource_type="subscription", resource_id=str(subscription.pk),
                             metadata={"place": places_used(), "ends": subscription.period_end.isoformat()})
    return subscription
