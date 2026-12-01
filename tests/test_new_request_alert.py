"""Operations get an email (and an in-app notification) when a client sends a new request."""
from __future__ import annotations

import pytest

from apps.accounts.models import StaffRole
from apps.communications.models import Notification
from apps.core.models import OutboxEvent

from .conftest import make_user

pytestmark = pytest.mark.django_db


def _alerts():
    return [e.payload for e in OutboxEvent.objects.filter(topic=OutboxEvent.Topic.EMAIL)
            if e.payload.get("subject", "").startswith("banda: New request")]


def test_every_active_operations_person_gets_one(make_task, organization, owner, ops_user, specialist, finance):
    second = make_user("ops2@example.test", staff_role=StaffRole.OPERATIONS, mfa=True)
    make_user("ops-left@example.test", staff_role=StaffRole.OPERATIONS, mfa=True, is_active=False)
    task = make_task(organization, owner)
    alerts = _alerts()
    assert sorted(a["to"][0] for a in alerts) == sorted([ops_user.email, second.email])
    alert = alerts[0]
    assert alert["subject"] == f"banda: New request {task.reference} from {organization.name}"
    assert f"/staff/tasks/{task.pk}/" in alert["body"]
    assert "Operations Queue under New" in alert["body"] and "Plan: " in alert["body"]
    assert Notification.objects.filter(user=ops_user, task=task).exists()
    assert not Notification.objects.filter(user=specialist, task=task).exists()


def test_the_clients_words_stay_out_of_the_email(make_task, organization, owner, ops_user):
    make_task(organization, owner, title="Confidential merger papers", brief="Secret details of the deal here.")
    body = _alerts()[0]["body"] + _alerts()[0]["subject"]
    assert "merger" not in body and "Secret" not in body


def test_administrators_get_it_when_nobody_holds_operations(make_task, organization, owner):
    admin = make_user("admin@example.test", staff_role=StaffRole.ADMIN, mfa=True)
    make_task(organization, owner)
    assert [a["to"] for a in _alerts()] == [[admin.email]]


def test_a_request_held_for_renewal_says_so(make_task, organization, owner, ops_user, monkeypatch):
    monkeypatch.setattr("apps.billing.plan_rules.in_grace", lambda org: True)
    make_task(organization, owner)
    assert "Held until the client's renewal is paid" in _alerts()[0]["body"]


def test_only_a_new_request_alerts(ops_user, submitted_task):
    """Later steps (triage, quotes, delivery) don't send this email again."""
    from apps.tasks.transitions import Action, transition

    before = len(_alerts())
    transition(task=submitted_task, action=Action.TRIAGE, actor=ops_user)
    assert len(_alerts()) == before == 1
