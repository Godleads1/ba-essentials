"""Staff audit log with date and action filters."""

from __future__ import annotations

from django.db.models import Q
from django.shortcuts import render
from django.views.decorators.http import require_GET

from apps.accounts.decorators import staff_permission_required
from apps.accounts.permissions import (
    AUDIT_VIEW,
)
from apps.audit.models import AuditEvent

from . import staff_access


def _parse_day(raw):
    from datetime import date

    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


@staff_permission_required(AUDIT_VIEW)
@require_GET
def audit_log(request):
    events = AuditEvent.objects.select_related("actor", "organization")
    action = (request.GET.get("action") or "").strip()
    result = (request.GET.get("result") or "").strip()
    query = (request.GET.get("q") or "").strip()
    if action:
        events = events.filter(action=action)
    if result in AuditEvent.Result.values:
        events = events.filter(result=result)
    else:
        result = ""
    start, end = _parse_day(request.GET.get("from")), _parse_day(request.GET.get("to"))
    if start:
        events = events.filter(created_at__date__gte=start)
    if end:
        events = events.filter(created_at__date__lte=end)
    if query:
        events = events.filter(
            Q(resource_id__icontains=query)
            | Q(reason__icontains=query)
            | Q(actor__email__icontains=query)
            | Q(organization__name__icontains=query)
        )
    actions = AuditEvent.objects.values_list("action", flat=True).distinct().order_by("action")
    events = list(events[:200])
    staff_access.log_list(request, "audit_log", count=len(events), searched=bool(query))
    return render(
        request,
        "banda/staff/audit.html",
        {
            "events": events,
            "actions": actions,
            "result_choices": AuditEvent.Result.choices,
            "selected_action": action,
            "selected_result": result,
            "query": query,
            "date_from": start.isoformat() if start else "",
            "date_to": end.isoformat() if end else "",
        },
    )
