"""Staff Clients page: search, filters, pages, and returning to the same view after naming a manager."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.billing.models import Plan, Subscription, SubscriptionStatus
from apps.organizations.models import Membership, MembershipRole, Organization
from apps.tasks.models import TaskStatus

from .conftest import login_client, make_user

pytestmark = pytest.mark.django_db


def _business(name, *, email=None, phone="", person="Synthetic Person", rank=None):
    organization = Organization.objects.create(name=name, slug=name.lower().replace(" ", "-"))
    if email:
        user = make_user(email, full_name=person, phone=phone)
        Membership.objects.create(organization=organization, user=user, role=MembershipRole.OWNER)
    if rank:
        plan, _ = Plan.objects.get_or_create(slug=f"rank-{rank}", defaults={
            "name": {1: "Starter", 2: "Growth", 3: "Dedicated"}[rank], "rank": rank,
            "monthly_task_allowance": 5, "price_minor": 0})
        now = timezone.now()
        Subscription.objects.create(organization=organization, plan=plan, status=SubscriptionStatus.ACTIVE,
                                    period_start=now - timedelta(days=1), period_end=now + timedelta(days=29))
    return organization


def _names(page: str, *names) -> list[str]:
    return [n for n in names if n in page]


@pytest.fixture
def clients(db):
    return {
        "kemi": _business("Kemi Foods", email="kemi@kemi.test", phone="+2348031234567", person="Kemi Adeyemi",
                          rank=3),
        "ikeja": _business("Ikeja Tailors", email="hello@ikeja.test", person="Tunde Bello", rank=2),
        "lagos": _business("Lagos Prints", email="ops@prints.test", person="Ngozi Okafor"),
    }


@pytest.mark.parametrize("query, expected", [
    ("kemi foods", "Kemi Foods"),          # business name, any case
    ("bello", "Ikeja Tailors"),            # a person's name
    ("prints.test", "Lagos Prints"),       # an email
    ("08031234567", "Kemi Foods"),         # phone as typed locally
    ("+234 803 123 4567", "Kemi Foods"),   # phone with spaces
])
def test_search_finds_the_business(staff_client, clients, query, expected):
    page = staff_client.get("/staff/clients/", {"q": query}).content.decode()
    assert _names(page, "Kemi Foods", "Ikeja Tailors", "Lagos Prints") == [expected]
    assert "1 client found" in page


def test_no_match_says_so(staff_client, clients):
    page = staff_client.get("/staff/clients/", {"q": "zzz-nobody"}).content.decode()
    assert "No clients match" in page and "0 clients found" in page


@pytest.mark.parametrize("plan, expected", [("3", ["Kemi Foods"]), ("2", ["Ikeja Tailors"]),
                                            ("none", ["Lagos Prints"]), ("1", [])])
def test_plan_filter(staff_client, clients, plan, expected):
    page = staff_client.get("/staff/clients/", {"plan": plan}).content.decode()
    assert _names(page, "Kemi Foods", "Ikeja Tailors", "Lagos Prints") == expected


def test_lapsed_plan_counts_as_none(staff_client, clients):
    Subscription.objects.filter(organization=clients["ikeja"]).update(
        period_end=timezone.now() - timedelta(days=30), grace_until=None)
    page = staff_client.get("/staff/clients/", {"plan": "none"}).content.decode()
    assert _names(page, "Ikeja Tailors", "Lagos Prints") == ["Ikeja Tailors", "Lagos Prints"]


def test_needs_manager_filter(staff_client, clients, ops_user):
    page = staff_client.get("/staff/clients/", {"show": "needs-manager"}).content.decode()
    assert _names(page, "Kemi Foods", "Ikeja Tailors", "Lagos Prints") == ["Kemi Foods"]
    Organization.objects.filter(pk=clients["kemi"].pk).update(account_manager=ops_user)
    page = staff_client.get("/staff/clients/", {"show": "needs-manager"}).content.decode()
    assert "Kemi Foods" not in page


def test_open_requests_filter(staff_client, clients, make_task):
    owner = clients["ikeja"].memberships.get().user
    task = make_task(clients["ikeja"], owner)
    task.status = TaskStatus.SUBMITTED
    task.save(update_fields=["status"])
    page = staff_client.get("/staff/clients/", {"show": "open"}).content.decode()
    assert _names(page, "Kemi Foods", "Ikeja Tailors", "Lagos Prints") == ["Ikeja Tailors"]


def test_unknown_filters_are_ignored(staff_client, clients):
    page = staff_client.get("/staff/clients/", {"plan": "99", "show": "everything", "page": "abc"}).content.decode()
    assert _names(page, "Kemi Foods", "Ikeja Tailors", "Lagos Prints") == ["Kemi Foods", "Ikeja Tailors",
                                                                           "Lagos Prints"]


def test_pages_of_fifty_keep_the_filters(staff_client):
    for n in range(55):
        _business(f"Shop {n:02d}")
    first = staff_client.get("/staff/clients/", {"q": "shop"}).content.decode()
    assert "Shop 00" in first and "Shop 49" in first and "Shop 50" not in first
    assert "55 clients found" in first and "Page 1 of 2" in first and "?q=shop&amp;page=2" in first
    second = staff_client.get("/staff/clients/", {"q": "shop", "page": 2}).content.decode()
    assert "Shop 54" in second and "Shop 00" not in second


def test_saving_a_manager_returns_to_the_same_search(staff_client, clients, ops_user):
    response = staff_client.post(f"/staff/clients/{clients['kemi'].pk}/account-manager/",
                                 {"manager": str(ops_user.pk), "return_query": "q=kemi&plan=3&page=1"})
    assert response.status_code == 302 and response["Location"] == "/staff/clients/?q=kemi&plan=3&page=1"


def test_the_return_address_cannot_be_pointed_elsewhere(staff_client, clients, ops_user):
    response = staff_client.post(f"/staff/clients/{clients['kemi'].pk}/account-manager/",
                                 {"manager": str(ops_user.pk),
                                  "return_query": "next=https://evil.test&q=kemi"})
    assert response["Location"] == "/staff/clients/?q=kemi"


def test_searches_are_audited_and_clients_are_kept_out(staff_client, client, owner, clients):
    staff_client.get("/staff/clients/", {"q": "kemi"})
    event = AuditEvent.objects.filter(action="staff.list_viewed", resource_id="clients").latest("created_at")
    assert event.metadata["searched"] == "yes" and event.metadata["rows"] == 1
    assert client.get("/staff/clients/", {"q": "kemi"}).status_code in (302, 403, 404)


def test_specialists_cannot_search_clients(clients, specialist):
    response = login_client(specialist).get("/staff/clients/", {"q": "kemi"})
    assert response.status_code in (302, 403, 404)


# ---------- client contact details: super admins only ----------

def test_super_admins_see_every_clients_name_email_and_phone(clients, db):
    from django.utils import timezone

    from apps.accounts.models import User

    sup = make_user("super@example.test", staff_role="admin", mfa=True, is_staff=True, is_superuser=True)
    User.objects.filter(email="kemi@kemi.test").update(phone_verified_at=timezone.now())
    page = login_client(sup).get("/staff/clients/").content.decode()
    assert "People" in page and "super admins only" in page
    for text in ("Kemi Adeyemi", "kemi@kemi.test", "+2348031234567", "Tunde Bello", "hello@ikeja.test",
                 "Ngozi Okafor", "ops@prints.test", "Owner"):
        assert text in page, text
    assert AuditEvent.objects.filter(action="staff.client_contacts_viewed", actor=sup).exists()


def test_other_staff_dont_see_client_contact_details(staff_client, clients):
    page = staff_client.get("/staff/clients/").content.decode()
    assert "kemi@kemi.test" not in page and "+2348031234567" not in page and "super admins only" not in page
    assert not AuditEvent.objects.filter(action="staff.client_contacts_viewed").exists()
