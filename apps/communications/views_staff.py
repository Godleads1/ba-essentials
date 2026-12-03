from __future__ import annotations

import uuid

from django.contrib import messages
from django.db.models import Case, Count, F, IntegerField, Max, Q, Value, When
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.accounts.decorators import staff_permission_required, staff_required
from apps.accounts.models import StaffRole, User
from apps.accounts.permissions import MESSAGES_REVIEW, SUPPORT_HANDLE
from apps.core import ratelimit
from apps.core.exceptions import DomainError, ValidationFailure
from apps.core.views import handle_domain_error
from apps.operations import staff_access
from apps.tasks.access import can_view_task
from apps.tasks.models import Task

from . import services
from .models import SupportTicket, SupportTicketStatus


def _held_notice(message) -> str:
    return (f"Your message wasn't sent yet: it contains {message.review_reason}. "
            "Operations will check it before the client sees it. Keep contact with clients inside banda.")


@staff_permission_required(SUPPORT_HANDLE)
@require_GET
def support_queue(request):
    tickets = SupportTicket.objects.select_related(
        "organization", "created_by", "assigned_to"
    )
    status = request.GET.get("status", "")
    if status in SupportTicketStatus.values:
        tickets = tickets.filter(status=status)
    elif status != "all":
        tickets = tickets.filter(
            status__in=[SupportTicketStatus.OPEN, SupportTicketStatus.PENDING]
        )
    if request.GET.get("mine") == "1":
        tickets = tickets.filter(assigned_to=request.user)

    counts = SupportTicket.objects.aggregate(
        open=Count("id", filter=Q(status=SupportTicketStatus.OPEN)),
        pending=Count("id", filter=Q(status=SupportTicketStatus.PENDING)),
        resolved=Count("id", filter=Q(status=SupportTicketStatus.RESOLVED)),
        closed=Count("id", filter=Q(status=SupportTicketStatus.CLOSED)),
        unassigned=Count(
            "id",
            filter=Q(
                status__in=[SupportTicketStatus.OPEN, SupportTicketStatus.PENDING],
                assigned_to__isnull=True,
            ),
        ),
        overdue=Count("id", filter=Q(
            status__in=[SupportTicketStatus.OPEN, SupportTicketStatus.PENDING],
            first_reply_at__isnull=True, reply_due_at__lt=timezone.now(),
        )),
    )
    # Waiting for a first reply comes first, earliest due first (higher plans have shorter
    # targets, so they rise on their own), then the higher plan.
    awaiting_first_reply = Case(
        When(first_reply_at__isnull=True, status=SupportTicketStatus.OPEN, then=Value(0)),
        default=Value(1), output_field=IntegerField(),
    )
    rows = list(tickets.order_by(
        awaiting_first_reply, F("reply_due_at").asc(nulls_last=True), "-plan_rank", "-last_message_at",
    )[:200])
    staff_access.log_list(request, "support", count=len(rows))
    return render(
        request,
        "banda/staff/support.html",
        {
            "tickets": rows,
            "counts": counts,
            "statuses": SupportTicketStatus.choices,
            "selected_status": status,
            "mine": request.GET.get("mine") == "1",
        },
    )


@staff_permission_required(SUPPORT_HANDLE)
@require_http_methods(["GET", "POST"])
def support_detail(request, ticket_id):
    ticket = (
        SupportTicket.objects.select_related(
            "organization", "created_by", "assigned_to"
        )
        .filter(pk=ticket_id)
        .first()
    )
    if ticket is None:
        raise Http404("Ticket not found")

    if request.method == "GET":
        services.mark_read_for(request.user, ticket=ticket)
    if request.method == "POST":
        action = request.POST.get("action", "reply")
        try:
            if action == "reply":
                reply = services.post_ticket_message(
                    ticket=ticket,
                    author=request.user,
                    body=request.POST.get("body", ""),
                    internal=bool(request.POST.get("internal")),
                )
                if reply.review_status == "held":
                    messages.warning(request, _held_notice(reply))
                else:
                    messages.success(request, "Reply saved.")
            elif action == "assign":
                try:
                    assignee_id = uuid.UUID(str(request.POST.get("assignee") or ""))
                except (TypeError, ValueError):
                    raise ValidationFailure("Choose a support team member.")
                assignee = User.objects.filter(pk=assignee_id, is_active=True).first()
                if assignee is None:
                    raise ValidationFailure("Choose a support team member.")
                services.assign_ticket(ticket, request.user, assignee)
                messages.success(request, f"Assigned to {assignee.full_name or assignee.email}.")
            elif action == "status":
                services.set_ticket_status(
                    ticket, request.user, request.POST.get("status", "")
                )
                messages.success(request, "Ticket status updated.")
            else:
                raise ValidationFailure("Unknown ticket action.")
        except DomainError as exc:
            return handle_domain_error(
                request,
                exc,
                redirect_to=reverse("staff-support-detail", args=[ticket.pk]),
            )
        return redirect("staff-support-detail", ticket_id=ticket.pk)

    staff_access.log_list(request, "support_ticket", count=1, organization=ticket.organization)
    agents = User.objects.filter(
        staff_role__in=[StaffRole.SUPPORT, StaffRole.OPERATIONS, StaffRole.ADMIN],
        is_active=True,
    ).order_by("full_name")
    return render(
        request,
        "banda/staff/support_detail.html",
        {
            "ticket": ticket,
            "thread": services.ticket_thread(ticket, request.user),
            "agents": agents,
            "statuses": SupportTicketStatus.choices,
        },
    )


