from __future__ import annotations

import json
import logging

from django.contrib import messages
from django.db import connection
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_safe

from .exceptions import DomainError

logger = logging.getLogger("ba.core")


@require_safe  # GET and HEAD: uptime monitors and crawlers often send HEAD
def landing(request):
    if request.user.is_authenticated:
        return redirect("staff-dashboard" if _is_staff(request.user) else "client-overview")
    from apps.website.home import published_copy

    return render(request, "banda/public/landing.html", landing_context(published_copy()))


def landing_context(home, *, preview=None) -> dict:
    """Everything the home page shows. `home` is the words (apps/website/home.py); `preview` a draft version."""
    from apps.catalogue.models import ServiceCategory
    from apps.website.services import published_pages

    categories = ServiceCategory.objects.filter(is_active=True).order_by("sort_order", "name")
    pricing_data, prices = _landing_prices()
    service_counts, service_total = _service_counts()
    from apps.catalogue import guides

    return {"categories": categories, "site_pages": published_pages(), "pricing_data": pricing_data, "prices": prices,
            "service_counts": service_counts, "service_total": service_total, "guides": guides.industries(),
            "home": home, "home_preview": preview,
            "structured_data": None if preview else _structured_data(home, categories)}


def _structured_data(home, categories):
    from django.utils.safestring import mark_safe

    from apps.website import seo

    # Safe: seo.ld_json escapes <, > and & inside the JSON.
    return mark_safe(seo.ld_json(seo.home_structured_data(home, categories)))


def _service_counts():
    """How many tasks each category on the landing page links to (by slug, with - as _), and the total."""
    from django.db.models import Count

    from apps.catalogue.services import submittable_versions

    every = submittable_versions()
    counts = {row["definition__category__slug"].replace("-", "_"): row["n"]
              for row in every.order_by().values("definition__category__slug").annotate(n=Count("pk"))}
    counts["creator"] = every.filter(definition__creator=True).count()
    return counts, every.count()


def _landing_prices():
    """Plan prices for the landing page, from the plans and billing settings in the app.

    Returns the data the price switch uses, and the Nigeria monthly prices for the page as served.
    """
    from apps.billing import pricing
    from apps.billing.models import BillingSettings, Plan
    from apps.core.countries import REGION_INTERNATIONAL, REGION_NIGERIA
    from apps.core.exceptions import ValidationFailure

    def naira(minor: int) -> str:
        return f"₦{minor // 100:,}"

    data = {"plans": {}, "discount": BillingSettings.current().yearly_discount_pct, "legal": {}, "save": {}}
    shown: dict = {}
    for plan in Plan.objects.filter(is_active=True, price_minor__gt=0):
        entry = {}
        for region in (REGION_NIGERIA, REGION_INTERNATIONAL):
            try:
                month = pricing.plan_price(plan, region, "month")
                year = pricing.plan_price(plan, region, "year")
            except ValidationFailure:
                continue
            entry[region] = {"month": month.amount_minor, "year": year.amount_minor, "currency": month.currency}
        data["plans"][plan.slug] = entry
        if REGION_NIGERIA in entry:
            shown[plan.slug] = {"ng_month": naira(entry[REGION_NIGERIA]["month"])}
    for region in (REGION_NIGERIA, REGION_INTERNATIONAL):
        # "Save 15%" or "Save up to 15%": from the real prices, since plans can save different amounts.
        data["save"][region] = pricing.saving_label([
            pricing.yearly_saving_pct(e[region]["month"], e[region]["year"])
            for e in data["plans"].values() if region in e])
    for region in (REGION_NIGERIA, REGION_INTERNATIONAL):
        minor, currency = pricing.extra_legal_fee(region)
        if minor:
            data["legal"][region] = {"minor": minor, "currency": currency}
    if REGION_NIGERIA in data["legal"]:
        shown["legal_ng"] = naira(data["legal"][REGION_NIGERIA]["minor"])
    return data, shown


def _is_staff(user) -> bool:
    return bool(getattr(user, "staff_role", ""))


@require_safe  # GET and HEAD: uptime monitors often check with HEAD
def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:  # noqa: BLE001  # pragma: no cover - any database failure means "unavailable"
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


def csrf_failure(request, reason=""):
    return render(
        request,
        "errors/403.html",
        {"reason": "Your form session expired or the request could not be verified."},
        status=403,
    )


def permission_denied_view(request, exception=None):
    return render(request, "errors/403.html", {"reason": ""}, status=403)


def not_found_view(request, exception=None):
    return render(request, "errors/404.html", {}, status=404)


def bad_request_view(request, exception=None):
    return render(request, "errors/400.html", {}, status=400)


# Shown if even the styled error page can't be drawn (the database is down, say): plain,
# self-contained, and never includes anything about the error itself.
FALLBACK_500 = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">'
    "<title>Something went wrong · banda — B &amp; A Essentials</title></head>"
    '<body style="margin:0;min-height:100vh;display:grid;place-items:center;padding:40px 20px;background:#F5F0E8;'
    'color:#1C1712;font:15px/1.6 system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;text-align:center">'
    '<main style="max-width:460px"><p style="font-weight:800;font-size:30px;margin:0">banda</p>'
    '<h1 style="font-size:24px;margin:20px 0 0">Something went wrong</h1>'
    '<p style="color:#5C534A">The team has been told. Please try again in a minute.</p>'
    '<p style="color:#8A8178;font-size:13px">If this keeps happening, email support@bandaessentials.com</p>'
    '<p><a href="/" style="color:#C1572A;font-weight:600">Home</a></p></main></body></html>'
)


def server_error_view(request):
    try:
        return render(request, "errors/500.html", {}, status=500)
    except Exception:  # the page's own layout failed too; still show nothing technical
        logger.exception("error_page_failed")
        return HttpResponse(FALLBACK_500, status=500)


def handle_domain_error(request, error: DomainError, *, redirect_to: str):
    """Translate a domain error into a safe user-facing response.

    HTMX callers receive the message in-band so a partial can render it;
    ordinary form posts get a redirect with a flash message.
    """
    if request.headers.get("HX-Request"):
        return HttpResponse(
            json.dumps({"ok": False, "code": error.code, "message": error.message}),
            status=error.http_status,
            content_type="application/json",
        )
    messages.error(request, error.message)
    return redirect(redirect_to)
