"""Social profile links in the public footers come from SEO_SAME_AS, the same setting search engines read."""
from __future__ import annotations

import pytest
from django.test import Client

from apps.website import social

pytestmark = pytest.mark.django_db

LINKS = [
    "https://www.linkedin.com/company/bandaessentials/",
    "https://www.instagram.com/bandaessentials/",
    "https://www.facebook.com/bandaessentials",
    "https://x.com/bandaessentials",
    "https://www.google.com/search?kgmid=/g/11_0pxw8n0",
]


def test_known_networks_only_in_a_fixed_order(settings):
    settings.SEO_SAME_AS = list(reversed(LINKS)) + ["http://www.tiktok.com/@x", "https://evil.test/linkedin"]
    assert [p["name"] for p in social.profiles()] == ["LinkedIn", "Instagram", "Facebook", "X"]
    assert all(p["url"].startswith("https://") for p in social.profiles())


@pytest.mark.parametrize("path", ["/", "/services/", "/contact/"])
def test_footers_show_the_profiles(settings, path):
    settings.SEO_SAME_AS = LINKS
    page = Client().get(path).content.decode()
    assert "banda on social media" in page
    for url in LINKS[:4]:
        assert f'href="{url}" target="_blank" rel="me noopener"' in page
    assert 'href="https://www.google.com/search?kgmid' not in page   # structured data only, not a footer link


def test_nothing_shows_without_profiles(settings):
    settings.SEO_SAME_AS = []
    assert "banda on social media" not in Client().get("/").content.decode()
