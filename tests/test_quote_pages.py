"""The quote pages: staff prepare and send quotes, clients accept or decline them. Covers who may do
each, form validation, quotes from another business, and refused actions."""
from __future__ import annotations

import pytest
from django.urls import reverse

from apps.quotes import services
from apps.quotes.models import QuoteStatus, QuoteVersion
from apps.tasks.models import TaskStatus

from .conftest import login_client

pytestmark = pytest.mark.django_db

GOOD = {"scope_summary": "Draft an MOU between two businesses, two rounds.", "exclusions": "",
        "amount": "0", "turnaround_days": "4", "revision_allowance": "1", "plan_units": "3",
        "payment_terms": ""}


def _create(staff, task, **changes):
    return login_client(staff).post(reverse("staff-quote-create", args=[task.pk]), {**GOOD, **changes})


def _draft(task, staff, amount_minor=0, plan_units=None):
    return services.create_version(task, staff, scope_summary="Synthetic scope for testing.", exclusions="",
                                   amount_minor=amount_minor, turnaround_days=3, revision_allowance=1,
                                   plan_units=plan_units)


def _sent(task, staff, **kwargs):
    version = _draft(task, staff, **kwargs)
    services.send_version(task, version, staff)
    version.refresh_from_db()
    task.refresh_from_db()
    return version


def _messages(response):
    return " ".join(str(m) for m in response.context["messages"]) if response.context else ""


# ---------- staff ----------

def test_a_quote_approver_saves_a_draft_with_plan_tasks(scoping_task, quote_approver):
    response = _create(quote_approver, scoping_task)
    assert response.status_code == 302 and response.url == reverse("staff-task-detail", args=[scoping_task.pk])
    version = QuoteVersion.objects.get(quote__task=scoping_task)
    assert (version.status, version.amount_minor, version.plan_units, version.turnaround_days) == (
        QuoteStatus.DRAFT, 0, 3, 4)


def test_operations_staff_cannot_prepare_or_send_quotes(scoping_task, ops_user, quote_approver):
    response = _create(ops_user, scoping_task)
    assert response.status_code == 302 and not QuoteVersion.objects.exists()
    version = _draft(scoping_task, quote_approver)
    login_client(ops_user).post(reverse("staff-quote-send", args=[scoping_task.pk, version.pk]))
    version.refresh_from_db()
    assert version.status == QuoteStatus.DRAFT


@pytest.mark.parametrize("changes", [
    {"scope_summary": "Too short"},
    {"amount": "-5"},
    {"amount": "999999999999"},
    {"turnaround_days": "0"},
    {"revision_allowance": "11"},
    {"plan_units": "0"},
])
def test_an_invalid_quote_is_not_saved(scoping_task, quote_approver, changes):
    response = _create(quote_approver, scoping_task, **changes)
    assert response.status_code == 302 and not QuoteVersion.objects.exists()


def test_quotes_need_the_request_in_scoping(submitted_task, quote_approver):
    response = login_client(quote_approver).post(
        reverse("staff-quote-create", args=[submitted_task.pk]), GOOD, follow=True)
    assert "only be prepared while a request is in scoping" in _messages(response)
    assert not QuoteVersion.objects.exists()


def test_unknown_requests_and_quotes_are_not_found(scoping_task, quote_approver, make_task, organization, owner):
    import uuid

    staff = login_client(quote_approver)
    assert staff.post(reverse("staff-quote-create", args=[uuid.uuid4()]), GOOD).status_code == 404
    assert staff.post(reverse("staff-quote-send", args=[scoping_task.pk, uuid.uuid4()])).status_code == 404
    other = make_task(organization, owner, title="Another request")
    version = _draft(scoping_task, quote_approver)
    assert staff.post(reverse("staff-quote-send", args=[other.pk, version.pk])).status_code == 404


def test_sending_moves_the_request_to_the_client_and_cannot_be_repeated(scoping_task, quote_approver):
    version = _draft(scoping_task, quote_approver)
    staff = login_client(quote_approver)
    url = reverse("staff-quote-send", args=[scoping_task.pk, version.pk])
    assert "sent to the client" in _messages(staff.post(url, follow=True))
    scoping_task.refresh_from_db()
    assert scoping_task.status == TaskStatus.AWAITING_CLIENT_APPROVAL
    assert "Only a draft quote can be sent" in _messages(staff.post(url, follow=True))


# ---------- client ----------

def test_accepting_a_priced_quote_asks_for_payment_and_is_safe_to_repeat(scoping_task, quote_approver, owner):
    version = _sent(scoping_task, quote_approver, amount_minor=5_000_000)
    client = login_client(owner)
    url = reverse("quote-accept", args=[version.pk])
    first = client.post(url, {"idempotency_key": "k-1"}, follow=True)
    assert "Settle the invoice" in _messages(first)
    scoping_task.refresh_from_db()
    assert scoping_task.status == TaskStatus.AWAITING_PAYMENT
    assert "already accepted" in _messages(client.post(url, {"idempotency_key": "k-1"}, follow=True))


def test_declining_sends_the_request_back_to_scoping(scoping_task, quote_approver, owner):
    version = _sent(scoping_task, quote_approver, amount_minor=100_000)
    response = login_client(owner).post(reverse("quote-reject", args=[version.pk]),
                                        {"reason": "Please use 3 plan tasks instead."}, follow=True)
    assert "Quote declined" in _messages(response)
    scoping_task.refresh_from_db()
    assert scoping_task.status == TaskStatus.SCOPING


def test_a_refused_accept_returns_to_the_request_with_the_reason(scoping_task, quote_approver, member):
    version = _sent(scoping_task, quote_approver, amount_minor=100_000)
    response = login_client(member).post(reverse("quote-accept", args=[version.pk]), follow=True)
    assert response.status_code == 200
    assert response.redirect_chain[-1][0] == reverse("task-detail", args=[scoping_task.pk])
    scoping_task.refresh_from_db()
    assert scoping_task.status == TaskStatus.AWAITING_CLIENT_APPROVAL


def test_a_refused_decline_returns_to_the_request_with_the_reason(scoping_task, quote_approver, owner):
    version = _sent(scoping_task, quote_approver, amount_minor=100_000)
    response = login_client(owner).post(reverse("quote-reject", args=[version.pk]), {"reason": ""}, follow=True)
    assert response.status_code == 200
    assert response.redirect_chain[-1][0] == reverse("task-detail", args=[scoping_task.pk])
    scoping_task.refresh_from_db()
    assert scoping_task.status == TaskStatus.AWAITING_CLIENT_APPROVAL


def test_another_business_cannot_see_or_act_on_a_quote(scoping_task, quote_approver, other_owner):
    version = _sent(scoping_task, quote_approver, amount_minor=100_000)
    other = login_client(other_owner)
    assert other.post(reverse("quote-accept", args=[version.pk])).status_code == 404
    assert other.post(reverse("quote-reject", args=[version.pk]), {"reason": "x"}).status_code == 404
