from __future__ import annotations

from django.contrib import messages
from django.db.models import Count, Q, Sum
from django.http import Http404, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.decorators import staff_permission_required, staff_required
from apps.accounts.models import StaffRole, User
from apps.accounts.permissions import (
    AUDIT_VIEW,
    CLIENT_MANAGE,
    CLIENT_VIEW,
    FEES_APPROVE,
    FEES_PREPARE,
    FEES_SETTLE,
    FILES_VIEW_ALL,
    QUOTE_SEND,
    REVIEW_DECIDE,
    TASK_ASSIGN,
    TASK_SCOPE,
    TASK_TRIAGE,
    has_perm,
)
from apps.audit.models import AuditEvent
from apps.billing import fees
from apps.billing.models import FeeRequest, Invoice
from apps.billing.plan_rules import outside_plan_region
from apps.communications import services as communications
from apps.core.countries import choices as country_choices
from apps.core.countries import name_for as country_name
from apps.core.exceptions import DomainError
from apps.core.views import handle_domain_error
from apps.organizations import services as organization_services
from apps.organizations.models import AccountFlag, Organization
from apps.quotes.forms import QuoteForm
from apps.reviews.models import DeliverableVersion, DeliverableVersionStatus
from apps.tasks import services
from apps.tasks.access import can_view_task, can_view_task_money, tasks_for
from apps.tasks.models import (
    OPEN_STATUSES,
    Assignment,
    AssignmentStatus,
    Task,
    TaskStatus,
    TaskStatusEvent,
)
from apps.tasks.transitions import Action, available_actions

from . import staff_access
from .forms import AssignForm, WorkLogForm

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
    staff_access.log_list(request, "pipeline", count=data["shown"])  # once per visit, not per refresh
    return render(request, "banda/staff/pipeline.html", data)


@staff_required
@require_GET
def queue(request):
    tasks = tasks_for(request.user).select_related(
        "organization", "service_version__definition"
    )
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
    rows = list(with_plan_priority(tasks.distinct()).order_by("-plan_priority", "-created_at")[:200])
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
    if task is not None and not can_view_task(request.user, task) and can_view_task_money(request.user, task):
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
            "can_move_to_scoping": (Action.MOVE_TO_SCOPING.value in actions
                                    and fast_track.was_fast_tracked(task)),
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
            "can_confirm_country": has_perm(request.user, TASK_SCOPE) and task.status == TaskStatus.SCOPING,
            "country_fixed": bool(task.service_version.definition.work_country),
            "country_choices": country_choices(),
            "account_flags": AccountFlag.objects.filter(organization=task.organization, resolved_at__isnull=True),
            "can_resolve_flags": has_perm(request.user, QUOTE_SEND),
            "fee_requests": fee_requests,
            "fees_open": fees.has_open_fees(task),
            "can_prepare_fees": has_perm(request.user, FEES_PREPARE) and task.status in fees.FEE_STATUSES,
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
    return render(request, "banda/staff/task_money.html", {
        "task": task,
        "invoices": Invoice.objects.filter(task=task).order_by("-issued_at"),
        "fee_requests": fee_requests,
        "fees_open": fees.has_open_fees(task),
        "can_prepare_fees": False,
        "can_approve_fees": has_perm(request.user, FEES_APPROVE),
        "can_settle_fees": has_perm(request.user, FEES_SETTLE),
    })


def _run(request, task_id, func):
    task = _task(request, task_id)
    try:
        func(task)
    except DomainError as exc:
        # Back to this request with the reason shown (the name alone can't be reversed).
        return handle_domain_error(request, exc, redirect_to=reverse("staff-task-detail", args=[task.pk]))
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
        messages.success(request, "Started: covered by the client's plan. Assign a specialist next.")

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
        services.request_information(
            task, request.user, request.POST.get("question", "")
        )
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
        services.assign_task(
            task, request.user, specialist, note=request.POST.get("note", "")
        )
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


