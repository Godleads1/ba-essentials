"""When PLAN_REQUIRED is on, a client business must have a paid plan before using banda.

Sign-up asks for a plan, and after setting up the business the client pays for it on a
"Start your plan" page outside the app. A signed-in client whose business has no active
plan (or Founders Pilot) is sent to that page from every page of the client app: nothing
of the app opens until a plan is paid. Only setting up the business, paying (a plan or a
renewal invoice) and the payment result stay open. The start page gives the support
address for help, a copy of their data or closing the account.
Staff are never affected. Off by default (settings.PLAN_REQUIRED).
"""
from __future__ import annotations

from django.conf import settings
from django.shortcuts import redirect
from django.urls import Resolver404, resolve

# Client pages that stay open without a plan.
ALLOWED = {
    "organization-onboarding", "switch-organization",
    "start-plan", "plan-checkout-return", "invoice-checkout",
}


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
    if name in ALLOWED:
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
            return redirect("start-plan")
        return self.get_response(request)
