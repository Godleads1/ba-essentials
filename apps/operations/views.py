from __future__ import annotations

from django.contrib import messages
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.decorators import staff_required
from apps.accounts.models import StaffRole, User
from apps.accounts.permissions import (
    FEES_APPROVE,
    FEES_PREPARE,
    FEES_SETTLE,
    QUOTE_SEND,
    REVIEW_DECIDE,
    TASK_SCOPE,
    has_perm,
)
from apps.billing import fees
from apps.billing.models import FeeRequest, Invoice
from apps.billing.plan_rules import outside_plan_region
from apps.communications import services as communications
from apps.core.countries import choices as country_choices
from apps.core.countries import name_for as country_name
from apps.core.exceptions import DomainError
from apps.core.views import handle_domain_error
from apps.organizations import services as organization_services
from apps.organizations.models import AccountFlag
from apps.quotes.forms import QuoteForm
from apps.reviews.models import DeliverableVersionStatus
from apps.tasks import services
from apps.tasks.access import can_view_task, can_view_task_money, tasks_for
from apps.tasks.models import (
    OPEN_STATUSES,
    AssignmentStatus,
    Task,
    TaskStatus,
    TaskStatusEvent,
)
from apps.tasks.transitions import Action, available_actions

from . import staff_access
from .forms import AssignForm, WorkLogForm
from .views_clients import _current_plan_rank

ACTIVE_GROUPS = {
    "new": [TaskStatus.SUBMITTED],
    "triage": [TaskStatus.TRIAGE, TaskStatus.NEEDS_INFORMATION],
    "scoping": [
        TaskStatus.SCOPING,
        TaskStatus.AWAITING_CLIENT_APPROVAL,
        TaskStatus.AWAITING_PAYMENT,
    ],
    "delivery": [
        TaskStatus.READY_FOR_ASSIGNMENT,
        TaskStatus.ASSIGNED,
        TaskStatus.IN_PROGRESS,
        TaskStatus.INTERNAL_REVIEW,
        TaskStatus.REWORK_REQUIRED,
        TaskStatus.APPROVED_FOR_RELEASE,
    ],
    "client": [TaskStatus.DELIVERED, TaskStatus.REVISION_REQUESTED],
}
# The dashboard cards open the queue filtered to exactly what they count (status=group:<name>).
GROUP_LABELS = {
    "new": "New: submitted, awaiting triage",
    "triage": "Triage or waiting on client",
    "scoping": "Scoping: quotes and payment",
    "delivery": "Delivery: assigned, in progress or review",
    "client": "With client: delivered or revision requested",
}


def _task(request, task_id) -> Task:
    task = (
        Task.objects.filter(pk=task_id)
        .select_related(
            "organization",
            "created_by",
            "service_version__definition",
            "service_version__definition__category",
        )
        .first()
    )
    if task is None or not can_view_task(request.user, task):
        raise Http404("Task not found")
    return task


# Roles that only work on the public website: the task dashboard is always empty for them.
WEBSITE_ONLY_ROLES = frozenset({StaffRole.WEBSITE_EDITOR, StaffRole.WEBSITE_PUBLISHER})


@staff_required
@require_GET
def dashboard(request):
    if request.user.staff_role in WEBSITE_ONLY_ROLES and not request.user.is_superuser:
        return redirect("staff-website-pages")
    visible = tasks_for(request.user)
    counts = visible.aggregate(
        new=Count("id", filter=Q(status__in=ACTIVE_GROUPS["new"])),
        triage=Count("id", filter=Q(status__in=ACTIVE_GROUPS["triage"])),
        scoping=Count("id", filter=Q(status__in=ACTIVE_GROUPS["scoping"])),
        delivery=Count("id", filter=Q(status__in=ACTIVE_GROUPS["delivery"])),
        awaiting_client=Count("id", filter=Q(status__in=ACTIVE_GROUPS["client"])),
        open=Count("id", filter=Q(status__in=OPEN_STATUSES)),
    )
    events = (
        TaskStatusEvent.objects.filter(task__in=visible)
        .select_related("task", "actor")
        .order_by("-created_at")[:12]
    )
    staff_access.log_list(request, "dashboard", count=len(events))
    return render(
        request,
        "banda/staff/dashboard.html",
        {"counts": counts, "events": events, "groups": ACTIVE_GROUPS},
    )


