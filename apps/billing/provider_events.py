"""Provider webhooks and return-page checks: verify, store once, then apply the payment."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.audit import services as audit_service
from apps.audit.models import AuditEvent
from apps.core.exceptions import (
    PermissionFailure,
    ValidationFailure,
)

from . import fees, flutterwave, paystack, pilot
from .allowance import add_months, in_paid_time
from .checkout import PaymentProviderUnavailable
from .models import (
    BillingInterval,
    Invoice,
    InvoiceStatus,
    PaymentAttempt,
    PaymentStatus,
    ProviderWebhookEvent,
    Subscription,
    SubscriptionStatus,
)
from .payments import _advance_task_after_payment

logger = logging.getLogger("ba.billing")


def _verify_signature(raw_body: bytes, signature: str, provider: str = "paystack") -> bool:
    if provider == "flutterwave":
        # Flutterwave sends the secret hash set in its dashboard in the `verif-hash` header.
        secret = settings.FLUTTERWAVE_WEBHOOK_HASH
        if not secret:
            raise RuntimeError("Flutterwave webhook hash is not configured.")
        return hmac.compare_digest(secret.encode("utf-8"), (signature or "").encode("utf-8"))
    secret = settings.PAYSTACK_WEBHOOK_SECRET or settings.PAYSTACK_SECRET_KEY
    if not secret:
        raise RuntimeError("Webhook secret is not configured.")
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature or "")


def _normalise_event(provider: str, payload: dict) -> tuple[str, str, dict]:
    """(event type, event id, charge data) in Paystack's shape, whichever provider sent it."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    if provider == "flutterwave":
        kind = str(payload.get("event") or payload.get("event.type") or "")
        charge = kind == "charge.completed" and data.get("status") == "successful"
        transaction_id = str(data.get("id") or data.get("tx_ref") or "")
        # Flutterwave can notify one transaction more than once as its status changes,
        # so the status is part of the stored key: a failed notice never blocks the success.
        status = str(data.get("status") or "unknown")[:32]
        return (
            "charge.success" if charge else kind,
            f"{transaction_id}:{status}" if transaction_id else "",
            {
                "reference": str(data.get("tx_ref") or ""),
                "amount": flutterwave.to_minor(data.get("amount")),
                "currency": data.get("currency"),
                "status": "success" if charge else str(data.get("status") or ""),
            },
        )
    return (
        str(payload.get("event") or ""),
        str(data.get("id") or data.get("reference") or ""),
        data,
    )


