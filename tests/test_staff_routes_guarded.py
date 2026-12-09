"""Every staff operations page refuses signed-out visitors and clients.

Guards against a check being dropped when views move between modules.
"""

from __future__ import annotations

import uuid

import pytest
from django.urls import URLPattern, reverse

from apps.operations import urls as operations_urls

from .conftest import login_client

pytestmark = pytest.mark.django_db


def _paths():
    for pattern in operations_urls.urlpatterns:
        assert isinstance(pattern, URLPattern)
        kwargs = {key: uuid.uuid4() for key in pattern.pattern.converters}
        yield pattern.name, reverse(pattern.name, kwargs=kwargs)


@pytest.mark.parametrize("name,path", list(_paths()))
def test_signed_out_visitors_are_sent_to_sign_in(client, name, path):
    from django.test import Client

    for method in ("get", "post"):
        response = getattr(Client(), method)(path)
        assert response.status_code in (302, 405), (name, method, response.status_code)
        if response.status_code == 302:
            assert "login" in response.url, (name, response.url)


@pytest.mark.parametrize("name,path", list(_paths()))
def test_clients_are_refused(owner, name, path):
    c = login_client(owner)
    for method in ("get", "post"):
        response = getattr(c, method)(path)
        assert response.status_code in (302, 403, 404, 405), (name, method, response.status_code)
        if response.status_code == 302:
            assert not response.url.startswith(path), (name, response.url)