@staff_required
@require_GET
def pipeline(request):
    """Super admins only: every open request on one board, by stage, with who acts next.
    `?partial=1` returns just the board, which the page fetches every 30 seconds."""
    if not request.user.is_superuser:
        messages.error(request, "Only super admins can see the pipeline.")
        return redirect("staff-dashboard")
    from . import pipeline as pipeline_board

    data = pipeline_board.board()
    if request.GET.get("partial") == "1":
        response = render(request, "banda/staff/_pipeline_board.html", data)
        response["Cache-Control"] = "no-store"
        return response
    staff_access.log_list(
        request, "pipeline", count=data["shown"]
    )  # once per visit, not per refresh
    return render(request, "banda/staff/pipeline.html", data)


@staff_required
@require_GET
def queue(request):
    tasks = tasks_for(request.user).select_related("organization", "service_version__definition")
    status = request.GET.get("status", "")
    group = status.removeprefix("group:") if status.startswith("group:") else ""
    if group in ACTIVE_GROUPS:
        tasks = tasks.filter(status__in=ACTIVE_GROUPS[group])
    elif status in TaskStatus.values:
        tasks = tasks.filter(status=status)
    else:
        status = ""
        tasks = tasks.filter(status__in=OPEN_STATUSES)
    query = (request.GET.get("q") or "").strip()
    if query:
        tasks = tasks.filter(
            Q(reference__icontains=query)
            | Q(title__icontains=query)
            | Q(organization__name__icontains=query)
        )
    if request.GET.get("mine") == "1":
        tasks = tasks.filter(
            assignments__specialist=request.user,
            assignments__status=AssignmentStatus.ACTIVE,
        )
    rows = list(
        with_plan_priority(tasks.distinct()).order_by("-plan_priority", "-created_at")[:200]
    )
    staff_access.log_list(request, "queue", count=len(rows), searched=bool(query))
    return render(
        request,
        "banda/staff/queue.html",
        {
            "tasks": rows,
            "statuses": TaskStatus.choices,
            "groups": [(f"group:{key}", label) for key, label in GROUP_LABELS.items()],
            "selected_status": status,
            "query": query,
            "mine": request.GET.get("mine") == "1",
        },
    )


def with_plan_priority(tasks):
    """Annotate each request with its business's current plan rank (Dedicated 3, Growth 2,
    Starter 1, none 0), so the queue lists higher plans first (Growth and Dedicated promise
    priority; delivery times themselves don't change by plan)."""
    return tasks.annotate(plan_priority=_current_plan_rank("organization__"))


def _is_paused(organization):
    from apps.billing.plan_rules import is_paused

    return is_paused(organization)


