"""Minimal Paystack client: start a checkout and confirm a transaction.

Server-side only. The secret key comes from settings (an environment variable)
and is never sent to the browser, logged or stored. Standard library only, so
there is no extra dependency to vet. Tests replace `_request`.
"""
from __future__ import annotations

import logging
import urllib.parse

from django.conf import settings

from apps.core.http import send_json

logger = logging.getLogger("ba.billing")

API_BASE = "https://api.paystack.co"
# Paystack's hosted checkout. A checkout address anywhere else is refused, so a
# tampered or unexpected API answer can't send a client to another site.
CHECKOUT_HOSTS = frozenset({"checkout.paystack.com"})


class PaystackError(Exception):
    """Paystack refused the request or answered with something unusable."""


class PaystackUnavailable(PaystackError):
    """Paystack couldn't be reached. Safe to retry later."""


def _request(method: str, path: str, payload: dict | None = None) -> dict:
    secret = settings.PAYSTACK_SECRET_KEY
    if not secret:
        raise PaystackError("Paystack is not configured.")
    data = send_json(
        API_BASE + path,
        method=method,
        secret=secret,
        payload=payload,
        name="Paystack",
        error=PaystackError,
        unavailable=PaystackUnavailable,
        retry_codes=frozenset({429}),  # rate limited: retry later
    )
    if not isinstance(data, dict) or data.get("status") is not True:
        raise PaystackError("Paystack did not accept the request.")
    result = data.get("data")
    if not isinstance(result, dict):
        raise PaystackError("Paystack sent an incomplete answer.")
    return result


def initialize(
    *, email: str, amount_minor: int, currency: str, reference: str, callback_url: str,
    metadata: dict,
) -> str:
    """Start a hosted checkout and return the address to send the client to."""
    result = _request(
        "POST",
        "/transaction/initialize",
        {
            "email": email,
            "amount": amount_minor,
            "currency": currency,
            "reference": reference,
            "callback_url": callback_url,
            "metadata": metadata,
        },
    )
    url = str(result.get("authorization_url") or "")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in CHECKOUT_HOSTS:
        raise PaystackError("Paystack sent an unexpected checkout address.")
    if result.get("reference") not in (None, reference):
        raise PaystackError("Paystack changed the payment reference.")
    return url


def verify(reference: str) -> dict:
    """Ask Paystack directly what happened to a transaction.

    Returns the fields billing compares against its own record. The webhook
    alone is never enough to activate anything.
    """
    result = _request("GET", "/transaction/verify/" + urllib.parse.quote(reference, safe=""))
    customer = result.get("customer") if isinstance(result.get("customer"), dict) else {}
    authorization = (
        result.get("authorization") if isinstance(result.get("authorization"), dict) else {}
    )
    fee = result.get("fees")
    return {
        "status": str(result.get("status") or ""),
        "reference": str(result.get("reference") or ""),
        "amount": result.get("amount"),
        "currency": str(result.get("currency") or ""),
        "email": str(customer.get("email") or ""),
        # What Paystack kept, and where the card was issued (foreign cards cost more).
        "fees": fee if isinstance(fee, int) and not isinstance(fee, bool) else None,
        "card_country": str(authorization.get("country_code") or "")[:2],
        # A reusable card permission for renewals (Terms 5.5.3). Kept only server-side.
        "card": {
            "token": str(authorization.get("authorization_code") or ""),
            "reusable": authorization.get("reusable") is True,
            "last4": str(authorization.get("last4") or "")[-4:],
            "brand": str(authorization.get("brand") or authorization.get("card_type") or "")[:32].strip().title(),
            "exp_month": _int_or_none(authorization.get("exp_month")),
            "exp_year": _int_or_none(authorization.get("exp_year")),
            "bank": str(authorization.get("bank") or "")[:80],
        },
    }


def _int_or_none(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


