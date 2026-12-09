"""Billing services, split by job into the modules below.

This module re-exports them so existing imports (`from apps.billing import services`,
`services.start_plan_checkout(...)`) keep working. New code can import from the module
that owns the function.

- allowance: Subscriptions, allowance and eligibility
- payments: Recording paid invoices
- checkout: Starting checkouts
- provider_events: Webhooks and return-page checks
"""

from __future__ import annotations

from .allowance import (
    Eligibility,
    active_subscription,
    add_months,
    allowance_remaining,
    eligibility,
    ensure_invoice,
    in_paid_time,
    release_allowance,
    reserve_allowance,
    task_window_start,
)
from .checkout import (
    PaymentProviderUnavailable,
    _create_attempt,
    _refuse_if_closing,
    _start_checkout,
    can_pay_invoice,
    start_invoice_checkout,
    start_plan_checkout,
    start_upgrade_checkout,
    upgrade_charge,
    upgrade_charge_minor,
    upgrade_options,
)
from .payments import (
    _advance_task_after_payment,
    is_fee_invoice,
    record_offline_payment,
    verify_payment,
)
from .provider_events import (
    RETURN_CHECK_SECONDS,
    _activate_subscription,
    _apply_charge_success,
    _apply_upgrade,
    _flag_card_country,
    _normalise_event,
    _store_and_apply,
    _verify_signature,
    confirm_on_return,
    process_webhook,
)

__all__ = [
    "RETURN_CHECK_SECONDS",
    "Eligibility",
    "PaymentProviderUnavailable",
    "_activate_subscription",
    "_advance_task_after_payment",
    "_apply_charge_success",
    "_apply_upgrade",
    "_create_attempt",
    "_flag_card_country",
    "_normalise_event",
    "_refuse_if_closing",
    "_start_checkout",
    "_store_and_apply",
    "_verify_signature",
    "active_subscription",
    "add_months",
    "allowance_remaining",
    "can_pay_invoice",
    "confirm_on_return",
    "eligibility",
    "ensure_invoice",
    "in_paid_time",
    "is_fee_invoice",
    "process_webhook",
    "record_offline_payment",
    "release_allowance",
    "reserve_allowance",
    "start_invoice_checkout",
    "start_plan_checkout",
    "start_upgrade_checkout",
    "task_window_start",
    "upgrade_charge",
    "upgrade_charge_minor",
    "upgrade_options",
    "verify_payment",
]
