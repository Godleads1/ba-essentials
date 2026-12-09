"""Starting hosted checkouts for plans, upgrades and invoices."""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.accounts.profile import require_terms_confirmed
from apps.audit import services as audit_service
from apps.core.dates import local
from apps.core.exceptions import (
    PermissionFailure,
    ValidationFailure,
)
from apps.core.sequences import next_value

from . import flutterwave, paystack, pilot, pricing
from .allowance import active_subscription
from .models import (
    BillingInterval,
    Invoice,
    InvoiceStatus,
    PaymentAttempt,
    PaymentStatus,
    Plan,
    Subscription,
    SubscriptionStatus,
)

logger = logging.getLogger("ba.billing")


class PaymentProviderUnavailable(Exception):
    """The payment provider couldn't be reached; the caller should retry later."""


def _refuse_if_closing(organization) -> None:
    from apps.organizations.models import Organization

    org = (
        Organization.objects.filter(pk=organization.pk)
        .values("closure_requested_at", "closed_at")
        .first()
        or {}
    )
    if org.get("closed_at"):
        raise ValidationFailure("This account is closed. Contact support to reopen it.")
    if org.get("closure_requested_at"):
        raise ValidationFailure(
            "This account is set to close. Cancel the closure in Profile & security first."
        )


def start_plan_checkout(
    *,
    organization,
    membership,
    plan_slug: str,
    return_url: str,
    interval: str = "month",
) -> str:
    """Create the plan invoice and payment record, then start Paystack checkout.

    Price, currency and customer all come from the server. Returns the hosted
    checkout address. Nothing is activated here: only a verified payment does
    that (`process_webhook`).
    """
    from apps.organizations.models import MembershipRole

    if not settings.PAYMENTS_ENABLED:
        raise ValidationFailure("Payments aren't open yet.")
    if membership.role != MembershipRole.OWNER:
        raise PermissionFailure("Only the business owner can choose a plan.")
    require_terms_confirmed(membership.user)  # Terms 10.1(b)
    _refuse_if_closing(organization)
    plan = Plan.objects.filter(slug=plan_slug, is_active=True).first()
    if plan is None or plan.price_minor <= 0:
        raise ValidationFailure("That plan isn't available.")
    if plan.currency != "NGN":
        raise ValidationFailure("That plan isn't set up correctly.")
    if interval not in BillingInterval.values:
        raise ValidationFailure("Choose monthly or yearly.")
    current = active_subscription(organization)
    if current is not None and not pilot.is_pilot(current):
        raise ValidationFailure("Your business already has an active plan.")
    # The business's country decides the price and currency, never the browser.
    price = pricing.plan_price(plan, organization.region, interval)

    user = membership.user
    with transaction.atomic():
        # Trying again reuses the open invoice for this plan and price, so an
        # abandoned checkout doesn't leave a trail of unpaid invoices. The old
        # payment reference stays valid: if it's paid late, it pays this invoice.
        invoice = (
            Invoice.objects.select_for_update()
            .filter(
                organization=organization,
                plan=plan,
                upgrade_from__isnull=True,
                status=InvoiceStatus.ISSUED,
                amount_minor=price.amount_minor,
                currency=price.currency,
                interval=price.interval,
            )
            .order_by("-issued_at")
            .first()
        )
        if invoice is None:
            number = next_value("invoice.number", start=1000)
            invoice = Invoice.objects.create(
                number=f"INV-{local(timezone.now()):%Y}-{number}",
                organization=organization,
                plan=plan,
                amount_minor=price.amount_minor,
                currency=price.currency,
                interval=price.interval,
                fx_ngn_per_usd=price.rate,
                status=InvoiceStatus.ISSUED,
                due_at=timezone.now() + timedelta(days=1),
            )
        metadata = {"invoice": invoice.number, "plan": plan.slug, "interval": price.interval}
        attempt = _create_attempt(invoice, user, metadata)
    return _start_checkout(
        attempt, user, return_url=return_url, metadata=metadata, void_on_failure=True
    )


