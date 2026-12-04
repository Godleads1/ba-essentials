"""PLAN_REQUIRED: a client business must choose and pay for a plan before using the app."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import PaymentAttempt, Subscription, SubscriptionStatus

from .conftest import login_client
from .test_renewals import _pay

pytestmark = pytest.mark.django_db

BLOCKED = ["/app/", "/app/tasks/", "/app/tasks/new/", "/app/messages/", "/app/files/", "/app/reports/",
           "/app/team/", "/app/catalogue/"]
BLOCKED += ["/app/plan/", "/app/billing/", "/app/support/", "/app/security/", "/app/notifications/"]


def _status(client, path):
    response = client.get(path)
    return response.status_code, response.get("Location", "")


@override_settings(PLAN_REQUIRED=True)
@pytest.mark.parametrize("path", BLOCKED)
def test_without_a_plan_every_client_page_leads_to_plan_and_usage(client, organization, path):
    assert _status(client, path) == (302, "/app/start/")


@override_settings(PLAN_REQUIRED=True)
def test_posting_is_blocked_too(client, organization):
    response = client.post("/app/tasks/new/", {})
    assert response.status_code == 302 and response["Location"] == "/app/start/"


@override_settings(PLAN_REQUIRED=True)
def test_with_an_active_plan_everything_opens(client, organization, subscription):
    for path in BLOCKED:
        assert client.get(path).status_code == 200, path


@override_settings(PLAN_REQUIRED=True)
def test_an_ended_plan_leads_back_to_plan_and_usage(client, organization, subscription):
    Subscription.objects.filter(pk=subscription.pk).update(
        period_end=timezone.now() - timedelta(days=30), grace_until=None)
    assert _status(client, "/app/") == (302, "/app/start/")


@override_settings(PLAN_REQUIRED=True, PAYMENTS_ENABLED=True)
def test_after_paying_from_the_service_the_dashboard_opens(client, organization, owner, fake_paystack):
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


# ---------- sign-up with a plan, then pay, then the dashboard ----------

@override_settings(PLAN_REQUIRED=True)
def test_sign_up_asks_for_a_plan_and_remembers_it(db, mailoutbox):
    from django.core.management import call_command
    from django.test import Client

    call_command("seed_plans", stdout=open("/dev/null", "w"))  # noqa: SIM115
    browser = Client()
    page = browser.get("/signup/?plan=growth").content.decode()
    assert "Choose your plan" in page and "Starter" in page and 'value="growth" class="sr-only" checked' in page
    missing = browser.post("/signup/", {"full_name": "Ada Founder", "email": "ada@example.test",
                                        "channel": "email", "accept_terms": "on"})
    assert missing.status_code == 200 and "This field is required" in missing.content.decode()
    browser.post("/signup/", {"full_name": "Ada Founder", "email": "ada@example.test", "channel": "email",
                              "accept_terms": "on", "plan": "growth"})
    assert browser.session["chosen_plan"] == "growth"


def test_sign_up_has_no_plan_choice_when_plans_are_not_required(db):
    from django.core.management import call_command
    from django.test import Client

    call_command("seed_plans", stdout=open("/dev/null", "w"))  # noqa: SIM115
    assert "Choose your plan" not in Client().get("/signup/").content.decode()


@override_settings(PLAN_REQUIRED=True, PAYMENTS_ENABLED=True)
def test_the_start_page_shows_the_chosen_plan_outside_the_app(client, organization):
    from django.core.management import call_command

    call_command("seed_plans", stdout=open("/dev/null", "w"))  # noqa: SIM115
    session = client.session
    session["chosen_plan"] = "growth"
    session.save()
    page = client.get("/app/start/").content.decode()
    assert "Start your plan" in page and 'value="growth" class="sr-only" checked' in page
    assert "My Tasks" not in page and "Plan &amp; Usage" not in page  # no app menu
    assert "Continue to payment" in page


@override_settings(PLAN_REQUIRED=True, PAYMENTS_ENABLED=True)
def test_paying_from_the_start_page_opens_the_dashboard(client, organization, fake_paystack):
    from django.core.management import call_command

    call_command("seed_plans", stdout=open("/dev/null", "w"))  # noqa: SIM115
    response = client.post("/app/start/", {"plan": "starter", "interval": "month"})
    assert response.status_code == 302 and response["Location"].startswith("https://checkout.paystack.com/")
    attempt = PaymentAttempt.objects.get()
    assert attempt.invoice.plan.slug == "starter"
    returned = client.get("/app/plan/checkout/return/", {"reference": attempt.reference}).content.decode()
    assert "Confirming your payment" in returned and "My Tasks" not in returned
    _pay(attempt, fake_paystack, 9002)
    assert client.get("/app/").status_code == 200
    assert client.get("/app/start/")["Location"] == "/app/"


@override_settings(PLAN_REQUIRED=True, PAYMENTS_ENABLED=True)
def test_a_member_who_isnt_the_owner_is_told_to_ask_the_owner(organization, db):
    from django.core.management import call_command

    from apps.organizations.models import Membership, MembershipRole

    from .conftest import make_user

    call_command("seed_plans", stdout=open("/dev/null", "w"))  # noqa: SIM115
    member = make_user("member@example.test")
    Membership.objects.create(organization=organization, user=member, role=MembershipRole.MEMBER)
    page = login_client(member).get("/app/start/").content.decode()
    assert "Ask the business owner" in page and "Continue to payment" not in page


@override_settings(PLAN_REQUIRED=True, PAYMENTS_ENABLED=False)
def test_a_notice_on_the_start_plan_page_shows_once(client, organization):
    response = client.post(reverse("start-plan"), {"plan": "starter", "interval": "month"}, follow=True)
    page = response.content.decode()
    notices = [str(m) for m in response.context["messages"]]
    assert notices, "expected a notice after a checkout that can't start"
    assert page.count(notices[0].replace("'", "&#x27;")) + page.count(notices[0]) == 1
