"""remove_test_business: remove named test businesses after launch, never ones that paid real money."""
from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.billing.models import Invoice, InvoiceStatus
from apps.organizations.models import Membership, MembershipRole, Organization
from apps.tasks.models import Task

from .conftest import make_user

pytestmark = pytest.mark.django_db(transaction=True)

LIVE = {"PAYSTACK_SECRET_KEY": "sk_live_example"}  # removing test businesses must work after launch


def _run(*args):
    out = StringIO()
    call_command("remove_test_business", *args, stdout=out)
    return out.getvalue()


@pytest.fixture
def two_businesses(make_task, organization, owner, other_organization, other_owner, ops_user):
    make_task(organization, owner, title="Test request")
    make_task(other_organization, other_owner, title="Real client request")
    both = make_user("both@example.test")  # a client in both businesses
    Membership.objects.create(organization=organization, user=both, role=MembershipRole.MEMBER)
    Membership.objects.create(organization=other_organization, user=both, role=MembershipRole.MEMBER)
    return both


@override_settings(**LIVE)
def test_with_no_names_it_lists_businesses(two_businesses):
    output = _run()
    assert "synthetic-studio | Synthetic Studio | owner@example.test" in output and "other-tenant" in output


@override_settings(**LIVE)
def test_dry_run_changes_nothing(two_businesses):
    output = _run("synthetic-studio")
    assert "DRY RUN: nothing changed" in output and "Synthetic Studio (1 businesses)" in output
    assert "1 client accounts" in output and "--confirm remove-these-businesses" in output
    assert Organization.objects.filter(slug="synthetic-studio").exists()


@override_settings(**LIVE)
def test_removes_only_the_named_business_and_its_own_people(two_businesses, ops_user):
    output = _run("synthetic-studio", "--confirm", "remove-these-businesses")
    assert "REMOVED" in output
    assert not Organization.objects.filter(slug="synthetic-studio").exists()
    assert not User.objects.filter(email="owner@example.test").exists()
    assert not Task.objects.filter(title="Test request").exists()
    # the other business, its owner, a client who also belongs to it, and staff all stay
    assert Organization.objects.filter(slug="other-tenant").exists()
    assert Task.objects.filter(title="Real client request").exists()
    assert User.objects.filter(email=two_businesses.email).exists()
    assert User.objects.filter(pk=ops_user.pk).exists()
    event = AuditEvent.objects.get(action="data.test_business_removed")
    assert event.metadata["slugs"] == "synthetic-studio" and event.metadata["businesses"] == 1


@override_settings(**LIVE)
def test_refuses_a_business_that_paid_real_money(two_businesses, organization):
    Invoice.objects.create(organization=organization, number="INV-PAID-1", amount_minor=6_500_000,
                           currency="NGN", status=InvoiceStatus.PAID)
    with pytest.raises(CommandError, match="paid real money"):
        _run("synthetic-studio", "--confirm", "remove-these-businesses")
    assert Organization.objects.filter(slug="synthetic-studio").exists()


@override_settings(**LIVE)
def test_refuses_unknown_names_and_wrong_confirmation(two_businesses):
    with pytest.raises(CommandError, match="No business with the short name nope"):
        _run("synthetic-studio", "nope", "--confirm", "remove-these-businesses")
    with pytest.raises(CommandError, match="pass exactly"):
        _run("synthetic-studio", "--confirm", "yes")
    assert Organization.objects.count() == 2


@override_settings(**LIVE)
def test_refuses_a_business_under_legal_hold(two_businesses, organization):
    Organization.objects.filter(pk=organization.pk).update(legal_hold=True)
    with pytest.raises(CommandError, match="legal hold"):
        _run("synthetic-studio", "--confirm", "remove-these-businesses")