def upgrade_charge(
    subscription: Subscription, target: Plan, now=None, *, rate=None
) -> pricing.Price:
    """The price difference for the time left in the current period, in the business's currency.

    Rounded up to a whole naira or dollar (to the cent for converted rest-of-Africa prices).
    """
    now = now or timezone.now()
    region = subscription.organization.region
    current = pricing.plan_price(subscription.plan, region, subscription.interval, rate=rate)
    wanted = pricing.plan_price(target, region, subscription.interval, rate=current.rate)
    total = int((subscription.period_end - subscription.period_start).total_seconds() * 1_000_000)
    left = max(0, int((subscription.period_end - now).total_seconds() * 1_000_000))
    unit = 1 if region == "africa" else 100
    difference = wanted.amount_minor - current.amount_minor
    # Exact integer ceiling of difference × left ÷ total, then up to the whole unit.
    raw = -(-(difference * left) // total) if total > 0 else 0
    amount = max(unit, -(-raw // unit) * unit)
    return pricing.Price(amount, wanted.currency, subscription.interval, wanted.rate)


def upgrade_charge_minor(subscription: Subscription, target: Plan, now=None) -> int:
    return upgrade_charge(subscription, target, now).amount_minor


def upgrade_options(organization) -> list[tuple[Plan, int]]:
    """Bigger plans the business can move up to now, with today's charge for each."""
    subscription = active_subscription(organization)
    if subscription is None or pilot.is_pilot(subscription):
        return []
    plans = Plan.objects.filter(
        is_active=True, rank__gt=subscription.plan.rank, currency=subscription.plan.currency
    ).order_by("rank")
    options = []
    rate = None
    for plan in plans:
        try:
            charge = upgrade_charge(subscription, plan, rate=rate)
        except ValidationFailure:
            continue  # no dollar price yet, or no rate today
        rate = charge.rate
        options.append((plan, charge))
    return options


def start_upgrade_checkout(*, organization, membership, plan_slug: str, return_url: str) -> str:
    """Move up to a bigger plan mid-cycle. Today's charge covers the rest of the period.

    The plan changes only when Paystack confirms the payment (webhook + verify);
    the period and renewal date stay the same.
    """
    from apps.organizations.models import MembershipRole

    if not settings.PAYMENTS_ENABLED:
        raise ValidationFailure("Payments aren't open yet.")
    if membership.role != MembershipRole.OWNER:
        raise PermissionFailure("Only the business owner can change the plan.")
    require_terms_confirmed(membership.user)  # Terms 10.1(b)
    _refuse_if_closing(organization)
    target = Plan.objects.filter(slug=plan_slug, is_active=True).first()
    if target is None:
        raise ValidationFailure("That plan isn't available.")
    user = membership.user
    with transaction.atomic():
        now = timezone.now()
        # Older unpaid upgrade invoices are replaced, so only today's price can be paid.
        # A late payment on one of those is caught by the webhook and marked refund-due.
        # Invoices are locked before the subscription, the same order as payment
        # confirmation, so the two can't deadlock.
        Invoice.objects.filter(
            organization=organization, status=InvoiceStatus.ISSUED, upgrade_from__isnull=False
        ).update(status=InvoiceStatus.VOID, updated_at=now)
        subscription = (
            Subscription.objects.select_for_update()
            .filter(organization=organization, status=SubscriptionStatus.ACTIVE)
            .select_related("plan")
            .first()
        )
        if subscription is None or not (
            subscription.period_start <= now <= subscription.period_end
        ):
            raise ValidationFailure("Choose a plan first. Upgrades are for an active plan.")
        current = subscription.plan
        if target.rank <= current.rank:
            raise ValidationFailure(
                "Moving to a smaller plan takes effect at renewal, not through an upgrade."
            )
        if target.currency != current.currency:
            raise ValidationFailure("That plan isn't set up correctly.")
        charge = upgrade_charge(subscription, target, now)
        amount = charge.amount_minor
        number = next_value("invoice.number", start=1000)
        invoice = Invoice.objects.create(
            number=f"INV-{local(now):%Y}-{number}",
            organization=organization,
            plan=target,
            upgrade_from=current,
            upgrade_period_end=subscription.period_end,
            amount_minor=amount,
            currency=charge.currency,
            interval=subscription.interval,
            fx_ngn_per_usd=charge.rate,
            status=InvoiceStatus.ISSUED,
            due_at=now + timedelta(days=1),
        )
        metadata = {"invoice": invoice.number, "plan": target.slug, "upgrade_from": current.slug}
        attempt = _create_attempt(invoice, user, metadata)
    return _start_checkout(
        attempt, user, return_url=return_url, metadata=metadata, void_on_failure=True
    )


def can_pay_invoice(invoice: Invoice, membership) -> bool:
    """Only the business owner pays, as only the owner can accept quotes and choose plans."""
    from apps.organizations.models import MembershipRole

    return (
        membership is not None
        and membership.organization_id == invoice.organization_id
        and membership.role == MembershipRole.OWNER
    )


def start_invoice_checkout(*, invoice: Invoice, membership, return_url: str) -> str:
    """Start Paystack checkout for an issued request invoice (quote or third-party fees).

    The amount always comes from the stored invoice; the browser sends only which invoice.
    """
    if not settings.PAYMENTS_ENABLED:
        raise ValidationFailure("Payments aren't open yet.")
    if not can_pay_invoice(invoice, membership):
        raise PermissionFailure("You can't pay this invoice.")
    if invoice.plan_id is not None and invoice.renews_period_end is None:
        raise ValidationFailure("Plan payments are made from the Plan page.")
    if invoice.renews_period_end is not None:
        require_terms_confirmed(membership.user)  # a renewal is a new period: Terms 10.1(b)
    metadata = {"invoice": invoice.number}
    if invoice.task_id:
        metadata["request"] = invoice.task.reference
    with transaction.atomic():
        locked = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if locked.status != InvoiceStatus.ISSUED:
            raise ValidationFailure("This invoice isn't open for payment.")
        if locked.currency not in ("NGN", "USD"):
            raise ValidationFailure("This invoice can't be paid by card.")
        attempt = _create_attempt(locked, membership.user, metadata)
    return _start_checkout(
        attempt, membership.user, return_url=return_url, metadata=metadata, void_on_failure=False
    )


def _create_attempt(invoice: Invoice, user, metadata: dict) -> PaymentAttempt:
    """Record a payment attempt. Call inside the transaction holding the invoice lock."""
    reference = f"BA-{uuid.uuid4().hex[:24].upper()}"
    attempt = PaymentAttempt.objects.create(
        invoice=invoice,
        provider=pricing.provider_for(invoice.currency),
        reference=reference,
        amount_minor=invoice.amount_minor,
        currency=invoice.currency,
        status=PaymentStatus.INITIATED,
    )
    audit_service.record(
        action="billing.checkout_started",
        actor=user,
        organization_id=invoice.organization_id,
        resource_type="invoice",
        resource_id=str(invoice.pk),
        metadata={**metadata, "amount_minor": invoice.amount_minor, "reference": reference},
    )
    return attempt


def _start_checkout(
    attempt: PaymentAttempt, user, *, return_url: str, metadata: dict, void_on_failure: bool
) -> str:
    """Ask Paystack for a checkout. Runs outside any transaction: never hold a lock on a network call."""
    invoice = attempt.invoice
    client = paystack if attempt.provider == "paystack" else flutterwave
    error = (
        paystack.PaystackError if attempt.provider == "paystack" else flutterwave.FlutterwaveError
    )
    try:
        return client.initialize(
            email=user.email,
            amount_minor=attempt.amount_minor,
            currency=attempt.currency,
            reference=attempt.reference,
            callback_url=return_url,
            metadata=metadata,
        )
    except error as exc:
        with transaction.atomic():
            Invoice.objects.select_for_update().filter(pk=invoice.pk).first()
            PaymentAttempt.objects.filter(pk=attempt.pk).update(
                status=PaymentStatus.FAILED,
                provider_status="initialize failed",
                updated_at=timezone.now(),
            )
            # A plan invoice exists only for checkout, so it is voided if no other
            # attempt on it could still be paid. Request invoices stay open to retry.
            if (
                void_on_failure
                and not invoice.payment_attempts.exclude(pk=attempt.pk)
                .exclude(status=PaymentStatus.FAILED)
                .exists()
            ):
                Invoice.objects.filter(pk=invoice.pk, status=InvoiceStatus.ISSUED).update(
                    status=InvoiceStatus.VOID, updated_at=timezone.now()
                )
        logger.warning(
            "%s checkout could not start for %s: %s", attempt.provider, attempt.reference, exc
        )
        raise ValidationFailure("We couldn't start the payment. Please try again.") from exc
