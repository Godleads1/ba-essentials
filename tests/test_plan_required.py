"""PLAN_REQUIRED: a client business must choose and pay for a plan before using the app."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.billing.models import PaymentAttempt, Subscription, SubscriptionStatus

from .conftest import login_client
from .test_renewals import _pay

pytestmark = pytest.mark.django_db

BLOCKED = ["/app/", "/app/tasks/", "/app/tasks/new/", "/app/messages/", "/app/files/", "/app/reports/",
           "/app/team/", "/app/catalogue/"]
OPEN = ["/app/plan/", "/app/billing/", "/app/support/", "/app/support/new/", "/app/security/",
        "/app/notifications/"]


def _status(client, path):
    response = client.get(path)
    return response.status_code, response.get("Location", "")


@override_settings(PLAN_REQUIRED=True)
@pytest.mark.parametrize("path", BLOCKED)
def test_without_a_plan_every_client_page_leads_to_plan_and_usage(client, organization, path):
    assert _status(client, path) == (302, "/app/plan/")


@override_settings(PLAN_REQUIRED=True)
@pytest.mark.parametrize("path", OPEN)
def test_paying_support_and_own_account_pages_stay_open(client, organization, path):
    assert client.get(path).status_code == 200


@override_settings(PLAN_REQUIRED=True)
def test_posting_is_blocked_too(client, organization):
    response = client.post("/app/tasks/new/", {})
    assert response.status_code == 302 and response["Location"] == "/app/plan/"


@override_settings(PLAN_REQUIRED=True)
def test_the_plan_page_explains_what_to_do(client, organization):
    page = client.get("/app/plan/").content.decode()
    assert "Choose a plan to start using banda." in page and "pay to open your dashboard" in page
    assert "keep paying for each request on its own" not in page and "Without a plan" not in page


@override_settings(PLAN_REQUIRED=True)
def test_with_an_active_plan_everything_opens(client, organization, subscription):
    for path in BLOCKED:
        assert client.get(path).status_code == 200, path


@override_settings(PLAN_REQUIRED=True)
def test_an_ended_plan_leads_back_to_plan_and_usage(client, organization, subscription):
    Subscription.objects.filter(pk=subscription.pk).update(
        period_end=timezone.now() - timedelta(days=30), grace_until=None)
    assert _status(client, "/app/") == (302, "/app/plan/")


@override_settings(PLAN_REQUIRED=True, PAYMENTS_ENABLED=True)
def test_after_paying_the_dashboard_opens(client, organization, owner, fake_paystack):
    from django.core.management import call_command

    from apps.billing import services as billing

    call_command("seed_plans", stdout=open("/dev/null", "w"))  # noqa: SIM115
    billing.start_plan_checkout(organization=organization, membership=owner.memberships.get(),
                                plan_slug="starter", return_url="https://x.test/")
    _pay(PaymentAttempt.objects.get(), fake_paystack, 9001)
    assert Subscription.objects.get(organization=organization).status == SubscriptionStatus.ACTIVE
    assert client.get("/app/").status_code == 200


@override_settings(PLAN_REQUIRED=True)
def test_staff_and_new_businesses_still_setting_up_are_not_affected(ops_user, db):
    from .conftest import make_user

    assert login_client(ops_user).get("/staff/").status_code == 200
    newcomer = make_user("new.founder@example.test")
    assert login_client(newcomer).get("/app/onboarding/").status_code == 200


def test_off_by_default_businesses_without_a_plan_use_the_app(client, organization):
    assert client.get("/app/").status_code == 200
