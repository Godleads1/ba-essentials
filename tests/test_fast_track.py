"""Fast track: plan-covered work starts with one click, without Triage, Scoping or a quote.
Anything the plan doesn't cover still goes through Scoping and a quote."""
from __future__ import annotations

import pytest
from django.urls import reverse

from apps.audit.models import AuditEvent
from apps.billing.models import UsageLedger
from apps.communications.models import Notification
from apps.tasks import fast_track
from apps.tasks.models import Task, TaskStatus

from .conftest import login_client

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def plan_work(service_version):
    """The test service is plan work: not "Scoped first" in the catalogue."""
    service_version.requires_quote = False
    service_version.save(update_fields=["requires_quote"])


def _page(user, task):
    return login_client(user).get(reverse("staff-task-detail", args=[task.pk])).content.decode()


def _start(user, task):
    login_client(user).post(reverse("staff-task-fast-track", args=[task.pk]))
    task.refresh_from_db()
    return task


def test_covered_work_starts_with_one_click(subscription, submitted_task, ops_user, owner):
    page = _page(ops_user, submitted_task)
    assert "Start now: covered by plan" in page and "Covered by the client&#x27;s plan" in page
    task = _start(ops_user, submitted_task)
    assert task.status == TaskStatus.READY_FOR_ASSIGNMENT
    assert task.revision_allowance_remaining == task.service_version.revision_allowance
    assert UsageLedger.objects.filter(task=task).values_list("units", flat=True)[0] == 1
    event = task.status_events.first()
    assert event.action == "fast_track" and event.actor == ops_user and "covered by plan" in event.reason
    assert AuditEvent.objects.filter(action="task.fast_tracked", resource_id=str(task.pk)).exists()
    note = Notification.objects.get(user=owner, task=task)
    assert note.title.startswith(f"Work has started on {task.reference}: it uses 1 task from your plan")
    assert "Assign a specialist below." in _page(ops_user, task)  # the next step


def test_it_also_works_from_triage(subscription, submitted_task, ops_user):
    from apps.tasks.transitions import Action, transition

    task = transition(task=submitted_task, action=Action.TRIAGE, actor=ops_user)
    assert _start(ops_user, task).status == TaskStatus.READY_FOR_ASSIGNMENT


def test_without_a_plan_it_goes_through_scoping(submitted_task, ops_user):
    reason = fast_track.why_not(submitted_task)
    assert reason == "This client has no active plan: send a quote."
    page = _page(ops_user, submitted_task)
    assert "Start now isn&rsquo;t available: This client has no active plan" in page or \
        "Start now isn’t available: This client has no active plan" in page
    assert "Start now: covered by plan</button>" not in page and "Start triage" in page
    assert _start(ops_user, submitted_task).status == TaskStatus.SUBMITTED  # refused
    assert not UsageLedger.objects.filter(task=submitted_task).exists()


def test_not_enough_allowance_left_goes_through_scoping(subscription, submitted_task, ops_user):
    version = submitted_task.service_version
    version.weight = 3  # the plan has 2 tasks a month
    version.save(update_fields=["weight"])
    submitted_task.refresh_from_db()
    assert fast_track.why_not(submitted_task) == "Not enough tasks left: 2 left, this uses 3. Send a quote instead."
    assert _start(ops_user, submitted_task).status == TaskStatus.SUBMITTED


def test_always_quoted_services_go_through_scoping(subscription, submitted_task, ops_user):
    version = submitted_task.service_version
    version.requires_quote = True
    version.save(update_fields=["requires_quote"])
    submitted_task.refresh_from_db()
    assert "always quoted" in fast_track.why_not(submitted_task)
    assert _start(ops_user, submitted_task).status == TaskStatus.SUBMITTED


def test_only_triage_roles_can_start_it(subscription, submitted_task, specialist, reviewer, finance):
    for person in (specialist, reviewer, finance):
        assert _start(person, submitted_task).status == TaskStatus.SUBMITTED
    assert not UsageLedger.objects.filter(task=submitted_task).exists()


def test_move_to_scoping_undoes_it_before_assignment(subscription, submitted_task, ops_user, owner):
    task = _start(ops_user, submitted_task)
    assert "Move to scoping" in _page(ops_user, task)
    login_client(ops_user).post(reverse("staff-task-move-to-scoping", args=[task.pk]))
    task.refresh_from_db()
    assert task.status == TaskStatus.SCOPING
    assert not UsageLedger.objects.filter(task=task).exists()  # allowance given back
    assert Notification.objects.filter(user=owner, title__startswith="We're confirming the scope").exists()


def test_move_to_scoping_is_only_for_fast_tracked_requests(subscription, submitted_task, ops_user):
    Task.objects.filter(pk=submitted_task.pk).update(status=TaskStatus.READY_FOR_ASSIGNMENT)  # as if quoted
    submitted_task.refresh_from_db()
    assert "Move to scoping" not in _page(ops_user, submitted_task)
    login_client(ops_user).post(reverse("staff-task-move-to-scoping", args=[submitted_task.pk]))
    submitted_task.refresh_from_db()
    assert submitted_task.status == TaskStatus.READY_FOR_ASSIGNMENT


def test_the_next_step_box_says_who_does_what(subscription, submitted_task, ops_user, specialist):
    page = _page(ops_user, submitted_task)
    assert "Next step" in page and "Covered by the client&#x27;s plan. Press Start now" in page
    assert "You can do this" in page
    Task.objects.filter(pk=submitted_task.pk).update(status=TaskStatus.INTERNAL_REVIEW)
    submitted_task.refresh_from_db()
    page = _page(ops_user, submitted_task)
    assert "A Reviewer who didn&#x27;t do the work approves it or sends it back." in page
    assert ">Reviewer<" in page  # Operations can't do this step, so it names who does


def test_a_refused_staff_action_shows_why_instead_of_an_error_page(submitted_task, ops_user):
    response = login_client(ops_user).post(reverse("staff-task-fast-track", args=[submitted_task.pk]), follow=True)
    assert response.status_code == 200
    assert "This client has no active plan: send a quote." in response.content.decode()
