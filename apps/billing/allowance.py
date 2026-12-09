"""Plan subscriptions, the monthly request allowance and whether a request can start."""

from __future__ import annotations

import calendar
import logging
from dataclasses import dataclass
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit import services as audit_service
from apps.core.dates import local
from apps.core.sequences import next_value
from apps.quotes.models import Quote, QuoteStatus

from .models import (
    COVERING_USAGE_KINDS,
    Invoice,
    InvoiceStatus,
    Subscription,
    SubscriptionStatus,
    UsageKind,
    UsageLedger,
)

logger = logging.getLogger("ba.billing")


def add_months(moment, months: int):
    """Same day and time `months` later, clamped to the end of shorter months."""
    month_index = moment.month - 1 + months
    year = moment.year + month_index // 12
    month = month_index % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


@dataclass(frozen=True)
class Eligibility:
    allowed: bool
    reason: str
    invoice: Invoice | None = None


def active_subscription(organization) -> Subscription | None:
    now = timezone.now()
    subscription = (
        Subscription.objects.filter(organization=organization, status=SubscriptionStatus.ACTIVE)
        .select_related("plan")
        .first()
    )
    if subscription is None or not in_paid_time(subscription, now):
        return None
    return subscription


def in_paid_time(subscription: Subscription, now=None) -> bool:
    """Inside the paid period, or in the 5-business-day grace period after it ended unpaid (Terms 5.6.3)."""
    now = now or timezone.now()
    if subscription.period_start <= now <= subscription.period_end:
        return True
    return bool(
        subscription.grace_until and subscription.period_end < now <= subscription.grace_until
    )


def task_window_start(subscription: Subscription, now=None):
    """Start of the current month of tasks. A yearly plan still gets its tasks month by month."""
    now = now or timezone.now()
    start, k = subscription.period_start, 0
    while add_months(subscription.period_start, k + 1) <= now:
        k += 1
        start = add_months(subscription.period_start, k)
    return start


def allowance_remaining(organization) -> int:
    subscription = active_subscription(organization)
    if subscription is None:
        return 0
    used = (
        UsageLedger.objects.filter(
            organization=organization,
            kind=UsageKind.ALLOWANCE,
            period_start=task_window_start(subscription),
        ).aggregate(total=Sum("units"))["total"]
        or 0
    )
    return max(0, subscription.plan.monthly_task_allowance - used)


def reserve_allowance(task, quote_version=None) -> bool:
    """Reserve the plan tasks, or legal reviews for Legal & IP work, that a request uses.

    How many comes from the service's weight in the catalogue, or the number staff set
    on the quote for a bigger request. Quoted services never use the plan; Tax Readiness
    (a workspace) is covered without using any. Runs under a row lock on the
    subscription. Returns False when there isn't enough left, so the work is quoted instead.
    """
    from . import plan_rules

    lane = plan_rules.lane_for(task.service_version)
    if lane == plan_rules.LANE_QUOTED:
        return False
    legal = lane == plan_rules.LANE_LEGAL
    units = plan_rules.units_for(task.service_version, quote_version)
    if plan_rules.outside_plan_region(task):
        # Work for a country outside Africa on a naira or Africa plan is quoted, never covered.
        audit_service.record(
            action="billing.allowance_skipped_work_country",
            actor=None,
            organization_id=task.organization_id,
            resource_type="task",
            resource_id=str(task.pk),
            metadata={"work_country": task.work_country},
        )
        return False
    with transaction.atomic():
        subscription = plan_rules.lock_active_subscription(task.organization_id)
        if subscription is None:
            return False
        if legal:
            kind = UsageKind.LEGAL
            limit = subscription.plan.legal_review_allowance
            window = plan_rules.legal_window_start(subscription)
        else:
            kind = UsageKind.ALLOWANCE
            limit = subscription.plan.monthly_task_allowance
            window = task_window_start(subscription)
        if legal:
            used = plan_rules.legal_reviews_used(task.organization_id, subscription)
        else:
            used = (
                UsageLedger.objects.filter(
                    organization_id=task.organization_id, kind=kind, period_start=window
                ).aggregate(total=Sum("units"))["total"]
                or 0
            )
        if used + units > limit:
            return False
        try:
            with transaction.atomic():
                UsageLedger.objects.create(
                    organization_id=task.organization_id,
                    task=task,
                    kind=kind,
                    units=units,
                    period_start=window,
                )
        except IntegrityError:
            return True
    audit_service.record(
        action="billing.legal_review_reserved" if legal else "billing.allowance_reserved",
        actor=None,
        organization_id=task.organization_id,
        resource_type="task",
        resource_id=str(task.pk),
        metadata={"units": units},
    )
    return True


def release_allowance(task) -> None:
    UsageLedger.objects.filter(task=task, kind__in=COVERING_USAGE_KINDS).delete()


def ensure_invoice(task, quote_version) -> Invoice:
    existing = Invoice.objects.filter(task=task, quote_version=quote_version).first()
    if existing is not None:
        return existing
    number = next_value("invoice.number", start=1000)
    invoice = Invoice.objects.create(
        number=f"INV-{local(timezone.now()):%Y}-{number}",
        organization_id=task.organization_id,
        task=task,
        quote_version=quote_version,
        amount_minor=quote_version.amount_minor,
        currency=quote_version.currency,
        status=InvoiceStatus.ISSUED,
        due_at=timezone.now() + timedelta(days=14),
    )
    audit_service.record(
        action="billing.invoice_issued",
        actor=None,
        organization_id=task.organization_id,
        resource_type="invoice",
        resource_id=str(invoice.pk),
        metadata={"amount_minor": invoice.amount_minor, "currency": invoice.currency},
    )
    return invoice


def eligibility(task) -> Eligibility:
    if UsageLedger.objects.filter(task=task, kind__in=COVERING_USAGE_KINDS).exists():
        return Eligibility(True, "Covered by the plan allowance.")

    quote = Quote.objects.filter(task=task).first()
    accepted = (
        quote.versions.filter(status=QuoteStatus.ACCEPTED).order_by("-version_number").first()
        if quote
        else None
    )
    if accepted is not None and accepted.amount_minor == 0:
        return Eligibility(True, "No charge for this request.")

    # Third-party fee invoices pay organisations, not for the work itself.
    work_invoices = Invoice.objects.filter(task=task, fee_request__isnull=True)
    paid = work_invoices.filter(status=InvoiceStatus.PAID).order_by("-issued_at").first()
    if paid is not None:
        return Eligibility(True, "Invoice paid.", paid)

    outstanding = work_invoices.filter(status=InvoiceStatus.ISSUED).order_by("-issued_at").first()
    if outstanding is not None:
        return Eligibility(False, "Payment is still outstanding.", outstanding)

    return Eligibility(False, "No plan allowance or paid invoice is on record.")
