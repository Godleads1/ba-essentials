"""When a client answers a "needs information" question, the staff who need to know are told."""
from __future__ import annotations

import pytest
from django.urls import reverse

from apps.communications.models import Notification
from apps.core.models import OutboxEvent
from apps.tasks import services as task_services
from apps.tasks.models import Assignment, AssignmentStatus, TaskStatus
from apps.tasks.transitions import Action, transition

from .conftest import login_client, make_user

pytestmark = pytest.mark.django_db

ANSWER = "Our address is 2 Oloke Road, Lagos."


def _ask(task, asker):
    task = transition(task=task, action=Action.TRIAGE, actor=asker)
    return task_services.request_information(task, asker, "What is your registered address?")


def _answer(client, task):
    OutboxEvent.objects.all().delete()  # only the alerts sent for the answer
    Notification.objects.all().delete()
    client.post(reverse("task-provide-information", args=[task.pk]), {"information": ANSWER})
    task.refresh_from_db()
    return task


def _emails():
    return {e.payload["to"][0]: e.payload for e in OutboxEvent.objects.filter(topic=OutboxEvent.Topic.EMAIL)}


def test_the_asker_operations_and_the_specialist_are_told(client, owner, submitted_task, ops_user, specialist):
    asker = make_user("admin.asker@example.test", staff_role="admin", mfa=True, is_staff=True, full_name="Ada Admin")
    task = _ask(submitted_task, asker)
    Assignment.objects.create(task=task, specialist=specialist, assigned_by=ops_user, status=AssignmentStatus.ACTIVE)
    task = _answer(client, task)
    assert task.status == TaskStatus.TRIAGE and ANSWER in task.client_information

    org = task.organization.name
    assert Notification.objects.get(user=asker, task=task).title == f"{org} answered your question on {task.reference}"
    assert Notification.objects.get(user=ops_user, task=task).title == f"{org} answered the question on {task.reference}"
    assert Notification.objects.filter(user=specialist, task=task).exists()
    assert not Notification.objects.filter(user=owner).exists()  # not the client who answered

    emails = _emails()
    assert set(emails) == {asker.email, ops_user.email, specialist.email}
    for email in emails.values():
        assert f"/staff/tasks/{task.pk}/" in email["body"] and task.reference in email["body"]
        assert ANSWER not in email["body"] and "Oloke" not in email["subject"]  # the answer stays in banda


def test_the_bell_shows_it_to_the_asker(client, submitted_task, ops_user):
    task = _ask(submitted_task, ops_user)
    _answer(client, task)
    note = Notification.objects.get(user=ops_user, task=task)
    assert note.read_at is None  # unread: the red dot is on
    page = login_client(ops_user).get(reverse("notifications")).content.decode()
    assert f"answered your question on {task.reference}" in page


def test_each_person_is_told_once_even_with_several_roles(client, submitted_task, ops_user):
    task = _ask(submitted_task, ops_user)  # the asker is also the only Operations person
    _answer(client, task)
    assert Notification.objects.filter(user=ops_user, task=task).count() == 1
    assert list(_emails()) == [ops_user.email]


def test_with_no_operations_role_administrators_are_told(client, submitted_task, ops_user):
    from apps.accounts.models import User

    asker = ops_user
    task = _ask(submitted_task, asker)
    User.objects.filter(pk=ops_user.pk).update(is_active=False)  # nobody active in Operations, and the asker left
    admin = make_user("admin.only@example.test", staff_role="admin", mfa=True, is_staff=True)
    _answer(client, task)
    assert Notification.objects.filter(user=admin, task=task).exists()
    assert not Notification.objects.filter(user=ops_user).exists()
