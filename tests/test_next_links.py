"""The "go here next" address (?next=) only ever leads to a page on banda itself, after both
sign-ins and after "Confirm it's you", and it is encoded properly when banda adds it to a link."""
from __future__ import annotations

import re

import pytest
from django.test import Client

from apps.accounts.models import StaffRole

from .conftest import PASSWORD, login_client, make_user

pytestmark = pytest.mark.django_db
OUTSIDE = ["https://evil.example/", "//evil.example/", "/\\evil.example/", "javascript:alert(1)"]


@pytest.fixture
def client_user(organization):
    from apps.organizations.models import Membership, MembershipRole

    user = make_user("next.client@example.test", code_channel="email")
    user.set_unusable_password()
    user.save()
    Membership.objects.create(user=user, organization=organization, role=MembershipRole.OWNER)
    return user


@pytest.fixture
def plain_staff(db):
    return make_user("next.staff@example.test", staff_role=StaffRole.OPERATIONS, is_staff=True)


def _code(mailoutbox) -> str:
    return re.search(r"\b(\d{6})\b", mailoutbox[-1].body).group(1)


def _client_sign_in(next_url, mailoutbox):
    c = Client()
    c.post("/login/?" + _q(next_url), {"identifier": "next.client@example.test"})
    return c.post("/login/code/", {"code": _code(mailoutbox)})


def _q(next_url: str) -> str:
    from django.utils.http import urlencode

    return urlencode({"next": next_url})


@pytest.mark.parametrize("outside", OUTSIDE)
def test_client_sign_in_never_leaves_the_site(client_user, mailoutbox, outside):
    assert _client_sign_in(outside, mailoutbox)["Location"] == "/app/"


def test_client_sign_in_returns_to_a_page_on_the_site(client_user, mailoutbox):
    assert _client_sign_in("/app/security/", mailoutbox)["Location"] == "/app/security/"


@pytest.mark.parametrize("outside", OUTSIDE)
def test_staff_sign_in_never_leaves_the_site(plain_staff, outside):
    r = Client().post("/login/staff/?" + _q(outside), {"email": plain_staff.email, "password": PASSWORD})
    assert r.status_code == 302 and "evil" not in r["Location"] and not r["Location"].startswith("javascript")


@pytest.mark.parametrize("outside", OUTSIDE)
def test_confirm_its_you_never_leaves_the_site(plain_staff, outside):
    c = login_client(plain_staff)
    page = c.get("/step-up/?" + _q(outside)).content.decode()
    assert "evil.example" not in page and "javascript:" not in page  # dropped as soon as it's read
    r = c.post("/step-up/?" + _q(outside), {"password": PASSWORD, "next": outside})
    assert r["Location"] == "/app/"


def test_confirm_its_you_returns_to_a_page_on_the_site(plain_staff):
    r = login_client(plain_staff).post("/step-up/", {"password": PASSWORD, "next": "/staff/team/"})
    assert r["Location"] == "/staff/team/"


def test_sign_in_links_encode_the_page_address():
    r = Client().get("/staff/queue/")
    assert r["Location"] == "/login/staff/?next=%2Fstaff%2Fqueue%2F"


def test_expired_session_link_encodes_the_page_address(client_user):
    c = login_client(client_user)
    session = c.session
    session["last_seen"] = 1  # long ago
    session.save()
    r = c.get("/app/security/")
    assert r.status_code == 302 and r["Location"] == "/login/?next=%2Fapp%2Fsecurity%2F"
