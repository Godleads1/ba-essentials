"""Editing your own chat message for 10 minutes, and notifications clearing when opened."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.communications import services as communications
from apps.communications.models import MessageRevision, Notification, ReviewStatus, TaskMessage
from apps.core.exceptions import PermissionFailure, ValidationFailure
from apps.tasks.models import Assignment, AssignmentStatus

from .conftest import login_client, make_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def assigned(submitted_task, specialist, ops_user):
    Assignment.objects.create(task=submitted_task, specialist=specialist, assigned_by=ops_user,
                              status=AssignmentStatus.ACTIVE)
    return submitted_task


def _age(message, minutes):
    type(message).objects.filter(pk=message.pk).update(created_at=timezone.now() - timedelta(minutes=minutes))
    message.refresh_from_db()
    return message


# ---------- editing ----------

def test_a_client_can_fix_their_message_and_the_old_wording_is_kept(client, owner, assigned):
    message = communications.post_task_message(task=assigned, author=owner, body="Plese see teh lease")
    page = client.get(reverse("task-detail", args=[assigned.pk])).content.decode()
    assert "You can edit until" in page
    client.post(reverse("message-edit", args=["task", message.pk]),
                {"body": "Please see the lease", "next": f"/app/tasks/{assigned.pk}/"})
    message.refresh_from_db()
    assert message.body == "Please see the lease" and message.edited_at is not None
    assert MessageRevision.objects.get(task_message=message).previous_body == "Plese see teh lease"
    assert AuditEvent.objects.filter(action="message.edited", resource_id=str(message.pk)).exists()
    page = client.get(reverse("task-detail", args=[assigned.pk])).content.decode()
    assert "Edited" in page and "Plese see teh lease" not in page


def test_after_ten_minutes_the_message_can_no_longer_be_edited(client, owner, assigned):
    message = _age(communications.post_task_message(task=assigned, author=owner, body="Original words"), 11)
    assert "You can edit until" not in client.get(reverse("task-detail", args=[assigned.pk])).content.decode()
    with pytest.raises(ValidationFailure):
        communications.edit_message(message, owner, "Changed words")
    client.post(reverse("message-edit", args=["task", message.pk]), {"body": "Changed words"})
    message.refresh_from_db()
    assert message.body == "Original words"


def test_nobody_edits_someone_elses_message(assigned, owner, specialist, ops_user):
    message = communications.post_task_message(task=assigned, author=owner, body="From the client")
    with pytest.raises(PermissionFailure):
        communications.edit_message(message, specialist, "Changed by staff")
    response = login_client(ops_user).post(reverse("staff-message-edit", args=["task", message.pk]),
                                           {"body": "Changed by ops"})
    assert response.status_code == 404
    message.refresh_from_db()
    assert message.body == "From the client"


def test_a_staff_edit_that_adds_contact_details_is_held_again(client, assigned, specialist, ops_user):
    message = communications.post_task_message(task=assigned, author=specialist, body="Draft is ready for review.")
    login_client(specialist).post(reverse("staff-message-edit", args=["task", message.pk]),
                                  {"body": "Draft is ready. Call me on 0803 123 4567"})
    message.refresh_from_db()
    assert message.review_status == ReviewStatus.HELD and message.is_internal
    assert "0803 123 4567" not in client.get(reverse("task-detail", args=[assigned.pk])).content.decode()
    assert Notification.objects.filter(user=ops_user, title__startswith="Message held for review").exists()
    with pytest.raises(ValidationFailure):
        communications.edit_message(message, specialist, "Draft is ready.")  # held: no more edits


def test_a_client_edit_asking_for_contact_is_flagged(assigned, owner):
    message = communications.post_task_message(task=assigned, author=owner, body="Thanks for the update")
    communications.edit_message(message, owner, "Thanks. What's your number?")
    message.refresh_from_db()
    assert message.review_status == ReviewStatus.FLAGGED and not message.is_internal


def test_no_edits_in_a_closed_support_conversation(organization, owner):
    ticket = communications.create_ticket(organization=organization, author=owner, subject="Invoice question",
                                          body="Hello there team")
    message = ticket.messages.get()
    communications.close_ticket_by_client(ticket, owner)
    message.refresh_from_db()
    with pytest.raises(ValidationFailure):
        communications.edit_message(message, owner, "Changed")


def test_super_admins_see_earlier_versions_and_other_staff_dont(assigned, owner, ops_user):
    message = communications.post_task_message(task=assigned, author=owner, body="First wording here")
    communications.edit_message(message, owner, "Second wording here")
    sup = make_user("super@example.test", staff_role="admin", mfa=True, is_staff=True, is_superuser=True)
    url = reverse("staff-task-detail", args=[assigned.pk])
    assert "First wording here" in login_client(sup).get(url).content.decode()
    assert "First wording here" not in login_client(ops_user).get(url).content.decode()


def test_nobody_is_notified_of_an_edit(assigned, owner, specialist):
    message = communications.post_task_message(task=assigned, author=owner, body="First wording here")
    before = Notification.objects.count()
    communications.edit_message(message, owner, "Second wording here")
    assert Notification.objects.count() == before
    assert TaskMessage.objects.count() == 1


# ---------- notifications clear when their page is opened ----------

def test_opening_the_request_clears_its_notifications(client, owner, assigned, specialist):
    communications.post_task_message(task=assigned, author=specialist, body="Here is an update for you.")
    other = Notification.objects.create(user=owner, kind="billing", title="Invoice INV-1 issued")
    assert communications.unread_count(owner) == 2
    client.get(reverse("task-detail", args=[assigned.pk]))
    assert communications.unread_count(owner) == 1  # the billing one stays until Billing is opened
    client.get(reverse("billing-home"))
    other.refresh_from_db()
    assert communications.unread_count(owner) == 0 and other.read_at is not None


def test_the_conversation_shown_on_the_messages_page_is_read(client, owner, assigned, specialist):
    communications.post_task_message(task=assigned, author=specialist, body="Here is an update for you.")
    client.get(reverse("messages-home"))  # the only conversation opens beside the list
    assert communications.unread_count(owner) == 0


def test_seeing_the_notifications_page_turns_the_bell_off_but_marks_them_new(client, owner):
    for n in range(3):
        Notification.objects.create(user=owner, kind="billing", title=f"Invoice INV-{n} issued")
    page = client.get(reverse("notifications")).content.decode()
    assert page.count(">New<") == 3
    assert communications.unread_count(owner) == 0
    assert ">New<" not in client.get(reverse("notifications")).content.decode()


def test_staff_notifications_page_turns_the_bell_off(assigned, owner, specialist):
    communications.post_task_message(task=assigned, author=owner, body="Client question here")
    login_client(specialist).get(reverse("notifications"))
    assert communications.unread_count(specialist) == 0


def test_staff_notifications_clear_when_they_open_the_request(assigned, owner, specialist):
    communications.post_task_message(task=assigned, author=owner, body="Client question here")
    assert communications.unread_count(specialist) == 1
    login_client(specialist).get(reverse("staff-task-detail", args=[assigned.pk]))
    assert communications.unread_count(specialist) == 0


def test_opening_a_support_ticket_clears_its_notifications(client, organization, owner, ops_user):
    ticket = communications.create_ticket(organization=organization, author=owner, subject="Billing question",
                                          body="Hello there team")
    communications.post_ticket_message(ticket=ticket, author=ops_user, body="We are looking into it.")
    assert communications.unread_count(owner) == 1
    client.get(reverse("support-detail", args=[ticket.pk]))
    assert communications.unread_count(owner) == 0
