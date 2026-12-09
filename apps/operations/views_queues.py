"""Staff work queues: needs information, scoping, assignments, deliverables and my cases."""

from __future__ import annotations

from django.db.models import Count, Q, Sum
from django.shortcuts import render
from django.views.decorators.http import require_GET

from apps.accounts.decorators import staff_permission_required, staff_required
from apps.accounts.models import StaffRole, User
from apps.accounts.permissions import (
    FILES_VIEW_ALL,
    TASK_ASSIGN,
    TASK_SCOPE,
    TASK_TRIAGE,
)
from apps.reviews.models import DeliverableVersion
from apps.tasks.access import tasks_for
from apps.tasks.models import (
    OPEN_STATUSES,
    Assignment,
    AssignmentStatus,
    TaskStatus,
)

from . import staff_access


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