def process_webhook(
    *, raw_body: bytes, signature: str, provider: str = "paystack"
) -> tuple[ProviderWebhookEvent, bool]:
    """Verify, store once and apply a provider event. Returns (event, duplicate)."""
    if not settings.PAYMENTS_ENABLED:
        raise RuntimeError("Payments are disabled.")
    if not _verify_signature(raw_body, signature, provider):
        raise PermissionFailure("Invalid webhook signature.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationFailure("Malformed webhook payload.") from exc

    if not isinstance(payload, dict):
        raise ValidationFailure("Malformed webhook payload.")
    event_type, event_id, data = _normalise_event(provider, payload)
    if not event_id:
        raise ValidationFailure("Webhook is missing an event identifier.")
    payload_hash = hashlib.sha256(raw_body).hexdigest()

    # Ask Paystack directly before applying a payment. Done before any row lock,
    # so a slow answer never holds the database. A known duplicate skips the call.
    confirmed = None
    if (
        event_type == "charge.success"
        and not ProviderWebhookEvent.objects.filter(provider=provider, event_id=event_id).exists()
    ):
        reference = str(data.get("reference") or "")
        client = flutterwave if provider == "flutterwave" else paystack
        unavailable = (
            flutterwave.FlutterwaveUnavailable
            if provider == "flutterwave"
            else paystack.PaystackUnavailable
        )
        error = (
            flutterwave.FlutterwaveError if provider == "flutterwave" else paystack.PaystackError
        )
        try:
            confirmed = client.verify(reference) if reference else None
        except unavailable as exc:
            # Nothing is stored, so the provider's retry is processed in full.
            raise PaymentProviderUnavailable(str(exc)) from exc
        except error:
            confirmed = {}

    return _store_and_apply(
        provider=provider,
        event_id=event_id,
        event_type=event_type,
        payload=payload,
        payload_hash=payload_hash,
        data=data,
        confirmed=confirmed,
        signature_valid=True,
    )


def _store_and_apply(
    *,
    provider: str,
    event_id: str,
    event_type: str,
    payload: dict,
    payload_hash: str,
    data: dict,
    confirmed: dict | None,
    signature_valid: bool,
) -> tuple[ProviderWebhookEvent, bool]:
    """Store an event once and apply it. A second copy of the same event changes nothing."""
    with transaction.atomic():
        try:
            with transaction.atomic():
                event = ProviderWebhookEvent.objects.create(
                    provider=provider,
                    event_id=event_id,
                    event_type=event_type,
                    payload_hash=payload_hash,
                    payload=payload,
                    signature_valid=signature_valid,
                )
        except IntegrityError:
            return (
                ProviderWebhookEvent.objects.get(provider=provider, event_id=event_id),
                True,
            )

        outcome = "ignored"
        if event_type == "charge.success":
            outcome = _apply_charge_success(event, data, confirmed)

        event.processed_at = timezone.now()
        event.outcome = outcome[:64]
        event.save(update_fields=["processed_at", "outcome"])
    return event, False


# The return page reloads every few seconds while it waits; ask the provider at most this often.
RETURN_CHECK_SECONDS = 5


def confirm_on_return(attempt: PaymentAttempt) -> str:
    """Ask the provider about a payment when the client comes back from its checkout page.

    The browser's own word (the `status=success` in the return address) is never used.
    The server asks Paystack or Flutterwave directly, with the secret key, exactly as the
    webhook path does, and applies the payment only if their answer matches our record
    (`_apply_charge_success`). The client then sees "Payment confirmed" in seconds even
    when the provider's notice is slow or never comes. The notice, when it arrives, is
    then a harmless duplicate ("already_applied").

    Returns a short outcome for logging: disabled, settled, throttled, unavailable,
    not_yet, or the apply outcome (for example "paid").
    """
    from django.core.cache import cache

    if not settings.PAYMENTS_ENABLED:
        return "disabled"
    if attempt.status not in (PaymentStatus.INITIATED, PaymentStatus.PENDING):
        return "settled"
    if attempt.invoice.status != InvoiceStatus.ISSUED:
        return "settled"
    if not cache.add(f"billing:return-check:{attempt.pk}", 1, RETURN_CHECK_SECONDS):
        return "throttled"

    provider = attempt.provider
    client = flutterwave if provider == "flutterwave" else paystack
    unavailable = (
        flutterwave.FlutterwaveUnavailable
        if provider == "flutterwave"
        else paystack.PaystackUnavailable
    )
    error = flutterwave.FlutterwaveError if provider == "flutterwave" else paystack.PaystackError
    try:
        confirmed = client.verify(attempt.reference)
    except unavailable:
        return "unavailable"
    except error:
        return "not_yet"  # not found or not finished yet; the page asks again shortly
    if confirmed.get("status") != "success":
        return "not_yet"

    payload = {"source": "checkout_return", "reference": attempt.reference}
    event, duplicate = _store_and_apply(
        provider=provider,
        # One per payment. A provider webhook for the same payment has its own id and,
        # arriving later, finds the payment already applied.
        event_id=f"return:{attempt.reference}"[:128],
        event_type="charge.success",
        payload=payload,
        payload_hash=hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode("utf-8")
        ).hexdigest(),
        # The amount and currency we expect; the provider's answer is what is checked.
        data={
            "reference": attempt.reference,
            "amount": attempt.amount_minor,
            "currency": attempt.currency,
        },
        confirmed=confirmed,
        # Not a signed notice: this came from our own call to the provider's API.
        signature_valid=False,
    )
    return "duplicate" if duplicate else event.outcome


