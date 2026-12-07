"""The super-admin Pipeline board: who can see it, which column each request is in, who is
assigned, who acts next, and when a card counts as stuck."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.operations import pipeline
from apps.tasks.models import Assignment, Task, TaskStatus, TaskStatusEvent

from .conftest import login_client, make_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def super_admin(db):
    return make_user("super@example.test", staff_role="admin", mfa=True, is_staff=True, is_superuser=True)


def _put(task, status, *, days_ago=0.0, actor=None, action="test"):
    Task.objects.filter(pk=task.pk).update(status=status)
    event = TaskStatusEvent.objects.create(task=task, from_status=TaskStatus.SUBMITTED, to_status=status,
                                           action=action, actor=actor)
    TaskStatusEvent.objects.filter(pk=event.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
    task.refresh_from_db()
    return task


def _card(data, reference):
    for column in data["lanes"]:
        for card in column["cards"]:
            if card.task.reference == reference:
                return column["lane"].key, card
    return None, None


def test_only_super_admins_can_open_it(client, super_admin, ops_user, specialist):
    url = reverse("staff-pipeline")
    assert login_client(super_admin).get(url).status_code == 200
    for user in (ops_user, specialist):
        response = login_client(user).get(url)
        assert response.status_code == 302 and response.url == reverse("staff-dashboard")
        assert login_client(user).get(url, {"partial": "1"}).status_code == 302
    assert client.get(url).status_code == 302  # signed out


def test_menu_shows_pipeline_to_super_admins_only(super_admin, ops_user):
    assert reverse("staff-pipeline") in login_client(super_admin).get(reverse("staff-dashboard")).content.decode()
    assert reverse("staff-pipeline") not in login_client(ops_user).get(reverse("staff-dashboard")).content.decode()


def test_every_open_status_has_one_column():
    from apps.tasks.models import OPEN_STATUSES

    for status in [*OPEN_STATUSES, TaskStatus.ON_HOLD]:
        assert status in pipeline.LANE_FOR_STATUS, status
    assert TaskStatus.COMPLETED not in pipeline.LANE_FOR_STATUS


def test_cards_show_assigned_specialist_and_who_acts_next(make_task, organization, owner, specialist, ops_user):
    specialist.full_name = "Ngozi Sani"
    specialist.save(update_fields=["full_name"])
    working = _put(make_task(organization, owner, title="Lease draft"), TaskStatus.IN_PROGRESS)
    Assignment.objects.create(task=working, specialist=specialist, assigned_by=ops_user)
    review = _put(make_task(organization, owner, title="Handbook"), TaskStatus.INTERNAL_REVIEW)
    Assignment.objects.create(task=review, specialist=specialist, assigned_by=ops_user)
    waiting = _put(make_task(organization, owner, title="Returns"), TaskStatus.NEEDS_INFORMATION)
    ready = _put(make_task(organization, owner, title="Deck"), TaskStatus.READY_FOR_ASSIGNMENT)

    data = pipeline.board()
    lane, card = _card(data, working.reference)
    assert lane == "work" and card.assigned == "Ngozi Sani" and card.next_person == "Ngozi Sani"
    lane, card = _card(data, review.reference)
    assert lane == "review" and card.assigned == "Ngozi Sani" and card.next_who == "Reviewer"
    lane, card = _card(data, waiting.reference)
    assert lane == "client" and card.client_acts and card.assigned == ""
    lane, card = _card(data, ready.reference)
    assert lane == "ready" and card.next_who == "Operations"
    assert data["stats"]["client"] == 1 and data["specialists"] == ["Ngozi Sani"]


def test_account_manager_is_named_for_operations_steps(make_task, organization, owner, ops_user):
    ops_user.full_name = "Ola Okafor"
    ops_user.save(update_fields=["full_name"])
    organization.account_manager = ops_user
    organization.save(update_fields=["account_manager"])
    ready = _put(make_task(organization, owner), TaskStatus.READY_FOR_ASSIGNMENT)
    _, card = _card(pipeline.board(), ready.reference)
    assert card.next_person == "Ola Okafor" and card.next_who == "Operations"


def test_stuck_and_late_cards_are_flagged(make_task, organization, owner):
    stuck = _put(make_task(organization, owner), TaskStatus.TRIAGE, days_ago=3)
    fresh = _put(make_task(organization, owner), TaskStatus.TRIAGE, days_ago=0.1)
    Task.objects.filter(pk=fresh.pk).update(due_date=timezone.localdate() - timedelta(days=2))
    data = pipeline.board()
    assert _card(data, stuck.reference)[1].stuck
    card = _card(data, fresh.reference)[1]
    assert not card.stuck and card.late_days == 2
    assert data["stats"]["attention"] == 2


def test_finished_requests_leave_the_board_but_show_in_recent_moves(make_task, organization, owner):
    done = _put(make_task(organization, owner, title="Old job"), TaskStatus.COMPLETED)
    data = pipeline.board()
    assert _card(data, done.reference) == (None, None)
    assert any(m["reference"] == done.reference and m["to"] == "Completed" for m in data["recent"])


def test_page_lists_cards_and_journey_and_logs_one_visit(make_task, organization, owner, super_admin):
    task = _put(make_task(organization, owner, title="Partnership <MOU>"), TaskStatus.SCOPING)
    staff = login_client(super_admin)
    before = AuditEvent.objects.filter(action="staff.list_viewed", resource_id="pipeline").count()
    page = staff.get(reverse("staff-pipeline")).content.decode()
    assert task.reference in page and f'id="pl-j-{task.reference}"' in page
    assert "Partnership &lt;MOU&gt;" in page and "<MOU>" not in page
    assert "banda/pipeline.js" in page
    partial = staff.get(reverse("staff-pipeline"), {"partial": "1"})
    assert partial["Cache-Control"] == "no-store" and task.reference in partial.content.decode()
    assert "<html" not in partial.content.decode()
    after = AuditEvent.objects.filter(action="staff.list_viewed", resource_id="pipeline").count()
    assert after == before + 1  # the 30-second refreshes are not logged