@staff_required
@require_GET
def task_detail(request, task_id):
    task = (
        Task.objects.filter(pk=task_id)
        .select_related("organization", "created_by", "service_version__definition")
        .first()
    )
    if (
        task is not None
        and not can_view_task(request.user, task)
        and can_view_task_money(request.user, task)
    ):
        return _task_money(request, task)
    task = _task(request, task_id)
    staff_access.log_task_opened(request, task, view="full")
    from apps.communications.services import mark_read_for

    mark_read_for(request.user, task=task)  # opening the request clears its notifications
    actions = available_actions(task, request.user)
    assignment = task.active_assignment
    deliverable = getattr(task, "deliverable", None)
    versions = (
        deliverable.versions.select_related("file", "submitted_by", "reviewed_by").all()
        if deliverable is not None
        else []
    )
    quote = getattr(task, "quote", None)
    quote_versions = quote.versions.all() if quote is not None else []
    invoice = (
        Invoice.objects.filter(task=task, fee_request__isnull=True).order_by("-issued_at").first()
    )
    fee_requests = list(
        FeeRequest.objects.filter(task=task)
        .select_related("invoice", "prepared_by", "approved_by")
        .prefetch_related("lines__evidence", "lines__receipt")
    )
    pending_versions = [v for v in versions if v.status == DeliverableVersionStatus.PENDING_REVIEW]
    approved_version = next(
        (v for v in versions if v.status == DeliverableVersionStatus.APPROVED), None
    )
    can_quote = has_perm(request.user, QUOTE_SEND) and task.status == TaskStatus.SCOPING
    can_review = has_perm(request.user, REVIEW_DECIDE) and bool(pending_versions)
    from apps.tasks import fast_track

    from . import next_step

    fast_track_reason = fast_track.why_not(task) if task.status in fast_track.START_STATUSES else ""
    return render(
        request,
        "banda/staff/task_detail.html",
        {
            "task": task,
            "events": task.status_events.select_related("actor")[:50],
            "attachments": task.attachments.select_related("file").all(),
            "actions": actions,
            "fast_track_reason": fast_track_reason,
            "can_fast_track": Action.FAST_TRACK.value in actions,
            "can_move_to_scoping": (
                Action.MOVE_TO_SCOPING.value in actions and fast_track.was_fast_tracked(task)
            ),
            "next_step": next_step.for_task(task, actions, fast_track_reason),
            "assignment": assignment,
            "work_logs": assignment.work_logs.select_related("author")[:20] if assignment else [],
            "deliverable_versions": versions,
            "pending_versions": pending_versions,
            "approved_version": approved_version,
            "quote_versions": quote_versions,
            "quote_form": QuoteForm(),
            "assign_form": AssignForm(),
            "work_form": WorkLogForm(),
            "invoice": invoice,
            "thread": communications.task_thread(task, request.user),
            "specialists": User.objects.filter(
                staff_role=StaffRole.SPECIALIST, is_active=True
            ).order_by("full_name"),
            "Action": Action,
            "can_quote": can_quote,
            "service_paused": _is_paused(task.organization),
            "can_review": can_review,
            "can_release": Action.RELEASE.value in actions,
            "work_country_name": country_name(task.work_country),
            "outside_plan_region": outside_plan_region(task),
            "can_confirm_country": has_perm(request.user, TASK_SCOPE)
            and task.status == TaskStatus.SCOPING,
            "country_fixed": bool(task.service_version.definition.work_country),
            "country_choices": country_choices(),
            "account_flags": AccountFlag.objects.filter(
                organization=task.organization, resolved_at__isnull=True
            ),
            "can_resolve_flags": has_perm(request.user, QUOTE_SEND),
            "fee_requests": fee_requests,
            "fees_open": fees.has_open_fees(task),
            "can_prepare_fees": has_perm(request.user, FEES_PREPARE)
            and task.status in fees.FEE_STATUSES,
            "can_approve_fees": has_perm(request.user, FEES_APPROVE),
            "can_settle_fees": has_perm(request.user, FEES_SETTLE),
            "is_active_specialist": bool(
                assignment and assignment.specialist_id == request.user.pk
            ),
        },
    )


def _task_money(request, task):
    """Finance: the request's invoices and third-party fees, without its contents."""
    staff_access.log_task_opened(request, task, view="money")
    fee_requests = list(
        FeeRequest.objects.filter(task=task)
        .select_related("invoice", "prepared_by", "approved_by")
        .prefetch_related("lines__evidence", "lines__receipt")
    )
    return render(
        request,
        "banda/staff/task_money.html",
        {
            "task": task,
            "invoices": Invoice.objects.filter(task=task).order_by("-issued_at"),
            "fee_requests": fee_requests,
            "fees_open": fees.has_open_fees(task),
            "can_prepare_fees": False,
            "can_approve_fees": has_perm(request.user, FEES_APPROVE),
            "can_settle_fees": has_perm(request.user, FEES_SETTLE),
        },
    )


def _run(request, task_id, func):
    task = _task(request, task_id)
    try:
        func(task)
    except DomainError as exc:
        # Back to this request with the reason shown (the name alone can't be reversed).
        return handle_domain_error(
            request, exc, redirect_to=reverse("staff-task-detail", args=[task.pk])
        )
    return redirect("staff-task-detail", task_id=task.pk)