def _apply_charge_success(event: ProviderWebhookEvent, data: dict, confirmed: dict | None) -> str:
    reference = str(data.get("reference") or "")
    amount = data.get("amount")
    currency = data.get("currency")

    attempt = PaymentAttempt.objects.select_for_update().filter(reference=reference).first()
    if attempt is None:
        audit_service.record(
            action="billing.webhook_unknown_reference",
            actor=None,
            resource_type="payment_event",
            resource_id=str(event.pk),
            result=AuditEvent.Result.DENIED,
        )
        return "unknown_reference"

    if (
        attempt.provider != event.provider
        or attempt.amount_minor != amount
        or attempt.currency != currency
    ):
        audit_service.record(
            action="billing.webhook_amount_mismatch",
            actor=None,
            organization_id=attempt.invoice.organization_id,
            resource_type="payment_event",
            resource_id=str(event.pk),
            result=AuditEvent.Result.DENIED,
            metadata={"reference": reference},
        )
        return "amount_mismatch"

    # Paystack's own answer must agree with the webhook and with our record.
    confirmed = confirmed or {}
    if (
        confirmed.get("status") != "success"
        or confirmed.get("reference") != reference
        or confirmed.get("amount") != attempt.amount_minor
        or confirmed.get("currency") != attempt.currency
    ):
        audit_service.record(
            action="billing.webhook_not_confirmed",
            actor=None,
            organization_id=attempt.invoice.organization_id,
            resource_type="payment_event",
            resource_id=str(event.pk),
            result=AuditEvent.Result.DENIED,
            metadata={
                "reference": reference,
                "provider_status": str(confirmed.get("status") or "none")[:32],
            },
        )
        return "not_confirmed"

    if attempt.status in (PaymentStatus.SUCCEEDED, PaymentStatus.REFUND_DUE):
        return "already_applied"

    invoice = Invoice.objects.select_for_update().get(pk=attempt.invoice_id)
    # Conditional update: only the event that actually moves the invoice from
    # issued to paid may activate anything, however many events arrive.
    now = timezone.now()
    newly_paid = Invoice.objects.filter(pk=invoice.pk, status=InvoiceStatus.ISSUED).update(
        status=InvoiceStatus.PAID, paid_at=now, updated_at=now
    )
    invoice.refresh_from_db()

    if not newly_paid:
        # Money arrived for an invoice that was already paid (a second checkout)
        # or withdrawn (fees voided after the client opened Paystack). It must
        # not count as payment; finance refunds it.
        attempt.status = PaymentStatus.REFUND_DUE
        attempt.provider_status = f"paid after invoice was {invoice.status}"[:64]
        attempt.save(update_fields=["status", "provider_status", "updated_at"])
        audit_service.record(
            action="billing.payment_refund_due",
            actor=None,
            organization_id=invoice.organization_id,
            resource_type="invoice",
            resource_id=str(invoice.pk),
            result=AuditEvent.Result.DENIED,
            metadata={
                "reference": reference,
                "amount_minor": amount,
                "invoice_status": invoice.status,
            },
        )
        logger.warning(
            "Payment %s arrived for %s invoice %s; refund due",
            reference,
            invoice.status,
            invoice.number,
        )
        return "refund_due"

    attempt.status = PaymentStatus.SUCCEEDED
    attempt.provider_status = str(data.get("status") or "")[:64]
    attempt.save(update_fields=["status", "provider_status", "updated_at"])

    _advance_task_after_payment(invoice, None, source="Provider webhook confirmed payment")
    if newly_paid:
        fees.mark_paid(invoice, confirmed=confirmed)
    if invoice.plan_id and newly_paid:
        if invoice.upgrade_from_id:
            if not _apply_upgrade(invoice):
                # The plan changed or ended before this payment arrived, so it can't
                # count. The invoice is voided and finance refunds the payment.
                Invoice.objects.filter(pk=invoice.pk).update(
                    status=InvoiceStatus.VOID, updated_at=now
                )
                attempt.status = PaymentStatus.REFUND_DUE
                attempt.provider_status = "upgrade no longer applies"
                attempt.save(update_fields=["status", "provider_status", "updated_at"])
                audit_service.record(
                    action="billing.payment_refund_due",
                    actor=None,
                    organization_id=invoice.organization_id,
                    resource_type="invoice",
                    resource_id=str(invoice.pk),
                    result=AuditEvent.Result.DENIED,
                    metadata={
                        "reference": reference,
                        "amount_minor": amount,
                        "reason": "upgrade_stale",
                    },
                )
                return "refund_due"
        else:
            _activate_subscription(invoice)

    _flag_card_country(invoice, confirmed)
    audit_service.record(
        action="billing.webhook_paid",
        actor=None,
        organization_id=invoice.organization_id,
        resource_type="invoice",
        resource_id=str(invoice.pk),
        metadata={"reference": reference, "amount_minor": amount},
    )
    return "paid"


def _flag_card_country(invoice: Invoice, confirmed: dict | None) -> None:
    """Flag a paid card from a different country than the business's, for staff to review.

    Never blocks anything: a Nigerian business can genuinely pay with a UK card.
    """
    from apps.organizations.models import AccountFlag, AccountFlagKind, Organization

    card = str((confirmed or {}).get("card_country") or "").upper()[:2]
    organization = Organization.objects.get(pk=invoice.organization_id)
    if not card or not organization.country or card == organization.country:
        return
    detail = (
        f"Paid {invoice.number} with a card from {card}; the business is in {organization.country}."
    )
    AccountFlag.objects.create(
        organization=organization, kind=AccountFlagKind.CARD_COUNTRY_MISMATCH, detail=detail[:255]
    )
    audit_service.record(
        action="organization.flagged",
        actor=None,
        organization_id=organization.pk,
        resource_type="organization",
        resource_id=str(organization.pk),
        metadata={
            "kind": AccountFlagKind.CARD_COUNTRY_MISMATCH,
            "card_country": card,
            "invoice": invoice.number,
        },
    )