CLIENTS_PER_PAGE = 50
CLIENT_PLAN_FILTERS = {"none": "No current plan", "1": "Starter", "2": "Growth", "3": "Dedicated"}
CLIENT_SHOW_FILTERS = {"open": "Has open requests", "needs-manager": "Dedicated without a manager",
                       "pilot": "Founders Pilot"}
CLIENT_QUERY_KEYS = ("q", "plan", "show", "page")


def _current_plan_rank(prefix: str = ""):
    """The rank of a business's plan while it is paid or in grace (0 when none), as a query
    expression. `prefix` is the path to the organization, e.g. "organization__"."""
    from django.db.models import Case, F, IntegerField, Value, When
    from django.utils import timezone

    now = timezone.now()
    sub = f"{prefix}subscription__"
    return Case(
        When(**{f"{sub}status": "active", f"{sub}period_start__lte": now, f"{sub}grace_until__gte": now},
             then=F(f"{sub}plan__rank")),
        When(**{f"{sub}status": "active", f"{sub}period_start__lte": now, f"{sub}period_end__gte": now},
             then=F(f"{sub}plan__rank")),
        default=Value(0), output_field=IntegerField(),
    )


def _client_search(query: str) -> Q:
    """Business name, or a member's name, email or phone. A Nigerian number typed as 0803...
    also matches its stored +234803... form."""
    condition = (Q(name__icontains=query) | Q(memberships__user__full_name__icontains=query)
                 | Q(memberships__user__email__icontains=query))
    digits = "".join(ch for ch in query if ch.isdigit())
    if len(digits) >= 4:
        condition |= Q(memberships__user__phone__contains=digits)
        if digits.startswith("0") and len(digits) >= 5:
            condition |= Q(memberships__user__phone__contains="234" + digits[1:])
    return condition


def _clients_query_string(source) -> str:
    """Only the Clients page's own filters, so a redirect back can't be pointed anywhere else."""
    kept = QueryDict(mutable=True)
    for key in CLIENT_QUERY_KEYS:
        value = (source.get(key) or "").strip()[:100]
        if value:
            kept[key] = value
    return kept.urlencode()


@staff_permission_required(CLIENT_VIEW)
@require_GET
def clients(request):
    from django.core.paginator import Paginator

    from apps.billing import pilot
    from apps.organizations import account_manager

    query = (request.GET.get("q") or "").strip()[:100]
    plan = request.GET.get("plan", "")
    plan = plan if plan in CLIENT_PLAN_FILTERS else ""
    show = request.GET.get("show", "")
    show = show if show in CLIENT_SHOW_FILTERS else ""

    organizations = Organization.objects.annotate(
        plan_rank=_current_plan_rank(),
        task_total=Count("tasks", distinct=True),
        open_total=Count("tasks", filter=Q(tasks__status__in=OPEN_STATUSES), distinct=True),
    )
    if query:
        matching = Organization.objects.filter(_client_search(query)).values("pk")
        organizations = organizations.filter(pk__in=matching)
    if plan:
        organizations = organizations.filter(plan_rank=0 if plan == "none" else int(plan))
    if show == "open":
        organizations = organizations.filter(open_total__gt=0)
    elif show == "pilot":
        organizations = organizations.filter(founders_pilot_at__isnull=False)
    elif show == "needs-manager":
        organizations = organizations.filter(plan_rank__gte=account_manager.DEDICATED_RANK).filter(
            Q(account_manager__isnull=True) | Q(account_manager__is_active=False)
            | ~Q(account_manager__staff_role__in=account_manager.MANAGER_ROLES))
    organizations = organizations.select_related("subscription__plan", "account_manager").order_by("name", "pk")

    page = Paginator(organizations, CLIENTS_PER_PAGE).get_page(request.GET.get("page"))
    for organization in page.object_list:
        organization.current_plan = organization.subscription.plan if organization.plan_rank else None
        # The Dedicated plan promises a named account manager: flag any without one.
        organization.needs_manager = bool(
            organization.plan_rank >= account_manager.DEDICATED_RANK
            and account_manager.manager_for(organization) is None
        )
    # Super admins only: the people in each business, with their contact details.
    show_contacts = request.user.is_superuser
    if show_contacts:
        from apps.organizations.models import Membership

        people: dict = {}
        for membership in (Membership.objects.filter(organization__in=page.object_list)
                           .select_related("user").order_by("role", "user__full_name")):
            people.setdefault(membership.organization_id, []).append(membership)
        for organization in page.object_list:
            organization.people = people.get(organization.pk, [])
    filtered = bool(query or plan or show)
    staff_access.log_list(request, "clients", count=len(page.object_list), searched=filtered)
    if show_contacts:
        from apps.audit import services as audit_service

        audit_service.record(action="staff.client_contacts_viewed", actor=request.user, resource_type="list",
                             resource_id="clients", metadata={"businesses": len(page.object_list)})
    base = _clients_query_string({"q": query, "plan": plan, "show": show})
    return render(request, "banda/staff/clients.html", {
        "page": page,
        "organizations": page.object_list,
        "query": query,
        "plan": plan,
        "show": show,
        "plans": CLIENT_PLAN_FILTERS.items(),
        "shows": CLIENT_SHOW_FILTERS.items(),
        "filtered": filtered,
        "page_query": base + "&" if base else "",
        "return_query": _clients_query_string(request.GET),
        "can_manage": has_perm(request.user, CLIENT_MANAGE),
        "managers": list(account_manager.eligible_managers()) if has_perm(request.user, CLIENT_MANAGE) else [],
        "pilot": pilot.summary(),
        "show_contacts": show_contacts,
    })


