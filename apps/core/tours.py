"""First-visit guided tours and one-off "What's new" tips (static/banda/tour.js).

A tour opens by itself on the dashboard the first time someone gets there: clients once their
business has a plan, staff by role. Each step points at an element with a matching
`data-tour` (menu links use their page name). Steps whose element isn't on the page show in
the middle instead, so a menu item a role can't see never breaks the tour. Finishing, skipping
or "Not now" records the key on the user (User.tours_seen), so it shows once on any device.
"Show me around again" in the user menu replays it with ?tour=1.

To announce a change, add an entry to WHATS_NEW with a new key: people who have already had
their tour see it once on the dashboard.
"""
from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest
from django.urls import reverse
from django.views.decorators.http import require_POST

TOURS = {
    "client": {
        "welcome": ("Your plan is active. Here's a quick look around.", "6 short tips, under a minute."),
        "steps": [
            ("task-submit", "Send your first request", ("Tell us what you need here. If your plan covers it, work "
             "starts straight away. If not, we'll send you a quote first.")),
            ("task-list", "Track every request", ("See where each request is, who's on it and when it's due. "
             "We'll also email you when something needs you.")),
            ("waiting", "When we need you", ("Anything waiting for your answer, approval or payment shows here, "
             "so nothing gets stuck.")),
            ("files-home", "Your finished work", ("Every finished file lands here, checked by a reviewer before "
             "it reaches you.")),
            ("plan-home", "Your plan", "See how many tasks you have left this month and when your plan renews."),
            ("help", "Questions? We're here", "Message the team any time about a request or a payment."),
        ],
    },
    "operations": {
        "welcome": ("Welcome to the team.", "4 short tips, under a minute."),
        "steps": [
            ("staff-queue", "Your queue", ("New requests arrive here. Start now when the plan covers it, or begin "
             "triage and scoping.")),
            ("", "The Next step box", "Every request page tells you what to do next and whose turn it is."),
            ("staff-workload", "Assign specialists", ("When a request is ready, pick a specialist. They're "
             "notified straight away.")),
            ("staff-needs-information", "Waiting on clients", ("Requests where we've asked the client something. "
             "You're alerted when they answer.")),
        ],
    },
    "specialist": {
        "welcome": ("Welcome to the team.", "3 short tips, under a minute."),
        "steps": [
            ("staff-my-cases", "Your cases", "Only the requests assigned to you. Accept one to start work."),
            ("", "What to do next", ("Each case tells you the next step: upload your work, then submit it "
             "for review.")),
            ("staff-deliverables", "Upload your work", ("Upload each version here. A reviewer checks it before "
             "the client sees it.")),
        ],
    },
    "reviewer": {
        "welcome": ("Welcome to the team.", "2 short tips, under a minute."),
        "steps": [
            ("staff-reviews", "Work to check", "Finished work waits here. You can't review your own work."),
            ("", "Approve or send back", "Approve it for release, or send it back with clear notes on what to fix."),
        ],
    },
    "super": {
        "welcome": ("Welcome to the team.", "4 short tips, under a minute."),
        "steps": [
            ("staff-pipeline", "Pipeline", ("Every open request on one board: which stage it's in, who's assigned "
             "and who acts next.")),
            ("staff-team", "Team", ("Invite staff and set their roles. Adding an Admin needs a second Admin's "
             "approval.")),
            ("staff-audit", "Audit Log", "Every important action, who did it and when."),
            ("", "The Next step box", "Every request page tells staff what to do next and whose turn it is."),
        ],
    },
}
TOUR_VERSION = 1

# (key, tour roles it's for, step). Shown once, only to people who have already had their tour.
WHATS_NEW: list[tuple[str, tuple[str, ...], tuple[str, str, str]]] = []

DASHBOARDS = {"client-overview", "staff-dashboard"}


def role_for(user) -> str:
    if user.is_superuser:
        return "super"
    if user.staff_role:
        return user.staff_role if user.staff_role in TOURS else ""
    return "client"


def tour_key(role: str) -> str:
    return f"{role}-{TOUR_VERSION}"


def _payload(request, key, steps, welcome=None) -> dict:
    from django.middleware.csrf import get_token

    return {
        "csrf": get_token(request),
        "key": key,
        "welcome": {"title": welcome[0], "body": welcome[1]} if welcome else None,
        "steps": [{"target": t, "title": title, "body": body} for t, title, body in steps],
        "seenUrl": reverse("tour-seen"),
    }


def for_request(request) -> dict | None:
    """The tour or tip to show on this page, if any."""
    user = getattr(request, "user", None)
    match = getattr(request, "resolver_match", None)
    if not (user and user.is_authenticated and match and match.url_name in DASHBOARDS):
        return None
    if (match.url_name == "staff-dashboard") != bool(user.staff_role or user.is_superuser):
        return None
    role = role_for(user)
    if not role:
        return None
    seen = set(user.tours_seen or [])
    key = tour_key(role)
    if request.GET.get("tour") == "1" or key not in seen:
        return _payload(request, key, TOURS[role]["steps"], TOURS[role]["welcome"])
    for new_key, roles, step in WHATS_NEW:
        if role in roles and new_key not in seen:
            return _payload(request, new_key, [step])
    return None


def context(request) -> dict:
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and role_for(user)):
        return {}
    home = "staff-dashboard" if (user.staff_role or user.is_superuser) else "client-overview"
    return {"tour": for_request(request), "tour_replay_url": reverse(home) + "?tour=1"}


def _known(key: str) -> bool:
    return key in {tour_key(r) for r in TOURS} or key in {k for k, _, _ in WHATS_NEW}


@login_required
@require_POST
def seen(request):
    """Remember that this person has had a tour or tip (finished, skipped or "Not now")."""
    key = request.POST.get("key", "")
    if not _known(key):
        return HttpResponseBadRequest("Unknown tour.")
    user = request.user
    if key not in (user.tours_seen or []):
        user.tours_seen = [*(user.tours_seen or []), key]
        user.save(update_fields=["tours_seen"])
    return HttpResponse(status=204)
