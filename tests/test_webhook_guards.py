"""Payment webhooks refuse oversized messages before reading them, and an address that keeps
sending bad signatures is refused without checking. Correctly signed events still get through."""
from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from django.conf import settings
from django.test import Client

from apps.billing import views_webhook

pytestmark = pytest.mark.django_db
PAYSTACK = "/webhooks/paystack/"
FLUTTERWAVE = "/webhooks/flutterwave/"


def _signed(raw: bytes) -> str:
    return hmac.new(settings.PAYSTACK_WEBHOOK_SECRET.encode(), raw, hashlib.sha512).hexdigest()


def _post(url, raw, ip="203.0.113.7", **headers):
    return Client(REMOTE_ADDR=ip).post(url, raw, content_type="application/json", **headers)


@pytest.mark.parametrize("url", [PAYSTACK, FLUTTERWAVE])
def test_oversized_messages_are_refused_before_the_signature_is_checked(url, monkeypatch):
    checked = []
    monkeypatch.setattr("apps.billing.provider_events._verify_signature", lambda *a, **k: checked.append(1) or True)
    big = b'{"x":"' + b"a" * (views_webhook.MAX_BODY_BYTES + 1) + b'"}'
    assert _post(url, big).status_code == 413
    assert checked == []


@pytest.mark.parametrize("url,header", [(PAYSTACK, "HTTP_X_PAYSTACK_SIGNATURE"), (FLUTTERWAVE, "HTTP_VERIF_HASH")])
def test_repeated_bad_signatures_from_one_address_are_cut_off(url, header):
    raw = b'{"event":"charge.success","data":{}}'
    for _ in range(views_webhook.BAD_SIGNATURES_PER_HOUR):
        assert _post(url, raw, **{header: "wrong"}).status_code == 401
    assert _post(url, raw, **{header: "wrong"}).status_code == 429


def test_a_correctly_signed_event_from_another_address_still_gets_through():
    raw = b'{"event":"charge.success","data":{}}'
    for _ in range(views_webhook.BAD_SIGNATURES_PER_HOUR + 1):
        _post(PAYSTACK, raw, HTTP_X_PAYSTACK_SIGNATURE="wrong")
    good = json.dumps({"event": "subscription.create", "data": {"id": 1}}).encode()
    response = _post(PAYSTACK, good, ip="198.51.100.9", HTTP_X_PAYSTACK_SIGNATURE=_signed(good))
    assert response.status_code not in (401, 413, 429)


def test_a_correct_signature_never_counts_as_bad():
    good = json.dumps({"event": "subscription.create", "data": {"id": 2}}).encode()
    for _ in range(views_webhook.BAD_SIGNATURES_PER_HOUR + 5):
        assert _post(PAYSTACK, good, HTTP_X_PAYSTACK_SIGNATURE=_signed(good)).status_code not in (401, 429)