def _back_to_clients(request):
    """Back to the Clients page with the search and filters the form was sent from."""
    query = _clients_query_string(QueryDict(request.POST.get("return_query", "")))
    url = reverse("staff-clients")
    return redirect(f"{url}?{query}" if query else url)


@staff_permission_required(CLIENT_MANAGE)
@require_POST
def set_account_manager(request, organization_id):
    from apps.organizations import account_manager

    organization = Organization.objects.filter(pk=organization_id).first()
    if organization is None:
        raise Http404("Client not found")
    raw = (request.POST.get("manager") or "").strip()
    manager = None
    if raw:
        manager = account_manager.eligible_managers().filter(pk=raw).first() if _is_uuid(raw) else None
        if manager is None:
            messages.error(request, "Choose an active Operations, Support or Admin team member.")
            return _back_to_clients(request)
    try:
        account_manager.set_account_manager(actor=request.user, organization=organization, manager=manager)
    except DomainError as exc:
        messages.error(request, exc.message)
        return _back_to_clients(request)
    if manager:
        messages.success(request, f"{manager.full_name or manager.email} is now the account manager for {organization.name}.")
    else:
        messages.success(request, f"{organization.name} no longer has an account manager.")
    return _back_to_clients(request)


def _is_uuid(value: str) -> bool:
    import uuid

    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


@staff_permission_required(TASK_TRIAGE)
@require_GET
def needs_information(request):
    tasks = (
        tasks_for(request.user)
        .filter(status=TaskStatus.NEEDS_INFORMATION)
        .select_related("organization", "service_version__definition")
        .order_by("updated_at")[:200]
    )
    staff_access.log_list(request, "needs_information", count=len(tasks))
    return render(request, "banda/staff/needs_information.html", {"tasks": tasks})


@staff_permission_required(TASK_SCOPE)
@require_GET
def scoping_queue(request):
    tasks = (
        tasks_for(request.user)
        .filter(
            status__in=[
                TaskStatus.SCOPING,
                TaskStatus.AWAITING_CLIENT_APPROVAL,
                TaskStatus.AWAITING_PAYMENT,
            ]
        )
        .select_related("organization", "service_version__definition")
        .prefetch_related("quote__versions")
        .order_by("updated_at")[:200]
    )
    rows = []
    for task in tasks:
        quote = getattr(task, "quote", None)
        rows.append(
            {
                "task": task,
                "version": quote.versions.first() if quote is not None else None,
            }
        )
    staff_access.log_list(request, "scoping", count=len(rows))
    return render(request, "banda/staff/scoping.html", {"rows": rows})


