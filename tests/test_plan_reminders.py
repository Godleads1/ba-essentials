"""'Finish signing up' reminders: who gets them, when, how many, and how they stop."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.management import call_command
from django.test import Client, override_settings
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.billing import plan_reminders
from apps.billing.models import PlanReminder
from apps.core.models import OutboxEvent
from apps.organizations.models import Organization

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("owner")]


@pytest.fixture(autouse=True)
def plan_required(settings):
    settings.PLAN_REQUIRED = True


def _age(organization, days):
    Organization.objects.filter(pk=organization.pk).update(created_at=timezone.now() - timedelta(days=days))
    organization.refresh_from_db()


def _emails():
    return [e.payload for e in OutboxEvent.objects.filter(topic=OutboxEvent.Topic.EMAIL).order_by("created_at")]


def _run(days_from_now=0):
    return plan_reminders.send_due(now=timezone.now() + timedelta(days=days_from_now))


def test_three_reminders_on_days_1_3_7_then_never_again(organization):
    _age(organization, 0)
    assert _run(0.5)["queued"] == 0  # under a day old
    assert _run(1.1)["queued"] == 1
    assert _run(1.2)["queued"] == 0  # already sent today's
    assert _run(3.1)["queued"] == 1
    assert _run(7.1)["queued"] == 1
    assert _run(8)["queued"] == 0 and _run(20)["queued"] == 0
    subjects = [e["subject"] for e in _emails()]
    assert subjects[0] == "Your banda account is ready. One step left"
    assert subjects[1].startswith("Any questions before you start")
    assert subjects[2] == "We'll keep Synthetic Studio's account ready for you"
    assert all(e["to"] == ["owner@example.test"] for e in _emails())
    assert AuditEvent.objects.filter(action="billing.plan_reminder_sent").count() == 3


def test_a_late_start_never_sends_two_back_to_back(organization):
    _age(organization, 6)  # day 6: reminder 1 is due now, reminder 2 must wait two days
    assert _run()["queued"] == 1
    assert _run(1)["queued"] == 0
    assert _run(2.1)["queued"] == 1


def test_email_wording_has_name_business_plan_link_and_stop_link(organization, owner):
    _age(organization, 2)
    _run()
    body = _emails()[0]["body"]
    assert body.startswith("Hi Synthetic,")
    assert "Synthetic Studio" in body and "/app/start/" in body and "support@" in body
    assert "/reminders/stop/" in body


def test_no_reminders_once_a_plan_starts(organization, subscription):
    _age(organization, 2)
    assert _run()["queued"] == 0


def test_no_reminders_for_founders_pilot_closed_suspended_or_old(organization):
    for change in ({"founders_pilot_at": timezone.now()}, {"closure_requested_at": timezone.now()},
                   {"status": "suspended"}):
        Organization.objects.filter(pk=organization.pk).update(**change)
        _age(organization, 2)
        assert _run()["queued"] == 0
        Organization.objects.filter(pk=organization.pk).update(
            founders_pilot_at=None, closure_requested_at=None, status="active")
    _age(organization, 31)
    assert _run()["queued"] == 0


def test_unconfirmed_owners_and_staff_get_nothing(organization, owner):
    owner.email_verified_at = None
    owner.save(update_fields=["email_verified_at"])
    _age(organization, 2)
    assert _run() == {"queued": 0, "not_due": 0, "no_recipient": 1}


@override_settings(PLAN_REQUIRED=False)
def test_nothing_is_sent_while_plans_are_optional(organization):
    _age(organization, 2)
    assert "skipped" in _run()
    assert _emails() == []


def test_stop_link_needs_the_button_and_stops_for_good(organization):
    _age(organization, 2)
    _run()
    url = "/reminders/stop/" + plan_reminders.stop_token(organization) + "/"
    page = Client().get(url)
    assert page.status_code == 200 and "Stop these reminders?" in page.content.decode()
    assert not PlanReminder.objects.get(organization=organization).stopped_at  # opening changes nothing
    done = Client().post(url)
    assert "Reminders stopped" in done.content.decode()
    reminder = PlanReminder.objects.get(organization=organization)
    assert reminder.stopped_at and reminder.stop_reason == "unsubscribed"
    assert AuditEvent.objects.filter(action="billing.plan_reminders_stopped").count() == 1
    assert _run(5)["queued"] == 0


def test_a_forged_stop_link_is_refused(organization):
    assert Client().get("/reminders/stop/not-a-real-token/").status_code == 404
    other = plan_reminders.stop_token(organization)[:-2] + "xx"
    assert Client().post(f"/reminders/stop/{other}/").status_code == 404


def test_the_scheduled_command_runs(organization, capsys):
    _age(organization, 2)
    call_command("send_plan_reminders")
    assert "'queued': 1" in capsys.readouterr().out
