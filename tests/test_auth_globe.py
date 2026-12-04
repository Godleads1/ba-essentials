"""The sign-in and sign-up pages show the turning globe from our own static files (CSP: script-src 'self')."""
from __future__ import annotations

import pytest
from django.contrib.staticfiles import finders
from django.test import Client
from django.urls import reverse

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("name", ["login", "signup"])
def test_auth_pages_show_the_globe_from_our_own_files(name):
    page = Client().get(reverse(name)).content.decode()
    assert '<canvas id="globe"' in page and 'id="globe-ripples"' in page
    assert "banda/globe-land.js" in page and "banda/globe.js" in page
    assert page.index("banda/globe-land.js") < page.index("banda/globe.js")  # the land data loads first
    assert "<script>" not in page  # no inline script: the CSP would block it


def test_globe_files_exist_and_load_nothing_from_outside():
    for name in ("banda/globe.js", "banda/globe-land.js"):
        path = finders.find(name)
        assert path
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        assert "http" not in text and "fetch(" not in text


def test_globe_shows_on_phones_and_lets_the_page_scroll():
    with open(finders.find("banda/auth.css"), encoding="utf-8") as fh:
        css = fh.read()
    assert ".globe, .globe-ripples { display: none; }" not in css  # no longer hidden on phones
    assert "touch-action: pan-y" in css  # swiping up and down still scrolls the page
    with open(finders.find("banda/globe.js"), encoding="utf-8") as fh:
        js = fh.read()
    assert "IntersectionObserver" in js  # stops drawing once scrolled out of view


def test_on_laptops_the_sign_in_window_itself_never_scrolls():
    page = Client().get(reverse("login")).content.decode()
    assert '<body class="auth-page ' in page
    with open(finders.find("banda/auth.css"), encoding="utf-8") as fh:
        css = fh.read()
    laptop = css[css.index("@media (min-width: 1024px)"):]
    assert "body.auth-page { overflow: hidden; }" in laptop  # only the form side scrolls


def test_landing_page_shows_the_light_globe_behind_the_requests_card():
    page = Client().get(reverse("landing")).content.decode()
    assert '<canvas id="globe" class="globe" data-theme="light" data-anchor="#hero-card"' in page
    assert 'id="hero-card"' in page and 'id="globe-ripples"' in page
    assert page.index("banda/globe-land.js") < page.index("banda/globe.js")
    assert "<script>" not in page  # no inline script: the CSP would block it


def test_landing_page_has_a_where_we_work_section_with_its_own_globe():
    page = Client().get(reverse("landing")).content.decode()
    assert 'id="reach"' in page and "Based in Nigeria." in page
    assert '<canvas id="globe-reach" class="globe" data-place="section" data-ripples="globe-reach-ripples"' in page
    assert 'id="globe-reach-ripples"' in page
    assert page.index('id="how"') < page.index('id="reach"') < page.index('id="pricing"')
    assert page.count('class="globe"') == 2  # the hero globe and this one, each started by globe.js