@staff_required
@require_POST
def post_task_message(request, task_id):
    task = Task.objects.filter(pk=task_id).first()
    if task is None or not can_view_task(request.user, task):
        raise Http404("Task not found")
    if not ratelimit.hit(
        "task-message", str(request.user.pk), limit=120, window_seconds=3600
    ):
        messages.error(request, "You are sending messages too quickly. Try again later.")
        return redirect("staff-task-detail", task_id=task.pk)
    try:
        message = services.post_task_message(
            task=task,
            author=request.user,
            body=request.POST.get("body", ""),
            internal=bool(request.POST.get("internal")),
        )
        if message.review_status == "held":
            messages.warning(request, _held_notice(message))
    except DomainError as exc:
        return handle_domain_error(
            request, exc, redirect_to=reverse("staff-task-detail", args=[task.pk])
        )
    return redirect("staff-task-detail", task_id=task.pk)


# ---------- contact details in chat: review, and the super admins' view of every chat ----------

@staff_permission_required(MESSAGES_REVIEW)
@require_http_methods(["GET", "POST"])
def message_review(request):
    """Staff messages held for containing contact details, and clients asking for direct contact."""
    if request.method == "POST":
        message = services.find_reviewable(request.POST.get("kind", ""), _uuid(request.POST.get("message_id")))
        if message is None:
            raise Http404("Message not found")
        action = request.POST.get("action", "")
        try:
            if action == "release":
                services.release_message(message, request.user)
                messages.success(request, "Approved. The message has been sent to the client.")
            elif action == "reject":
                services.reject_message(message, request.user, request.POST.get("note", ""))
                messages.success(request, "Not sent. The author has been told.")
            elif action == "checked":
                services.mark_flag_checked(message, request.user)
                messages.success(request, "Marked as checked.")
            else:
                raise ValidationFailure("Unknown action.")
        except DomainError as exc:
            return handle_domain_error(request, exc, redirect_to=reverse("staff-message-review"))
        return redirect(f"{reverse('staff-message-review')}?show={request.POST.get('show', 'held')}")

    show = "flagged" if request.GET.get("show") == "flagged" else "held"
    items = services.review_queue(held=show == "held")
    staff_access.log_list(request, "message_review", count=len(items))
    return render(request, "banda/staff/message_review.html", {
        "items": items, "show": show,
        "held_count": len(services.review_queue(held=True)) if show != "held" else len(items),
        "flagged_count": len(services.review_queue(held=False)) if show != "flagged" else len(items),
    })


def _uuid(value):
    try:
        return uuid.UUID(str(value or ""))
    except (TypeError, ValueError):
        return None


@staff_required
@require_GET
def all_chats(request):
    """Super admins only: every request conversation and support ticket, newest activity first."""
    if not request.user.is_superuser:
        messages.error(request, "Only super admins can read every chat.")
        return redirect("staff-dashboard")
    query = (request.GET.get("q") or "").strip()[:80]
    show = request.GET.get("show", "")
    tasks = (Task.objects.filter(messages__isnull=False).select_related("organization")
             .annotate(last_at=Max("messages__created_at"), total=Count("messages", distinct=True),
                       held=Count("messages", filter=Q(messages__review_status__in=["held", "rejected"]),
                                  distinct=True),
                       flagged=Count("messages", filter=Q(messages__review_status__in=["flagged", "checked"]),
                                     distinct=True)))
    tickets = (SupportTicket.objects.filter(messages__isnull=False).select_related("organization")
               .annotate(last_at=Max("messages__created_at"), total=Count("messages", distinct=True),
                         held=Count("messages", filter=Q(messages__review_status__in=["held", "rejected"]),
                                    distinct=True),
                         flagged=Count("messages", filter=Q(messages__review_status__in=["flagged", "checked"]),
                                       distinct=True)))
    if query:
        tasks = tasks.filter(Q(reference__icontains=query) | Q(organization__name__icontains=query)
                             | Q(title__icontains=query))
        tickets = tickets.filter(Q(reference__icontains=query) | Q(organization__name__icontains=query)
                                 | Q(subject__icontains=query))
    if show == "attention":
        tasks = tasks.filter(Q(held__gt=0) | Q(flagged__gt=0))
        tickets = tickets.filter(Q(held__gt=0) | Q(flagged__gt=0))
    rows = [{"kind": "Request", "reference": t.reference, "title": t.title, "business": t.organization.name,
             "last_at": t.last_at, "total": t.total, "held": t.held, "flagged": t.flagged,
             "url": reverse("staff-task-detail", args=[t.pk]) + "#messages"} for t in tasks.order_by("-last_at")[:200]]
    rows += [{"kind": "Support", "reference": s.reference, "title": s.subject, "business": s.organization.name,
              "last_at": s.last_at, "total": s.total, "held": s.held, "flagged": s.flagged,
              "url": reverse("staff-support-detail", args=[s.pk])} for s in tickets.order_by("-last_at")[:200]]
    rows.sort(key=lambda r: r["last_at"], reverse=True)
    staff_access.log_list(request, "all_chats", count=len(rows), searched=bool(query))
    return render(request, "banda/staff/all_chats.html", {"rows": rows[:200], "query": query, "show": show})


@staff_required
@require_POST
def message_edit(request, kind, message_id):
    """Staff correct their own message within 10 minutes of sending it."""
    from .views_client import _edit

    return _edit(request, kind, message_id, fallback=reverse("staff-dashboard"))
