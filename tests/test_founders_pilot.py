"""Founders Pilot: free Starter-level plan (3 tasks, 28 days) for the first businesses after it opens.

Off unless FOUNDERS_PILOT_OPENS is set. Joining is automatic on the normal sign-up; a paid plan
replaces it from the day of payment; at the end it simply ends (no renewal, no grace, no invoice).
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.billing import pilot, plan_rules, renewals
from apps.billing import services as billing
from apps.billing.models import Invoice, PaymentAttempt, Plan, Subscription, SubscriptionStatus
from apps.core.models import OutboxEvent
from apps.organizations.services import create_organization

from .conftest import login_client, make_user
from .test_renewals import _pay

pytestmark = pytest.mark.django_db

OPEN_NOW = {"FOUNDERS_PILOT_OPENS": "2026-01-01", "FOUNDERS_PILOT_PLACES": 30, "FOUNDERS_PILOT_DAYS": 28}
OPEN = {"FOUNDERS_PILOT_OPENS": "2026-12-07", "FOUNDERS_PILOT_PLACES": 30, "FOUNDERS_PILOT_DAYS": 28}
# 09:00 in Lagos on 7 Dec 2026 (UTC+1)
LAUNCH = datetime(2026, 12, 7, 8, 0, tzinfo=UTC)


@pytest.fixture
def plans(db):
    call_command("seed_plans", stdout=open("/dev/null", "w"))  # noqa: SIM115
    return {p.slug: p for p in Plan.objects.all()}


def _signup(email="founder@example.test", name="Founder Foods", now=LAUNCH):
    user = make_user(email)
    organization = create_organization(user, name, "NG")
    return organization, user


def _join(now=LAUNCH, **kwargs):
    with _at(now):
        return _signup(**kwargs)


class _at:
    """Freeze timezone.now() for the pilot module (enrolment reads the clock there)."""

    def __init__(self, when):
        self.when = when

    def __enter__(self):
        self._real = timezone.now
        timezone.now = lambda: self.when
        return self

    def __exit__(self, *exc):
        timezone.now = self._real


# ---------- off by default ----------

def test_the_pilot_plan_exists_but_nobody_joins_when_it_is_off():
    assert Plan.objects.filter(slug=pilot.SLUG, price_minor=0, rank=1, monthly_task_allowance=3).exists()
    organization, _ = _signup()
    assert not Subscription.objects.filter(organization=organization).exists()
    assert organization.founders_pilot_at is None and pilot.summary() is None


@override_settings(**OPEN)
def test_nobody_joins_before_the_opening_day():
    organization, _ = _join(datetime(2026, 12, 6, 22, 0, tzinfo=UTC))  # 23:00 on 6 Dec in Lagos
    assert not Subscription.objects.filter(organization=organization).exists()


# ---------- joining ----------

@override_settings(**OPEN)
def test_a_new_business_joins_on_sign_up_after_opening():
    organization, _ = _join(datetime(2026, 12, 6, 23, 30, tzinfo=UTC))  # 00:30 on 7 Dec in Lagos
    sub = Subscription.objects.get(organization=organization)
    assert pilot.is_pilot(sub) and sub.status == SubscriptionStatus.ACTIVE
    assert sub.period_end - sub.period_start == timedelta(days=28)
    organization.refresh_from_db()
    assert organization.founders_pilot_at is not None
    event = AuditEvent.objects.get(action="billing.pilot_joined")
    assert event.organization_id == organization.pk and event.metadata["place"] == 1
    assert not Invoice.objects.exists() and not PaymentAttempt.objects.exists()


@override_settings(**{**OPEN, "FOUNDERS_PILOT_PLACES": 2})
def test_only_the_first_places_are_taken():
    first, _ = _join(email="a@example.test", name="First Co")
    second, _ = _join(email="b@example.test", name="Second Co")
    third, _ = _join(email="c@example.test", name="Third Co")
    assert [Subscription.objects.filter(organization=o).exists() for o in (first, second, third)] == [True, True, False]
    assert pilot.places_left() == 0 and not pilot.is_open(LAUNCH)


@override_settings(**OPEN, FOUNDERS_PILOT_CLOSES="2026-12-20")
def test_the_closing_day_is_included_and_then_it_closes():
    on_last_day, _ = _join(datetime(2026, 12, 20, 21, 0, tzinfo=UTC), email="a@example.test", name="Last Day")
    after, _ = _join(datetime(2026, 12, 20, 23, 30, tzinfo=UTC), email="b@example.test", name="Too Late")
    assert Subscription.objects.filter(organization=on_last_day).exists()
    assert not Subscription.objects.filter(organization=after).exists()


@override_settings(**OPEN_NOW)
def test_businesses_from_before_the_pilot_never_take_a_place(organization, owner):
    # Existing businesses are untouched: only a new sign-up (create_organization) enrols.
    login_client(owner).get("/app/")
    assert not Subscription.objects.filter(organization=organization).exists()
    assert pilot.places_used() == 0 and pilot.is_open()


@override_settings(**OPEN)
def test_a_business_already_on_a_plan_is_not_enrolled(organization, subscription):
    with _at(LAUNCH):
        assert pilot.enrol(organization) is None
    organization.refresh_from_db()
    assert organization.founders_pilot_at is None and pilot.places_used() == 0


@override_settings(**{**OPEN, "FOUNDERS_PILOT_OPENS": "not-a-date"})
def test_a_mistyped_date_keeps_the_pilot_off():
    organization, _ = _join()
    assert not Subscription.objects.filter(organization=organization).exists()


# ---------- what the pilot includes ----------

@override_settings(**OPEN)
def test_starter_level_access_and_three_tasks(plans):
    organization, _ = _join()
    starter_only = type("C", (), {"minimum_plan_rank": 1})()
    growth_only = type("C", (), {"minimum_plan_rank": 2})()
    with _at(LAUNCH + timedelta(days=1)):
        assert plan_rules.category_allowed(organization, starter_only)
        assert not plan_rules.category_allowed(organization, growth_only)
        assert billing.allowance_remaining(organization) == 3


def test_the_pilot_is_never_named_as_the_plan_to_buy(plans):
    assert plan_rules.plan_for_rank(1).slug == "starter"


@override_settings(**OPEN)
def test_no_upgrade_prices_are_offered_on_the_pilot(plans):
    organization, _ = _join()
    with _at(LAUNCH + timedelta(days=1)):
        assert billing.upgrade_options(organization) == []


# ---------- moving to a paid plan ----------

@override_settings(**OPEN, PAYMENTS_ENABLED=True)
def test_a_paid_plan_can_be_bought_on_the_pilot_and_starts_the_day_of_payment(plans, fake_paystack):
    organization, user = _join()
    paid_on = LAUNCH + timedelta(days=10)
    with _at(paid_on):
        url = billing.start_plan_checkout(organization=organization, membership=user.memberships.get(),
                                          plan_slug="growth", return_url="https://x.test/")
        assert url.startswith("https://checkout.paystack.com/")
        _pay(PaymentAttempt.objects.get(), fake_paystack, 7001)
    sub = Subscription.objects.get(organization=organization)
    assert sub.plan.slug == "growth" and sub.status == SubscriptionStatus.ACTIVE
    assert sub.period_start == paid_on and not pilot.is_pilot(sub)


# ---------- the end ----------

@override_settings(**OPEN)
def test_one_reminder_three_days_before_then_it_ends_without_an_invoice(plans):
    organization, _ = _join()
    sub = Subscription.objects.get(organization=organization)
    assert renewals.run(sub.period_end - timedelta(days=5))["reminded"] == 0
    assert renewals.run(sub.period_end - timedelta(days=2))["reminded"] == 1
    assert renewals.run(sub.period_end - timedelta(days=1))["reminded"] == 0
    subjects = [e.payload["subject"] for e in OutboxEvent.objects.filter(topic=OutboxEvent.Topic.EMAIL)]
    assert len(subjects) == 1 and subjects[0].endswith("Your Founders Pilot ends on 4 Jan 2027")

    counts = renewals.run(sub.period_end + timedelta(minutes=1))
    assert counts["ended"] == 1 and counts["grace"] == 0
    sub.refresh_from_db()
    assert sub.status == SubscriptionStatus.CANCELLED and sub.grace_until is None and sub.paused_at is None
    assert not Invoice.objects.exists()
    assert any(e.payload["subject"].endswith("Your Founders Pilot has ended")
               for e in OutboxEvent.objects.filter(topic=OutboxEvent.Topic.EMAIL))
    assert renewals.run(sub.period_end + timedelta(days=1))["ended"] == 0
    assert billing.active_subscription(organization) is None


@override_settings(**OPEN, PAYMENTS_ENABLED=True)
def test_after_the_pilot_ends_a_plan_can_be_chosen(plans):
    organization, user = _join()
    sub = Subscription.objects.get(organization=organization)
    renewals.run(sub.period_end + timedelta(minutes=1))
    url = billing.start_plan_checkout(organization=organization, membership=user.memberships.get(),
                                      plan_slug="starter", return_url="https://x.test/")
    assert url.startswith("https://checkout.paystack.com/")


# ---------- pages ----------

@override_settings(**OPEN_NOW)
def test_plan_page_and_dashboard_show_the_pilot(plans):
    _, user = _join(datetime.now(UTC) - timedelta(days=1))
    browser = login_client(user)
    page = browser.get("/app/plan/").content.decode()
    assert "Founders Pilot" in page and "Choose a plan" in page
    assert "Growth" in page and "Dedicated" in page  # paid plans offered at full price
    assert "Not included in the pilot" in page
    assert "Free until" in browser.get("/app/").content.decode()


@override_settings(**OPEN_NOW)
def test_staff_see_how_many_places_are_used_and_can_list_pilot_businesses(staff_client, organization):
    _join(datetime.now(UTC) - timedelta(days=1))
    page = staff_client.get("/staff/clients/").content.decode()
    assert "Founders Pilot:</span> 1 of 30 places used · open now" in page
    listed = staff_client.get("/staff/clients/", {"show": "pilot"}).content.decode()
    assert "Founder Foods" in listed and "Synthetic Studio" not in listed


def test_the_pilot_is_not_on_the_public_prices(plans, client):
    assert "Founders Pilot" not in client.get("/").content.decode()
