"""Each staff dashboard card opens the queue showing exactly the requests it counts."""
from __future__ import annotations

import pytest
from django.urls import reverse

from apps.tasks.models import Task, TaskStatus

from .conftest import login_client

pytestmark = pytest.mark.django_db

CARDS = ["new", "triage", "scoping", "delivery", "client"]


def _make(make_task, organization, owner, status, title):
    task = make_task(organization, owner, title=title)
    Task.objects.filter(pk=task.pk).update(status=status)  # placed straight into the state under test
    return task


def test_every_card_opens_what_it_counts(make_task, organization, owner, ops_user):
    _make(make_task, organization, owner, TaskStatus.NEEDS_INFORMATION, "Waiting on the client")
    _make(make_task, organization, owner, TaskStatus.TRIAGE, "Being triaged")
    _make(make_task, organization, owner, TaskStatus.ASSIGNED, "Just assigned")
    _make(make_task, organization, owner, TaskStatus.REVISION_REQUESTED, "Client wants changes")
    staff = login_client(ops_user)
    dashboard = staff.get(reverse("staff-dashboard")).content.decode()
    for card in CARDS:
        link = f"{reverse('staff-queue')}?status=group:{card}"
        assert link in dashboard
        shown = len(staff.get(link).context["tasks"])
        counted = staff.get(reverse("staff-dashboard")).context["counts"][
            "awaiting_client" if card == "client" else card]
        assert shown == counted, card


def test_the_triage_card_includes_requests_waiting_on_the_client(make_task, organization, owner, ops_user):
    _make(make_task, organization, owner, TaskStatus.NEEDS_INFORMATION, "Waiting on the client")
    page = login_client(ops_user).get(reverse("staff-queue"), {"status": "group:triage"}).content.decode()
    assert "Waiting on the client" in page
    assert 'value="group:triage" selected' in page


def test_an_unknown_filter_shows_all_open_requests(make_task, organization, owner, ops_user):
    _make(make_task, organization, owner, TaskStatus.TRIAGE, "Being triaged")
    page = login_client(ops_user).get(reverse("staff-queue"), {"status": "group:nope"}).content.decode()
    assert "Being triaged" in page
