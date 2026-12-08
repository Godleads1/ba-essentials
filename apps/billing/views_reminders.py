"""The stop link in "finish signing up" reminder emails (apps/billing/plan_reminders.py).

# ziora: public — people open it from an email, often signed out. The signed token in the link
# is the only key; opening the page changes nothing, and stopping needs the button (POST).
"""
from __future__ import annotations

from django.http import Http404
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from apps.core import ratelimit
from apps.core.client_ip import client_ip

from . import plan_reminders


# ziora: public — opened from an email; the signed token is the key, and only the button stops them.
@require_http_methods(["GET", "POST"])
def stop_reminders(request, token):
    if not ratelimit.hit("plan-reminder-stop", client_ip(request) or "-", limit=30, window_seconds=3600):
        return render(request, "banda/auth/reminders_stop.html", {"limited": True}, status=429)
    organization = plan_reminders.organization_for_token(token)
    if organization is None:
        raise Http404("This link isn't valid.")
    stopped = False
    if request.method == "POST":
        plan_reminders.stop(organization, "unsubscribed",
                            actor=request.user if request.user.is_authenticated else None)
        stopped = True
    else:
        reminder = getattr(organization, "plan_reminder", None)
        stopped = bool(reminder and reminder.stopped_at)
    return render(request, "banda/auth/reminders_stop.html", {"stopped": stopped, "business": organization.name})
