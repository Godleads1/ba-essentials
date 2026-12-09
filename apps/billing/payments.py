"""Recording a paid invoice, from a provider or by hand, and moving its request on."""

from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from apps.audit import services as audit_service
from apps.core.exceptions import (
    ValidationFailure,
)

from . import fees
from .models import (
    Invoice,
    InvoiceStatus,
    PaymentAttempt,
    PaymentStatus,
)

logger = logging.getLogger("ba.billing")


def is_fee_invoice(invoice: Invoice) -> bool:
    from .models import FeeRequest

    return FeeRequest.objects.filter(invoice_id=invoice.pk).exists()


def _advance_task_after_payment(invoice: Invoice, actor, *, source: str) -> None:
    """Move a task out of awaiting-payment once the invoice is genuinely paid."""
    if invoice.task_id is None or is_fee_invoice(invoice):
        return
    from apps.tasks import transitions
    from apps.tasks.models import Task, TaskStatus
    from apps.tasks.transitions import Action

    task = Task.objects.get(pk=invoice.task_id)
    if task.status != TaskStatus.AWAITING_PAYMENT:
        return
    transitions.transition(
        task=task,
        action=Action.PAYMENT_VERIFIED,
        actor=actor,
        system=actor is None,
        reason=source,
    )


def verify_payment(
    invoice: Invoice, actor, *, reference: str, amount_minor: int, currency: str
) -> PaymentAttempt:
    """Finance verification path: mark paid and release the task for assignment."""
    attempt = record_offline_payment(
        invoice, actor, reference=reference, amount_minor=amount_minor, currency=currency
    )
    _advance_task_after_payment(invoice, actor, source="Payment verified by finance")
    return attempt


def record_offline_payment(
    invoice: Invoice, actor, *, reference: str, amount_minor: int, currency: str
) -> PaymentAttempt:
    """Finance confirms a bank transfer against an invoice, with evidence."""
    reference = (reference or "").strip()
    if len(reference) < 4:
        raise ValidationFailure("Enter the payment reference from the bank transfer.")

    with transaction.atomic():
        current = Invoice.objects.get(pk=invoice.pk)
        if current.status != InvoiceStatus.ISSUED:
            raise ValidationFailure("Only unpaid invoices can be marked as paid.")
        if amount_minor != current.amount_minor or currency != current.currency:
            raise ValidationFailure("The amount or currency does not match the invoice exactly.")

        attempt = PaymentAttempt.objects.filter(reference=reference).first()
        if attempt is not None and attempt.invoice_id != current.pk:
            raise ValidationFailure("That reference is already used by another invoice.")
        now = timezone.now()
        if attempt is None:
            attempt = PaymentAttempt.objects.create(
                invoice=current,
                provider="manual",
                reference=reference,
                amount_minor=amount_minor,
                currency=currency,
                status=PaymentStatus.SUCCEEDED,
                provider_status="verified manually",
                verified_by=actor,
                verified_at=now,
            )
        else:
            attempt.status = PaymentStatus.SUCCEEDED
            attempt.verified_by = actor
            attempt.verified_at = now
            attempt.save(update_fields=["status", "verified_by", "verified_at", "updated_at"])

        # Conditional write is the serialisation point. If another verification
        # paid this invoice first, this attempt (and its audit entry) rolls back.
        paid = Invoice.objects.filter(pk=current.pk, status=InvoiceStatus.ISSUED).update(
            status=InvoiceStatus.PAID,
            paid_at=now,
            verified_by=actor,
            updated_at=now,
        )
        if not paid:
            raise ValidationFailure("Only unpaid invoices can be marked as paid.")
        fees.mark_paid(current)

        audit_service.record(
            action="billing.payment_verified",
            actor=actor,
            organization_id=current.organization_id,
            resource_type="invoice",
            resource_id=str(current.pk),
            metadata={"reference": reference, "amount_minor": amount_minor},
        )
    return attempt
