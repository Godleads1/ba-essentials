from __future__ import annotations

from django.conf import settings
from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.billing import pilot, plan_rules, pricing, renewals
from apps.billing import services as billing
from apps.billing.models import Invoice, PaymentAttempt, Plan, UsageLedger
from apps.catalogue.models import ServiceCategory
from apps.core import ratelimit
from apps.core.client_ip import client_ip
from apps.core.exceptions import PermissionFailure, ValidationFailure
from apps.organizations.access import client_required

CHECKOUT_LIMITED = ("You've started a lot of payments in a short time, so we've paused new ones for this hour. "
                    "If a payment is stuck, email support and we'll help.")


def _checkout_limited(request) -> bool:
    """Card testing: someone tries stolen cards by starting checkout after checkout.

    Limited per account and per connection, before anything is sent to the payment provider.
    Reaching either limit is audited, and the audit raises a security alert.
    """
    ip = client_ip(request) or "-"
    for scope, key, limit in (
        ("checkout-user", str(request.user.pk), settings.CHECKOUT_STARTS_PER_ACCOUNT_PER_HOUR),
        ("checkout-ip", ip, settings.CHECKOUT_STARTS_PER_IP_PER_HOUR),
    ):
        if not ratelimit.hit(scope, key, limit=limit, window_seconds=3600):
            from apps.audit import services as audit_service
            from apps.audit.models import AuditEvent

            audit_service.record(
                action="billing.checkout_limited", actor=request.user, organization_id=request.organization.pk,
                resource_type="organization", resource_id=str(request.organization.pk),
                result=AuditEvent.Result.DENIED, metadata={"limit": scope, "per_hour": limit},
            )
            messages.error(request, CHECKOUT_LIMITED)
            return True
    return False


def _renewal_price(subscription):
    if subscription is None:
        return None
    try:
        return renewals.renewal_price(subscription)[1]
    except ValidationFailure:
        return None


@client_required
@require_GET
def plan_home(request):
    from apps.billing.models import InvoiceStatus, Subscription, SubscriptionStatus

    subscription = billing.active_subscription(request.organization)
    paused = Subscription.objects.filter(
        organization=request.organization, status=SubscriptionStatus.PAST_DUE
    ).select_related("plan").first()
    renewal_invoice = Invoice.objects.filter(
        organization=request.organization, status=InvoiceStatus.ISSUED, renews_period_end__isnull=False
    ).order_by("-issued_at").first()
    usage = UsageLedger.objects.filter(
        organization=request.organization
    ).select_related("task")
    if subscription is not None:
        usage = usage.filter(period_start=billing.task_window_start(subscription))
    region = request.organization.region
    plans = []
    rate_error = ""
    on_pilot = pilot.is_pilot(subscription)
    if subscription is None or on_pilot:  # the Founders Pilot is replaced by buying a plan
        rate = None
        for plan in Plan.objects.filter(is_active=True, price_minor__gt=0).order_by("rank", "price_minor"):
            try:
                monthly = pricing.plan_price(plan, region, "month", rate=rate)
                yearly = pricing.plan_price(plan, region, "year", rate=monthly.rate)
            except ValidationFailure as exc:
                rate_error = exc.message
                continue
            rate = monthly.rate
            plans.append((plan, monthly, yearly))
    legal_fee, legal_currency = pricing.extra_legal_fee(region)
    from apps.tasks.dashboard import plan_usage

    entries = list(usage.select_related("task__service_version__definition__category").order_by("-created_at")[:100])
    by_category: dict[str, int] = {}
    for entry in entries:
        if entry.task_id:
            name = entry.task.service_version.definition.category.name
            by_category[name] = by_category.get(name, 0) + entry.units
    spent = sum(by_category.values()) or 1
    gauge = plan_usage(request.organization, subscription)
    return render(
        request,
        "banda/app/plan.html",
        {
            "gauge": gauge,
            "used_pct": min(100, gauge["percent"]) if gauge else 0,
            "days_left": max(0, (subscription.period_end - timezone.now()).days) if subscription else None,
            "by_category": [(name, n, round(n / spent * 100)) for name, n in
                            sorted(by_category.items(), key=lambda kv: -kv[1])],
            "subscription": subscription,
            "allowance_remaining": billing.allowance_remaining(request.organization),
            "usage": entries,
            "plans": plans,
            "rate_error": rate_error,
            "region": region,
            "provider_name": "Paystack" if region == "ng" else "Flutterwave",
            "yearly_saving": pricing.saving_label(
                [pricing.yearly_saving_pct(m.amount_minor, y.amount_minor) for _, m, y in plans]),
            "extra_legal_fee": legal_fee,
            "extra_legal_currency": legal_currency,
            "can_buy": request.membership.role == "owner",
            "upgrades": billing.upgrade_options(request.organization),
            "legal_remaining": plan_rules.legal_reviews_remaining(request.organization),
            "legal_window_start": plan_rules.legal_window_start(subscription) if subscription else None,
            "categories": [
                (category, plan_rules.category_access(request.organization, category))
                for category in ServiceCategory.objects.filter(is_active=True)
            ],
            "payments_enabled": settings.PAYMENTS_ENABLED,
            "paused": paused,
            "renewal_invoice": renewal_invoice,
            "saved_card": renewals.saved_card(request.organization.pk),
            "downgrades": (
                Plan.objects.filter(is_active=True, price_minor__gt=0, rank__lt=subscription.plan.rank).order_by("rank")
                if subscription and not on_pilot else []
            ),
            "renewal_price": None if on_pilot else _renewal_price(subscription),
            "is_pilot": on_pilot,
            "paused_ends": paused.paused_at + renewals.END_AFTER_PAUSE if paused and paused.paused_at else None,
            "reminder_on": subscription.period_end - renewals.REMINDER_LEAD if subscription else None,
            "pause_on": renewals.grace_end(subscription.period_end) if subscription else None,
            "now": timezone.now(),
        },
    )


