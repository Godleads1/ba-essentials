"""Uptime monitors, link checkers and search crawlers often send HEAD instead of GET.
The public and sign-in pages answer it like GET (200, no body) instead of refusing it."""
from __future__ import annotations

import pytest
from django.test import Client

pytestmark = pytest.mark.django_db
PAGES = ["/", "/services/", "/terms/", "/privacy/", "/cookies/", "/contact/", "/signup/", "/login/", "/login/staff/", "/health/"]


@pytest.mark.parametrize("path", PAGES)
def test_head_is_answered_like_get(path):
    head = Client().head(path)
    assert head.status_code == Client().get(path).status_code == 200
    assert head.content == b""


@pytest.mark.parametrize("path", ["/", "/services/", "/terms/"])
def test_read_only_pages_still_refuse_post(path):
    assert Client().post(path).status_code == 405
