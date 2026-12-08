"""The public "send me a new code" button on the verify-email page is capped per hour, like
other code sends, and answers the same way whether or not the address has an account."""
from __future__ import annotations

import pytest
from django.core import mail
from django.test import Client

from apps.accounts import codes

from .conftest import make_user

pytestmark = pytest.mark.django_db
URL = "/verify/resend/"


def _visitor(email: str) -> Client:
    client = Client()
    session = client.session
    session["pending_verify_email"] = email
    session.save()
    return client


def _messages(response) -> str:
    return " ".join(str(m) for m in response.context["messages"]) if response.context else ""


def test_sixth_resend_to_one_address_in_an_hour_is_refused():
    make_user("new.person@example.test", email_verified_at=None)
    visitor = _visitor("new.person@example.test")
    for _ in range(codes.SENDS_PER_DESTINATION_PER_HOUR):
        assert "on its way" in _messages(visitor.post(URL, follow=True))
    assert len(mail.outbox) == codes.SENDS_PER_DESTINATION_PER_HOUR
    refused = visitor.post(URL, follow=True)
    assert "Too many codes" in _messages(refused)
    assert len(mail.outbox) == codes.SENDS_PER_DESTINATION_PER_HOUR


def test_unknown_address_gets_the_same_answer_and_the_same_cap():
    visitor = _visitor("nobody@example.test")
    for _ in range(codes.SENDS_PER_DESTINATION_PER_HOUR):
        assert "on its way" in _messages(visitor.post(URL, follow=True))
    assert "Too many codes" in _messages(visitor.post(URL, follow=True))
    assert mail.outbox == []


def test_one_network_is_capped_across_addresses():
    for i in range(codes.SENDS_PER_IP_PER_HOUR):
        _visitor(f"person{i}@example.test").post(URL)
    refused = _visitor("one.more@example.test").post(URL, follow=True)
    assert "Too many codes have been requested from here" in _messages(refused)


def test_without_a_signup_in_the_session_nothing_is_sent():
    Client().post(URL)
    assert mail.outbox == []
