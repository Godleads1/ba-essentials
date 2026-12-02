"""Contact details in chat: staff messages are held, client asks are flagged, super admins see every chat."""
from __future__ import annotations

import pytest
from django.urls import reverse

from apps.audit.models import AuditEvent
from apps.communications import screening
from apps.communications import services as communications
from apps.communications.models import Notification, ReviewStatus, TaskMessage
from apps.core.exceptions import PermissionFailure, ValidationFailure
from apps.tasks.models import Assignment, AssignmentStatus

from .conftest import login_client, make_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def assigned(submitted_task, specialist, ops_user):
    Assignment.objects.create(task=submitted_task, specialist=specialist, assigned_by=ops_user,
                              status=AssignmentStatus.ACTIVE)
    return submitted_task


@pytest.fixture
def super_admin(db):
    return make_user("super@example.test", staff_role="admin", mfa=True, is_staff=True, is_superuser=True)


# ---------- what counts as contact details ----------

@pytest.mark.parametrize("text", [
    "Call me on 0803 123 4567", "+234 803 123 4567", "2348031234567", "+44 7700 900123",
    "write to ada@gmail.com", "find me on WhatsApp", "wa.me/2348031234567", "t.me/ada",
    "linkedin.com/in/ada", "we can do this off the platform", "my number is below",
])
def test_staff_contact_details_are_found(text):
    assert screening.contact_details(text)


@pytest.mark.parametrize("text", [
    "The fee is ₦250,000.00", "Your TIN is 12345678-0001", "RC 1234567, BN 74100773",
    "Account 0123456789 at GTBank", "NIN 70012345678", "Due 02/12/2026", "See TSK-10234",
    "Write to support@bandaessentials.com", "Please upload the signed lease", "Phone the CAC office",
])
def test_ordinary_work_messages_pass(text):
    assert screening.contact_details(text) == []


@pytest.mark.parametrize("text, asks", [
    ("What's your number?", True), ("Can I call you?", True), ("Send me your WhatsApp", True),
    ("Can we work outside banda", True), ("Thanks, that's perfect", False), ("Please call the bank", False),
])
def test_client_asks_for_contact(text, asks):
    assert bool(screening.asks_for_contact(text)) is asks


# ---------- staff messages are held ----------

def test_a_staff_message_with_a_number_is_held_and_the_client_never_sees_it(client, owner, assigned, specialist,
                                                                            ops_user):
    response = login_client(specialist).post(reverse("staff-task-message-post", args=[assigned.pk]),
                                             {"body": "Call me on 0803 123 4567 to finish this"}, follow=True)
    assert "wasn&#x27;t sent yet" in response.content.decode() or "wasn't sent yet" in response.content.decode()
    message = TaskMessage.objects.get(body__startswith="Call me")
    assert message.review_status == ReviewStatus.HELD and message.is_internal
    assert message.review_reason == "a phone number and an offer to talk directly"
    assert "0803 123 4567" not in client.get(reverse("task-detail", args=[assigned.pk])).content.decode()
    assert not Notification.objects.filter(user=owner, task=assigned).exists()
    assert Notification.objects.filter(user=ops_user, title__startswith="Message held for review").exists()
    assert AuditEvent.objects.filter(action="message.held", resource_id=str(message.pk)).exists()


def test_approving_sends_it_and_tells_the_client(client, owner, assigned, specialist, ops_user):
    message = communications.post_task_message(task=assigned, author=specialist,
                                               body="Use the CAC helpline on 0700 123 4567")
    login_client(ops_user).post(reverse("staff-message-review"),
                                {"kind": "task", "message_id": message.pk, "action": "release"})
    message.refresh_from_db()
    assert message.review_status == ReviewStatus.RELEASED and not message.is_internal
    assert message.reviewed_by == ops_user
    assert "0700 123 4567" in client.get(reverse("task-detail", args=[assigned.pk])).content.decode()
    assert Notification.objects.filter(user=owner, task=assigned, title__startswith="New message").exists()
    assert AuditEvent.objects.filter(action="message.released", actor=ops_user).exists()


