"""Official social profiles shown in the public footers, from the same SEO_SAME_AS setting
that tells search engines about them (apps/website/seo.py), so the two never disagree.

Only profiles on the networks below are shown; anything else in the setting (such as the
Google Business Profile search link) stays in the structured data only.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from django.conf import settings

# Host -> name shown to visitors, in the order they appear.
NETWORKS = {
    "linkedin.com": "LinkedIn",
    "instagram.com": "Instagram",
    "facebook.com": "Facebook",
    "x.com": "X",
    "twitter.com": "X",
    "tiktok.com": "TikTok",
    "youtube.com": "YouTube",
}
ORDER = ["LinkedIn", "Instagram", "Facebook", "X", "TikTok", "YouTube"]


def profiles() -> list[dict]:
    found: dict[str, str] = {}
    for url in settings.SEO_SAME_AS:
        parts = urlsplit(url.strip())
        if parts.scheme != "https":
            continue
        host = parts.hostname or ""
        host = host.removeprefix("www.")
        name = NETWORKS.get(host)
        if name and name not in found:
            found[name] = url.strip()
    return [{"name": name, "url": found[name]} for name in ORDER if name in found]
