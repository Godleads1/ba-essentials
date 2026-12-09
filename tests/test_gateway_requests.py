"""How the Paystack and Flutterwave clients turn network answers into errors.

"Unavailable" means try again later; a plain error means the provider refused. Billing retries
only the first, so each answer must land on the right side. Only urlopen is replaced.
"""

from __future__ import annotations

import io
import json
import urllib.error
from unittest import mock

import pytest

from apps.billing import flutterwave, paystack

# conftest swaps _request for a fake; keep the real ones, captured at import.
REAL = {"paystack": paystack._request, "flutterwave": flutterwave._request}
MODULES = {"paystack": paystack, "flutterwave": flutterwave}
OK = {"paystack": {"status": True}, "flutterwave": {"status": "success"}}


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _keys(settings):
    settings.PAYSTACK_SECRET_KEY = "sk_test_synthetic"
    settings.FLUTTERWAVE_SECRET_KEY = "FLWSECK_TEST-synthetic"


def _call(name, *, body=None, raises=None):
    def fake_urlopen(request, timeout=None):
        assert timeout == 15 and request.full_url.startswith(MODULES[name].API_BASE)
        if raises:
            raise raises
        return _Response(body if isinstance(body, bytes) else json.dumps(body).encode())

    with mock.patch("urllib.request.urlopen", fake_urlopen):
        return REAL[name]("POST", "/x", {"amount": 1})


def _http(code):
    return urllib.error.HTTPError("https://example.test", code, "x", {}, None)


@pytest.mark.parametrize("name", ["paystack", "flutterwave"])
def test_a_good_answer_returns_its_data(name):
    assert _call(name, body={**OK[name], "data": {"id": 7}}) == {"id": 7}


@pytest.mark.parametrize("name", ["paystack", "flutterwave"])
@pytest.mark.parametrize(
    "raises",
    [_http(500), _http(503), urllib.error.URLError("down"), TimeoutError(), OSError()],
)
def test_temporary_failures_are_unavailable(name, raises):
    module = MODULES[name]
    unavailable = module.PaystackUnavailable if name == "paystack" else module.FlutterwaveUnavailable
    with pytest.raises(unavailable):
        _call(name, raises=raises)


def test_rate_limiting_is_temporary_for_flutterwave_only():
    with pytest.raises(flutterwave.FlutterwaveUnavailable):
        _call("flutterwave", raises=_http(429))
    with pytest.raises(paystack.PaystackError) as caught:
        _call("paystack", raises=_http(429))
    assert not isinstance(caught.value, paystack.PaystackUnavailable)


@pytest.mark.parametrize("name", ["paystack", "flutterwave"])
@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"raises": _http(400)}, "returned 400"),
        ({"body": b"\xff not json"}, "unreadable answer"),
        ({"body": {"status": False}}, "did not accept"),
        ({"body": ["a", "list"]}, "did not accept"),
    ],
)
def test_refusals_are_permanent_errors(name, kwargs, message):
    error = paystack.PaystackError if name == "paystack" else flutterwave.FlutterwaveError
    unavailable = (
        paystack.PaystackUnavailable if name == "paystack" else flutterwave.FlutterwaveUnavailable
    )
    with pytest.raises(error, match=message) as caught:
        _call(name, **kwargs)
    assert not isinstance(caught.value, unavailable)


def test_an_answer_without_data_is_refused():
    with pytest.raises(paystack.PaystackError, match="incomplete answer"):
        _call("paystack", body={"status": True, "data": None})
    with pytest.raises(flutterwave.FlutterwaveError, match="sent no data"):
        _call("flutterwave", body={"status": "success"})


def test_a_missing_key_never_calls_out(settings):
    settings.PAYSTACK_SECRET_KEY = ""
    settings.FLUTTERWAVE_SECRET_KEY = ""
    with mock.patch("urllib.request.urlopen") as urlopen:
        with pytest.raises(paystack.PaystackError, match="not configured"):
            REAL["paystack"]("GET", "/x")
        with pytest.raises(flutterwave.FlutterwaveError, match="not configured"):
            REAL["flutterwave"]("GET", "/x")
    urlopen.assert_not_called()


@pytest.mark.parametrize("name", ["paystack", "flutterwave"])
def test_the_request_carries_the_key_and_json(name):
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["request"] = request
        return _Response(json.dumps({**OK[name], "data": {}}).encode())

    with mock.patch("urllib.request.urlopen", fake_urlopen):
        REAL[name]("POST", "/x", {"amount": 1})
    request = seen["request"]
    assert request.get_method() == "POST" and json.loads(request.data) == {"amount": 1}
    assert request.get_header("Authorization").startswith("Bearer ")
    assert request.get_header("Content-type") == "application/json"


def test_the_shared_sender_refuses_anything_but_https():
    from apps.core.http import send_json

    with (
        mock.patch("urllib.request.urlopen") as urlopen,
        pytest.raises(paystack.PaystackError, match="https"),
    ):
        send_json(
            "file:///etc/passwd",
            method="GET",
            secret="k",
            payload=None,
            name="Paystack",
            error=paystack.PaystackError,
            unavailable=paystack.PaystackUnavailable,
        )
    urlopen.assert_not_called()
