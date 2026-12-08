"""Guided tours: who gets which tour, where, once only, the replay link, and the seen endpoint."""
from __future__ import annotations

import json
import re

import pytest
from django.test import Client
from django.urls import reverse

from apps.core import tours

from .conftest import login_client, make_user

pytestmark = pytest.mark.django_db


def _tour(response):
    found = re.search(r'<script id="banda-tour" type="application/json">(.*?)</script>', response.content.decode(), re.DOTALL)
    return json.loads(found.group(1)) if found else None


def test_client_gets_the_client_tour_on_the_dashboard_once(owner, subscription):
    c = login_client(owner)
    data = _tour(c.get(reverse("client-overview")))
    assert data["key"] == "client-1" and data["welcome"]
    assert [s["target"] for s in data["steps"]][:2] == ["task-submit", "task-list"]
    assert _tour(c.get(reverse("task-list"))) is None  # only on the dashboard
    assert c.post(reverse("tour-seen"), {"key": "client-1"}).status_code == 204
    owner.refresh_from_db()
    assert owner.tours_seen == ["client-1"]
    assert _tour(c.get(reverse("client-overview"))) is None
    assert _tour(c.get(reverse("client-overview") + "?tour=1"))["key"] == "client-1"  # replay


@pytest.mark.parametrize("fixture,role", [("ops_user", "operations"), ("specialist", "specialist"), ("reviewer", "reviewer")])
def test_staff_get_their_role_tour(request, fixture, role):
    user = request.getfixturevalue(fixture)
    data = _tour(login_client(user).get(reverse("staff-dashboard")))
    assert data["key"] == f"{role}-1"
    assert data["steps"] == [{"target": t, "title": ti, "body": b} for t, ti, b in tours.TOURS[role]["steps"]]


def test_super_admins_get_the_super_admin_tour():
    boss = make_user("boss@example.test", staff_role="admin", mfa=True, is_staff=True, is_superuser=True)
    assert _tour(login_client(boss).get(reverse("staff-dashboard")))["key"] == "super-1"


def test_targets_exist_in_the_page(owner, subscription, ops_user):
    page = login_client(owner).get(reverse("client-overview")).content.decode()
    for target in ("task-submit", "task-list", "waiting", "files-home", "plan-home", "help"):
        assert f'data-tour="{target}"' in page, target
    staff = login_client(ops_user).get(reverse("staff-dashboard")).content.decode()
    for target in ("staff-queue", "staff-workload", "staff-needs-information"):
        assert f'data-tour="{target}"' in staff, target


def test_replay_link_is_in_the_account_menu(owner, subscription):
    page = login_client(owner).get(reverse("task-list")).content.decode()
    assert 'href="/app/?tour=1"' in page and "Show me around again" in page


def test_seen_refuses_unknown_keys_and_needs_sign_in(owner):
    assert login_client(owner).post(reverse("tour-seen"), {"key": "made-up"}).status_code == 400
    assert Client().post(reverse("tour-seen"), {"key": "client-1"}).status_code == 302
    assert login_client(owner).get(reverse("tour-seen")).status_code == 405


def test_seen_is_recorded_once(owner):
    c = login_client(owner)
    c.post(reverse("tour-seen"), {"key": "client-1"})
    c.post(reverse("tour-seen"), {"key": "client-1"})
    owner.refresh_from_db()
    assert owner.tours_seen == ["client-1"]


def test_whats_new_shows_once_after_the_tour(owner, subscription, monkeypatch):
    monkeypatch.setattr(tours, "WHATS_NEW", [("new-messages", ("client",), ("messages-home", "New: Messages", "Talk to us."))])
    owner.tours_seen = ["client-1"]
    owner.save(update_fields=["tours_seen"])
    c = login_client(owner)
    data = _tour(c.get(reverse("client-overview")))
    assert data["key"] == "new-messages" and data["welcome"] is None and len(data["steps"]) == 1
    c.post(reverse("tour-seen"), {"key": "new-messages"})
    assert _tour(c.get(reverse("client-overview"))) is None
