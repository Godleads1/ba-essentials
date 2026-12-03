"""When PLAN_REQUIRED is on, a client business must have a paid plan before using banda.

A signed-in client whose business has no active plan (or Founders Pilot) is sent to
Plan & Usage from every page of the client app, except the pages needed to choose and
pay for a plan, pay an invoice, get support, and manage their own account and data
(those stay open so nobody is locked out of their privacy rights or of help).
Staff are never affected. Off by default (settings.PLAN_REQUIRED).
"""
from __future__ import annotations

from django.conf import settings
from django.shortcuts import redirect
from django.urls import Resolver404, resolve

# Client pages that stay open without a plan.
ALLOWED = {
    "organization-onboarding", "switch-organization",
    "plan-home", "plan-checkout", "plan-checkout-return", "plan-resume",
    "billing-home", "invoice-checkout", "card-remove",
    "support-home", "support-new", "support-detail", "support-close",
    "notifications", "notifications-read", "terms-update",
}
ALLOWED_PREFIXES = ("security-",)  # profile, sign-in security, data download, closing the account


def plan_required_for(request) -> bool:
    """True when this request must go to Plan & Usage first."""
    if not getattr(settings, "PLAN_REQUIRED", False):
        return False
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated or getattr(user, "staff_role", ""):
        return False
    if not request.path_info.startswith("/app/"):
        return False
    try:
        name = resolve(request.path_info).url_name or ""
    except Resolver404:
        return False
    if name in ALLOWED or name.startswith(ALLOWED_PREFIXES):
        return False
    from apps.organizations.access import current_membership

    membership = current_membership(request)
    if membership is None:
        return False  # setting up the business comes first
    from .services import active_subscription

    return active_subscription(membership.organization) is None


class PlanRequiredMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if plan_required_for(request):
            return redirect("plan-home")
        return self.get_response(request)
