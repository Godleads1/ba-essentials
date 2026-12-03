"""'Needs information' reaches the client in the app, by email, text and WhatsApp."""
from __future__ import annotations

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.communications.models import Notification
from apps.core.models import OutboxEvent
from apps.organizations.models import Membership, MembershipRole
from apps.tasks import services as task_services
from apps.tasks.transitions import Action, transition

from .conftest import make_user

pytestmark = pytest.mark.django_db

QUESTION = "Please share the signed lease agreement (all pages)."


def _ask(task, ops_user):
    task = transition(task=task, action=Action.TRIAGE, actor=ops_user)
    return task_services.request_information(task, ops_user, QUESTION)


def _with_phone(user, number="+2348031234567"):
    user.phone = number
    user.phone_verified_at = timezone.now()
    user.save(update_fields=["phone", "phone_verified_at"])
    return user


def _outbox(topic):
    return [e.payload for e in OutboxEvent.objects.filter(topic=topic)]


def _send_outbox():
    call_command("process_outbox", stdout=open("/dev/null", "w"))  # noqa: SIM115


def test_the_client_is_told_in_the_app_and_by_email_even_with_update_emails_off(submitted_task, owner, ops_user):
    owner.updates_by_email = False
    owner.save(update_fields=["updates_by_email"])
    task = _ask(submitted_task, ops_user)
    assert Notification.objects.get(user=owner, task=task).title == f"We need more information on {task.reference}"
    emails = _outbox(OutboxEvent.Topic.EMAIL)
    assert len(emails) == 1 and emails[0]["to"] == [owner.email]
    assert f"/app/tasks/{task.pk}/" in emails[0]["body"] and QUESTION not in emails[0]["body"]


def test_a_confirmed_nigerian_phone_gets_a_text_through_the_outbox(submitted_task, owner, ops_user, fake_termii):
    _with_phone(owner)
    task = _ask(submitted_task, ops_user)
    texts = _outbox(OutboxEvent.Topic.TEXT)
    assert len(texts) == 1 and texts[0]["to"] == "+2348031234567" and texts[0]["channel"] == "sms"
    assert texts[0]["text"].startswith(f"B&A Essentials: we need more information on your request {task.reference}")
    assert texts[0]["text"].endswith(f"/app/tasks/{task.pk}/")
    assert QUESTION not in texts[0]["text"] and len(texts[0]["text"]) <= 200
    _send_outbox()
    sent = [p for p in fake_termii.sent if p["channel"] == "dnd"]
    assert sent and sent[0]["to"] == "2348031234567" and sent[0]["from"] == "BandA"


@override_settings(TERMII_WHATSAPP_FROM="banda-device", TERMII_WHATSAPP_NOTICE_CHANNEL="whatsapp")
def test_whatsapp_goes_too_once_a_template_is_set_up(submitted_task, owner, ops_user, fake_termii):
    _with_phone(owner)
    _ask(submitted_task, ops_user)
    assert sorted(t["channel"] for t in _outbox(OutboxEvent.Topic.TEXT)) == ["sms", "whatsapp"]
    _send_outbox()
    assert {p["channel"] for p in fake_termii.sent} == {"dnd", "whatsapp"}


def test_no_whatsapp_without_a_template_and_no_texts_when_paused_or_unset(submitted_task, owner, ops_user, settings):
    _with_phone(owner)
    settings.TERMII_WHATSAPP_FROM = "banda-device"  # sign-in codes only; no notice template
    settings.TEXT_MESSAGES_PAUSED = True
    _ask(submitted_task, ops_user)
    assert _outbox(OutboxEvent.Topic.TEXT) == []
    assert len(_outbox(OutboxEvent.Topic.EMAIL)) == 1  # email still goes


def test_no_text_to_unconfirmed_or_foreign_numbers(submitted_task, owner, organization, ops_user):
    owner.phone = "+2348031234567"
    owner.save(update_fields=["phone"])  # not confirmed
    colleague = _with_phone(make_user("co.owner@example.test"), "+447700900123")
    Membership.objects.create(organization=organization, user=colleague, role=MembershipRole.OWNER)
    _ask(submitted_task, ops_user)
    assert _outbox(OutboxEvent.Topic.TEXT) == []
    assert sorted(e["to"][0] for e in _outbox(OutboxEvent.Topic.EMAIL)) == sorted([owner.email, colleague.email])


def test_staff_are_not_sent_client_alerts(submitted_task, ops_user, owner):
    _ask(submitted_task, ops_user)
    assert not Notification.objects.filter(user=ops_user, title__startswith="We need more").exists()
