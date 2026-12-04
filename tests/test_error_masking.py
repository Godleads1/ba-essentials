"""Visitors never see technical error details: every failure shows a plain, branded page."""
from __future__ import annotations

import re
from pathlib import Path
from unittest import mock

import pytest
from django.conf import settings
from django.test import RequestFactory

from apps.core import views

ROOT = Path(settings.BASE_DIR)
TECHNICAL = re.compile(r"Traceback|File \"|Exception|OperationalError|django\.|psycopg|line \d+", re.IGNORECASE)

pytestmark = pytest.mark.django_db


def test_a_bad_request_shows_the_branded_page():
    response = views.bad_request_view(RequestFactory().get("/"))
    page = response.content.decode()
    assert response.status_code == 400 and "We couldn’t read that request" in page and "banda" in page


def test_bad_requests_use_that_page():
    from config import urls

    assert urls.handler400 == "apps.core.views.bad_request_view"


def test_a_server_error_shows_the_branded_page():
    response = views.server_error_view(RequestFactory().get("/"))
    assert response.status_code == 500 and "Something went wrong" in response.content.decode()


def test_if_the_error_page_itself_fails_a_plain_page_still_shows_nothing_technical():
    failure = RuntimeError('OperationalError: could not connect to server "db" (psycopg) at line 42')
    with mock.patch("apps.core.views.render", side_effect=failure):
        response = views.server_error_view(RequestFactory().get("/"))
    page = response.content.decode()
    assert response.status_code == 500 and "Something went wrong" in page
    assert not TECHNICAL.search(page) and "could not connect" not in page


def test_unavailable_page_is_self_contained():
    page = (ROOT / "deploy" / "errors" / "unavailable.html").read_text(encoding="utf-8")
    assert "We're updating banda" in page and "support@bandaessentials.com" in page
    assert "<script" not in page and "http://" not in page and "https://" not in page  # nothing loaded from elsewhere


def test_caddy_shows_it_when_the_app_cannot_answer_and_hides_its_name():
    caddy = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    block = caddy[caddy.index("handle_errors 502 503 504"):]
    block = block[:block.index("\n\t}\n")]
    assert "rewrite * /unavailable.html" in block and "status 503" in block and "header -Server" in block
    compose = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "./errors:/srv/errors:ro" in compose