@client_required
@require_POST
def plan_checkout(request, plan_slug):
    """Start Paystack checkout for a plan. The price comes from the database only."""
    if _checkout_limited(request):
        return redirect("plan-home")
    return_url = request.build_absolute_uri(reverse("plan-checkout-return"))
    try:
        checkout_url = billing.start_plan_checkout(
            organization=request.organization,
            membership=request.membership,
            plan_slug=plan_slug,
            return_url=return_url,
            interval=request.POST.get("interval", "month"),
        )
    except (ValidationFailure, PermissionFailure) as exc:
        messages.error(request, exc.message)
        return redirect("plan-home")
    # Both clients only return an https address on the provider's own checkout host.
    return redirect(checkout_url)


@client_required
@require_POST
def plan_upgrade(request, plan_slug):
    """Move up to a bigger plan. Today's price comes from the server; the plan changes only once Paystack confirms."""
    if _checkout_limited(request):
        return redirect("plan-home")
    return_url = request.build_absolute_uri(reverse("plan-checkout-return"))
    try:
        checkout_url = billing.start_upgrade_checkout(
            organization=request.organization,
            membership=request.membership,
            plan_slug=plan_slug,
            return_url=return_url,
        )
    except (ValidationFailure, PermissionFailure) as exc:
        messages.error(request, exc.message)
        return redirect("plan-home")
    return redirect(checkout_url)


def _plan_change(request, action, success: str):
    try:
        action()
    except (ValidationFailure, PermissionFailure) as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, success)
    return redirect("plan-home")


@client_required
@require_POST
def plan_cancel(request):
    """The client won't renew: reminders stop and the plan runs to the end of the paid period."""
    return _plan_change(
        request, lambda: renewals.cancel_renewal(request.organization, request.membership),
        "Done. We won't send renewal reminders. Your plan stays active until the end of this period, then ends.",
    )


@client_required
@require_POST
def plan_resume(request):
    return _plan_change(
        request, lambda: renewals.undo_cancel(request.organization, request.membership),
        "Done. We'll remind you before your plan ends, with a link to pay.",
    )


@client_required
@require_POST
def plan_downgrade(request):
    return _plan_change(
        request,
        lambda: renewals.schedule_downgrade(request.organization, request.membership, request.POST.get("plan", "")),
        "Done. The smaller plan starts at your next renewal.",
    )


@client_required
@require_POST
def plan_downgrade_undo(request):
    return _plan_change(
        request, lambda: renewals.undo_downgrade(request.organization, request.membership),
        "You'll stay on your current plan.",
    )


