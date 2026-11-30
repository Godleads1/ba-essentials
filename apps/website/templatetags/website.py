from __future__ import annotations

from django import template

from apps.website import images, markup

register = template.Library()


@register.filter
def page_markup(body: str):
    """Render a page body with the safe formatting in apps/website/markup.py."""
    return markup.render(body, images.dimensions(markup.image_ids(body)))


@register.simple_tag
def social_profiles():
    """banda's official social profiles, for the public footers."""
    from apps.website import social

    return social.profiles()


@register.simple_tag
def footer_details():
    """The business details the public footer shows."""
    from django.conf import settings

    return {"support_email": settings.SUPPORT_EMAIL, "legal_name": settings.LEGAL_ENTITY_NAME,
            "legal_description": settings.LEGAL_ENTITY_DESCRIPTION}