def _apply_upgrade(invoice: Invoice) -> bool:
    """Switch an active plan to the paid-for bigger plan, keeping the period. Inside the webhook's transaction."""
    now = timezone.now()
    subscription = (
        Subscription.objects.select_for_update()
        .filter(organization_id=invoice.organization_id, status=SubscriptionStatus.ACTIVE)
        .select_related("plan")
        .first()
    )
    if (
        subscription is None
        or not (subscription.period_start <= now <= subscription.period_end)
        or subscription.plan_id != invoice.upgrade_from_id
        # Priced for one period: a renewal since then makes it stale.
        or subscription.period_end != invoice.upgrade_period_end
    ):
        return False
    subscription.plan_id = invoice.plan_id
    subscription.save(update_fields=["plan", "updated_at"])
    audit_service.record(
        action="billing.plan_upgraded",
        actor=None,
        organization_id=invoice.organization_id,
        resource_type="subscription",
        resource_id=str(subscription.pk),
        metadata={
            "invoice": invoice.number,
            "from": invoice.upgrade_from_id and str(invoice.upgrade_from_id),
            "to": str(invoice.plan_id),
        },
    )
    return True


def _activate_subscription(invoice: Invoice) -> Subscription:
    """Start (or extend) the plan an invoice paid for. Runs inside the webhook's transaction."""
    now = timezone.now()
    subscription = (
        Subscription.objects.select_for_update()
        .filter(organization_id=invoice.organization_id)
        .first()
    )
    months = 12 if invoice.interval == BillingInterval.YEAR else 1
    if subscription is None:
        subscription = Subscription.objects.create(
            organization_id=invoice.organization_id,
            plan_id=invoice.plan_id,
            period_start=now,
            period_end=add_months(now, months),
            status=SubscriptionStatus.ACTIVE,
            interval=invoice.interval,
        )
    else:
        # A payment made while the period is still running, or during the grace
        # period after it, carries on from the end of the paid
        # period, so paying early never loses days and grace isn't free time.
        # Once service is paused or the plan has ended, the new period starts
        # the day they pay (Terms 5.6.5).
        start = (
            subscription.period_end
            if (
                subscription.status == SubscriptionStatus.ACTIVE
                and (subscription.period_end > now or in_paid_time(subscription, now))
                and not pilot.is_pilot_plan(
                    subscription.plan_id
                )  # a paid plan replaces the pilot today
            )
            else now
        )
        if start < now and add_months(start, months) <= now:
            start = now
        subscription.plan_id = invoice.plan_id
        subscription.period_start = start
        subscription.period_end = add_months(start, months)
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.interval = invoice.interval
        subscription.next_plan = None
        subscription.cancel_at_period_end = False
        subscription.cancel_requested_at = None
        subscription.grace_until = None
        subscription.renewal_attempts = 0
        subscription.last_renewal_attempt_at = None
        subscription.grace_last_day_reminded = False
        subscription.paused_at = None
        subscription.save(
            update_fields=[
                "plan",
                "period_start",
                "period_end",
                "status",
                "interval",
                "next_plan",
                "cancel_at_period_end",
                "cancel_requested_at",
                "grace_until",
                "renewal_attempts",
                "last_renewal_attempt_at",
                "grace_last_day_reminded",
                "paused_at",
                "updated_at",
            ]
        )
    # Requests sent during the grace period start now that the next period is paid (Terms 5.6.3).
    from apps.tasks.models import Task

    released = list(
        Task.objects.filter(
            organization_id=invoice.organization_id, held_for_renewal=True
        ).values_list("pk", flat=True)
    )
    if released:
        Task.objects.filter(pk__in=released).update(held_for_renewal=False, updated_at=now)
        for task_id in released:
            audit_service.record(
                action="task.released_after_renewal",
                actor=None,
                organization_id=invoice.organization_id,
                resource_type="task",
                resource_id=str(task_id),
                metadata={"invoice": invoice.number},
            )
    # Any other unpaid renewal invoice is now out of date and can't be paid.
    Invoice.objects.filter(
        organization_id=invoice.organization_id,
        status=InvoiceStatus.ISSUED,
        renews_period_end__isnull=False,
    ).exclude(pk=invoice.pk).update(status=InvoiceStatus.VOID, updated_at=now)
    audit_service.record(
        action="billing.subscription_activated",
        actor=None,
        organization_id=invoice.organization_id,
        resource_type="subscription",
        resource_id=str(subscription.pk),
        metadata={"invoice": invoice.number, "period_end": subscription.period_end.isoformat()},
    )
    return subscription