@staff_permission_required(TASK_ASSIGN)
@require_GET
def workload(request):
    visible = tasks_for(request.user)
    specialists = (
        User.objects.filter(staff_role=StaffRole.SPECIALIST, is_active=True)
        .annotate(
            active_cases=Count(
                "assignments",
                filter=Q(
                    assignments__status=AssignmentStatus.ACTIVE,
                    assignments__task__status__in=OPEN_STATUSES,
                ),
                distinct=True,
            ),
            logged_minutes=Sum(
                "assignments__work_logs__minutes",
                filter=Q(assignments__status=AssignmentStatus.ACTIVE),
            ),
        )
        .order_by("full_name", "email")
    )
    assignments = (
        Assignment.objects.filter(
            status=AssignmentStatus.ACTIVE,
            task__in=visible,
            task__status__in=OPEN_STATUSES,
        )
        .select_related("specialist", "task", "task__organization")
        .order_by("specialist_id", "task__due_date")
    )
    cases_by_specialist: dict = {}
    for assignment in assignments:
        cases_by_specialist.setdefault(assignment.specialist_id, []).append(assignment.task)
    roster = [
        {"specialist": specialist, "cases": cases_by_specialist.get(specialist.pk, [])}
        for specialist in specialists
    ]
    ready = (
        visible.filter(status=TaskStatus.READY_FOR_ASSIGNMENT)
        .select_related("organization", "service_version__definition")
        .order_by("due_date")[:50]
    )
    staff_access.log_list(request, "workload", count=len(ready))
    return render(
        request,
        "banda/staff/workload.html",
        {"roster": roster, "ready": ready},
    )


@staff_permission_required(FILES_VIEW_ALL)
@require_GET
def deliverables_queue(request):
    tasks = list(
        tasks_for(request.user)
        .filter(
            status__in=[
                TaskStatus.INTERNAL_REVIEW,
                TaskStatus.REWORK_REQUIRED,
                TaskStatus.APPROVED_FOR_RELEASE,
            ]
        )
        .select_related("organization", "service_version__definition", "deliverable")
        .order_by("-updated_at")[:200]
    )
    latest: dict = {}
    counts: dict = {}
    versions = (
        DeliverableVersion.objects.filter(deliverable__task__in=tasks)
        .select_related("file", "submitted_by")
        .order_by("deliverable_id", "-version_number")
    )
    for version in versions:
        counts[version.deliverable_id] = counts.get(version.deliverable_id, 0) + 1
        latest.setdefault(version.deliverable_id, version)
    rows = []
    for task in tasks:
        deliverable = getattr(task, "deliverable", None)
        deliverable_id = deliverable.pk if deliverable is not None else None
        rows.append(
            {
                "task": task,
                "version": latest.get(deliverable_id),
                "version_count": counts.get(deliverable_id, 0),
            }
        )
    staff_access.log_list(request, "deliverables", count=len(rows))
    return render(request, "banda/staff/deliverables.html", {"rows": rows})


@staff_required
@require_GET
def my_cases(request):
    assignments = (
        Assignment.objects.filter(specialist=request.user, status=AssignmentStatus.ACTIVE)
        .select_related("task", "task__organization", "task__service_version__definition")
        .annotate(logged_minutes=Sum("work_logs__minutes"))
        .order_by("task__due_date")
    )
    completed = (
        Assignment.objects.filter(specialist=request.user, status=AssignmentStatus.COMPLETED)
        .select_related("task", "task__organization")
        .order_by("-completed_at")[:20]
    )
    staff_access.log_list(request, "my_cases", count=len(assignments))
    return render(
        request,
        "banda/staff/my_cases.html",
        {"assignments": assignments, "completed": completed},
    )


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
    actions = (
        AuditEvent.objects.values_list("action", flat=True).distinct().order_by("action")
    )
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