def test_rejecting_keeps_it_from_the_client_and_tells_the_author(client, assigned, specialist, ops_user):
    message = communications.post_task_message(task=assigned, author=specialist, body="DM me on instagram.com/ada")
    login_client(ops_user).post(reverse("staff-message-review"),
                                {"kind": "task", "message_id": message.pk, "action": "reject", "note": "Personal"})
    message.refresh_from_db()
    assert message.review_status == ReviewStatus.REJECTED and message.is_internal
    assert "instagram" not in client.get(reverse("task-detail", args=[assigned.pk])).content.decode()
    assert Notification.objects.filter(user=specialist, title__contains="wasn't sent").exists()
    event = AuditEvent.objects.get(action="message.rejected")
    assert event.metadata["note"] == "Personal"


def test_nobody_reviews_their_own_message_and_specialists_cant_review(assigned, ops_user, specialist):
    own = communications.post_task_message(task=assigned, author=ops_user, body="My WhatsApp is open")
    with pytest.raises(PermissionFailure):
        communications.release_message(own, ops_user)
    other = communications.post_task_message(task=assigned, author=specialist, body="wa.me/2348031234567")
    with pytest.raises(PermissionFailure):
        communications.release_message(other, specialist)
    assert login_client(specialist).get(reverse("staff-message-review")).status_code == 302
    communications.release_message(other, ops_user)
    with pytest.raises(ValidationFailure):
        communications.reject_message(other, ops_user)  # already decided


def test_internal_notes_are_never_held(assigned, specialist):
    note = communications.post_task_message(task=assigned, author=specialist, body="Client's number is 08031234567",
                                            internal=True)
    assert note.review_status == "" and note.is_internal


def test_a_held_support_reply_doesnt_count_as_the_first_reply_until_sent(organization, owner, ops_user, super_admin):
    ticket = communications.create_ticket(organization=organization, author=owner,
                                          subject="Question about my invoice", body="Hi")
    reply = communications.post_ticket_message(ticket=ticket, author=ops_user, body="Email me at ops@gmail.com")
    ticket.refresh_from_db()
    assert reply.review_status == ReviewStatus.HELD and ticket.first_reply_at is None
    communications.release_message(reply, super_admin)
    ticket.refresh_from_db()
    assert ticket.first_reply_at is not None and ticket.status == "pending"


# ---------- clients asking for direct contact ----------

def test_a_client_asking_for_a_number_is_delivered_and_flagged(client, assigned, specialist, ops_user):
    client.post(reverse("task-message-post", args=[assigned.pk]), {"body": "What's your number? Easier to call"})
    message = TaskMessage.objects.get(body__startswith="What's your number")
    assert message.review_status == ReviewStatus.FLAGGED and not message.is_internal
    assert Notification.objects.filter(user=specialist, task=assigned, title__startswith="Client replied").exists()
    page = login_client(ops_user).get(reverse("staff-message-review") + "?show=flagged").content.decode()
    assert "What&#x27;s your number?" in page or "What's your number?" in page
    login_client(ops_user).post(reverse("staff-message-review"),
                                {"kind": "task", "message_id": message.pk, "action": "checked", "show": "flagged"})
    message.refresh_from_db()
    assert message.review_status == ReviewStatus.CHECKED


# ---------- super admins read every chat ----------

def test_super_admins_see_every_chat_and_others_dont(assigned, specialist, super_admin, ops_user, organization,
                                                    owner):
    communications.post_task_message(task=assigned, author=specialist, body="wa.me/2348031234567")
    communications.create_ticket(organization=organization, author=owner, subject="Billing question", body="Hi")
    page = login_client(super_admin).get(reverse("staff-chats")).content.decode()
    assert assigned.reference in page and "Billing question" in page and "1 held" in page
    assert AuditEvent.objects.filter(action="staff.list_viewed", resource_id="all_chats").exists()
    searched = login_client(super_admin).get(reverse("staff-chats"), {"q": "Billing"}).content.decode()
    assert "Billing question" in searched and assigned.reference not in searched
    assert login_client(ops_user).get(reverse("staff-chats")).status_code == 302
    assert "All Chats" not in login_client(ops_user).get(reverse("staff-dashboard")).content.decode()
    assert "All Chats" in login_client(super_admin).get(reverse("staff-dashboard")).content.decode()