@staff_required
@require_POST
def triage(request, task_id):
    from apps.tasks import transitions

    def action(task):
        transitions.transition(task=task, action=Action.TRIAGE, actor=request.user)
        messages.success(request, "Request moved into triage.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def fast_track_start(request, task_id):
    from apps.tasks import fast_track

    def action(task):
        fast_track.start(task, request.user)
        messages.success(
            request, "Started: covered by the client's plan. Assign a specialist next."
        )

    return _run(request, task_id, action)


@staff_required
@require_POST
def fast_track_undo(request, task_id):
    from apps.tasks import fast_track

    def action(task):
        fast_track.move_to_scoping(task, request.user)
        messages.success(request, "Moved to scoping. The plan allowance was given back.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def request_information(request, task_id):
    def action(task):
        services.request_information(task, request.user, request.POST.get("question", ""))
        messages.info(request, "The client has been asked for more information.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def begin_scoping(request, task_id):
    def action(task):
        services.begin_scoping(task, request.user)
        messages.success(request, "Scoping started.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def assign(request, task_id):
    def action(task):
        specialist_id = request.POST.get("specialist", "")
        specialist = User.objects.filter(
            pk=specialist_id, staff_role=StaffRole.SPECIALIST, is_active=True
        ).first()
        if specialist is None:
            from apps.core.exceptions import ValidationFailure

            raise ValidationFailure("Choose an active specialist.")
        services.assign_task(task, request.user, specialist, note=request.POST.get("note", ""))
        messages.success(request, f"Assigned to {specialist.full_name or specialist.email}.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def accept_assignment(request, task_id):
    def action(task):
        services.accept_assignment(task, request.user)
        messages.success(request, "Assignment accepted. Work can begin.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def add_work_log(request, task_id):
    def action(task):
        minutes = request.POST.get("minutes") or None
        services.add_work_log(
            task,
            request.user,
            request.POST.get("note", ""),
            minutes=int(minutes) if minutes else None,
        )
        messages.success(request, "Work log added.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def submit_deliverable(request, task_id):
    def action(task):
        uploaded = request.FILES.get("file")
        if uploaded is None:
            from apps.core.exceptions import ValidationFailure

            raise ValidationFailure("Choose the deliverable file to submit.")
        version = services.submit_deliverable(
            task, request.user, uploaded, notes=request.POST.get("notes", "")
        )
        messages.success(request, f"Draft v{version.version_number} sent for review.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def resume_work(request, task_id):
    def action(task):
        services.resume_work(task, request.user)
        messages.success(request, "Work resumed on the rework.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def start_revision(request, task_id):
    def action(task):
        services.start_revision(task, request.user)
        messages.success(request, "Revision started.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def hold(request, task_id):
    def action(task):
        services.hold_task(task, request.user, request.POST.get("reason", ""))
        messages.info(request, "Request placed on hold.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def resume(request, task_id):
    def action(task):
        services.resume_task(task, request.user, request.POST.get("reason", ""))
        messages.success(request, "Request resumed.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def cancel(request, task_id):
    def action(task):
        services.cancel_by_staff(task, request.user, request.POST.get("reason", ""))
        messages.info(request, "Request cancelled.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def confirm_work_country(request, task_id):
    def action(task):
        services.confirm_work_country(
            task, request.user, request.POST.get("country", ""), request.POST.get("reason", "")
        )
        messages.success(request, "Work country confirmed.")

    return _run(request, task_id, action)


@staff_required
@require_POST
def resolve_account_flag(request, flag_id):
    flag = AccountFlag.objects.filter(pk=flag_id).select_related("organization").first()
    import uuid

    try:
        task_id = uuid.UUID(request.POST.get("task", ""))
    except ValueError:
        task_id = None
    back = redirect("staff-task-detail", task_id=task_id) if task_id else redirect("staff-clients")
    if flag is None:
        raise Http404("Flag not found")
    try:
        organization_services.resolve_flag(flag, request.user, request.POST.get("resolution", ""))
    except DomainError as exc:
        messages.error(request, exc.message)
        return back
    messages.success(request, "Flag resolved.")
    return back