@client_required
@require_POST
def card_remove(request):
    return _plan_change(
        request, lambda: renewals.remove_card(request.organization, request.membership),
        "Card removed. We'll send you a payment link before each renewal instead.",
    )


@client_required
@require_POST
def invoice_checkout(request, invoice_id):
    """Pay a request invoice (quote or third-party fees) with Paystack.

    The browser says which invoice; the amount comes from the stored invoice only.
    """
    invoice = (
        Invoice.objects.filter(pk=invoice_id, organization=request.organization)
        .select_related("task")
        .first()
    )
    if invoice is None:
        raise Http404("Invoice not found.")
    back = (
        reverse("task-detail", kwargs={"task_id": invoice.task_id}) if invoice.task_id
        else reverse("billing-home")
    )
    if _checkout_limited(request):
        return redirect(back)
    return_url = request.build_absolute_uri(reverse("plan-checkout-return"))
    try:
        checkout_url = billing.start_invoice_checkout(
            invoice=invoice, membership=request.membership, return_url=return_url
        )
    except (ValidationFailure, PermissionFailure) as exc:
        messages.error(request, exc.message)
        return redirect(back)
    return redirect(checkout_url)


@client_required
@require_GET
def plan_checkout_return(request):
    """Where Paystack or Flutterwave sends the client back after paying.

    Nothing the browser sends back is trusted. While the payment is still pending, the
    server asks the provider directly (`billing.confirm_on_return`), so a confirmed
    payment shows in seconds even when the provider's webhook is slow.
    """
    reference = (
        request.GET.get("reference") or request.GET.get("trxref") or request.GET.get("tx_ref") or ""
    )[:64]
    attempt = (
        PaymentAttempt.objects.select_related("invoice", "invoice__plan", "invoice__task")
        .filter(reference=reference, invoice__organization=request.organization)
        .first()
    )
    if attempt is None:
        raise Http404("Payment not found.")
    outcome = billing.confirm_on_return(attempt)
    if outcome not in ("disabled", "settled", "throttled", "not_yet"):
        attempt.refresh_from_db()
        attempt.invoice.refresh_from_db()
    subscription = billing.active_subscription(request.organization)
    return render(
        request,
        # Before the first plan is active, the result is shown outside the app (PLAN_REQUIRED).
        "banda/auth/checkout_return.html" if settings.PLAN_REQUIRED and subscription is None
        else "banda/app/checkout_return.html",
        {
            "attempt": attempt,
            "invoice": attempt.invoice,
            "paid": attempt.invoice.status == "paid",
            "subscription": subscription,
        },
    )


@client_required
@require_GET
def billing_home(request):
    """Billing & Invoices: what's owed, what's paid, the invoices, and how the plan renews."""
    from collections import defaultdict

    from django.db.models import Q

    from apps.billing.models import InvoiceStatus
    from apps.communications.services import mark_read_for

    mark_read_for(request.user, kinds=("billing",))
    from apps.core import client_status

    organization = request.organization
    every = Invoice.objects.filter(organization=organization).select_related("task", "plan")
    year_start = timezone.localtime().replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    owed, paid = defaultdict(int), defaultdict(int)
    owed_count = 0
    for status, amount, currency, paid_at in every.values_list("status", "amount_minor", "currency", "paid_at"):
        if status == InvoiceStatus.ISSUED:
            owed[currency] += amount
            owed_count += 1
        elif status == InvoiceStatus.PAID and paid_at and paid_at >= year_start:
            paid[currency] += amount

    show = request.GET.get("status", "")
    query = (request.GET.get("q") or "").strip()[:60]
    invoices = every
    if show == "open":
        invoices = invoices.filter(status=InvoiceStatus.ISSUED)
    elif show == "paid":
        invoices = invoices.filter(status=InvoiceStatus.PAID)
    else:
        show = ""
    if query:
        invoices = invoices.filter(Q(number__icontains=query) | Q(task__reference__icontains=query)
                                   | Q(task__title__icontains=query) | Q(plan__name__icontains=query))
    now = timezone.now()
    rows = []
    for invoice in invoices.order_by("-issued_at")[:100]:
        state = invoice.status
        if state == InvoiceStatus.ISSUED and invoice.due_at and invoice.due_at < now:
            state = "overdue"
        rows.append({
            "invoice": invoice,
            "about": _invoice_about(invoice),
            "status": client_status.INVOICE_STATUS.get(state, client_status.INVOICE_STATUS["issued"]),
            "payable": (settings.PAYMENTS_ENABLED and invoice.status == InvoiceStatus.ISSUED
                        and billing.can_pay_invoice(invoice, request.membership)
                        and (invoice.plan_id is None or invoice.renews_period_end is not None)
                        and invoice.currency in ("NGN", "USD")),
        })
    subscription = billing.active_subscription(organization)
    return render(request, "banda/app/billing.html", {
        "rows": rows, "show": show, "query": query, "filtered": bool(show or query),
        "owed": dict(owed), "owed_count": owed_count, "paid": dict(paid), "year": year_start.year,
        "subscription": subscription,
        "allowance_remaining": billing.allowance_remaining(organization),
        "renewal_price": _renewal_price(subscription),
        "saved_card": renewals.saved_card(organization.pk),
        "can_buy": request.membership.role == "owner",
        "payments_enabled": settings.PAYMENTS_ENABLED,
        "provider_name": "Paystack" if organization.region == "ng" else "Flutterwave",
    })


def _invoice_about(invoice) -> str:
    if invoice.task_id:
        return f"{invoice.task.reference} · {invoice.task.title}"
    if invoice.renews_period_end:
        return f"{invoice.plan.name} plan renewal" if invoice.plan_id else "Plan renewal"
    if invoice.upgrade_from_id:
        return f"Upgrade to {invoice.plan.name}" if invoice.plan_id else "Plan upgrade"
    if invoice.plan_id:
        return f"{invoice.plan.name} plan, {'yearly' if invoice.interval == 'year' else 'monthly'}"
    return "Invoice"



# ---------- PLAN_REQUIRED: choose and pay for a plan before the app opens ----------

@client_required
@require_http_methods(["GET", "POST"])
def start_plan(request):
    """The step after setting up the business: pay for the plan chosen at sign-up.

    Shown outside the app (no menu). Once a plan is active the dashboard opens; until
    then every client page leads here (apps/billing/middleware.py).
    """
    from apps.billing.models import InvoiceStatus

    if billing.active_subscription(request.organization) is not None:
        request.session.pop("chosen_plan", None)
        return redirect("client-overview")
    region = request.organization.region
    plans, rate, rate_error = [], None, ""
    for plan in Plan.objects.filter(is_active=True, price_minor__gt=0).order_by("rank", "price_minor"):
        try:
            monthly = pricing.plan_price(plan, region, "month", rate=rate)
            yearly = pricing.plan_price(plan, region, "year", rate=monthly.rate)
        except ValidationFailure as exc:
            rate_error = exc.message
            continue
        rate = monthly.rate
        plans.append((plan, monthly, yearly))
    slugs = [p.slug for p, _, _ in plans]
    chosen = request.POST.get("plan") or request.session.get("chosen_plan") or (slugs[0] if slugs else "")
    if chosen not in slugs:
        chosen = slugs[0] if slugs else ""
    can_buy = request.membership.role == "owner"

    if request.method == "POST":
        if _checkout_limited(request):
            return redirect("start-plan")
        request.session["chosen_plan"] = chosen
        try:
            checkout_url = billing.start_plan_checkout(
                organization=request.organization, membership=request.membership, plan_slug=chosen,
                return_url=request.build_absolute_uri(reverse("plan-checkout-return")),
                interval="year" if request.POST.get("interval") == "year" else "month",
            )
        except (ValidationFailure, PermissionFailure) as exc:
            messages.error(request, exc.message)
            return redirect("start-plan")
        return redirect(checkout_url)  # an https address on the provider's own checkout host

    renewal_invoice = Invoice.objects.filter(
        organization=request.organization, status=InvoiceStatus.ISSUED, renews_period_end__isnull=False
    ).order_by("-issued_at").first()
    return render(request, "banda/auth/start_plan.html", {
        "plans": plans, "chosen": chosen, "can_buy": can_buy, "rate_error": rate_error,
        "payments_enabled": settings.PAYMENTS_ENABLED, "renewal_invoice": renewal_invoice,
        "provider_name": "Paystack" if region == "ng" else "Flutterwave",
        "support_email": settings.SUPPORT_EMAIL,
    })
