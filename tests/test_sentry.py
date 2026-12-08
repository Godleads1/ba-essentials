"""Sentry error reports carry the error and where it happened, never personal data."""
from __future__ import annotations

import pytest
import sentry_sdk
from sentry_sdk.transport import Transport

from config import sentry


class Capture(Transport):
    def __init__(self, options=None):
        super().__init__(options)
        self.events = []

    def capture_envelope(self, envelope):
        self.events += [item.payload.json for item in envelope.items if item.type == "event"]


@pytest.fixture
def reported(monkeypatch):
    """Run config.sentry.init with a transport that keeps events here instead of sending them."""
    transport = Capture()
    real_init = sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **opts: real_init(transport=transport, **opts))
    sentry.init("https://public@sentry.example.test/1", "test")
    yield transport.events
    real_init()  # switch Sentry off again for the other tests


def test_scrub_keeps_only_method_path_and_user_id():
    event = {
        "request": {"method": "POST", "url": "https://bandaessentials.com/login/?next=/app/&email=a@b.co",
                    "data": {"password": "hunter2"}, "cookies": {"sessionid": "abc"},
                    "headers": {"Authorization": "Bearer x"}, "query_string": "email=a@b.co"},
        "user": {"id": 42, "email": "person@example.test", "ip_address": "203.0.113.7"},
        "breadcrumbs": {"values": [{"message": "SELECT * FROM accounts_user WHERE email='x@y.z'"}]},
        "extra": {"phone": "+2348031234567"},
        "message": "Could not reach person@example.test on +234 803 123 4567",
        "logentry": {"message": "code %s for %s", "params": ["123456", "a@b.co"]},
        "exception": {"values": [{"type": "ValueError", "value": "bad code 654321 for x@y.z"}]},
    }
    out = sentry.scrub(event)
    assert out["request"] == {"method": "POST", "url": "https://bandaessentials.com/login/"}
    assert out["user"] == {"id": "42"}
    assert "breadcrumbs" not in out and "extra" not in out
    assert out["message"] == "Could not reach [email] on [number]"
    assert "params" not in out["logentry"]
    assert out["exception"]["values"][0]["value"] == "bad code [number] for [email]"


def test_an_anonymous_error_has_no_user():
    assert sentry.scrub({"user": {"ip_address": "203.0.113.7"}})["user"] == {}


def test_a_real_error_report_is_scrubbed_and_has_no_variables(reported):
    def sign_in(password, email):
        raise ValueError(f"no account for {email}")

    try:
        sign_in("hunter" + "2", "person" + "@example.test")  # built here so the values aren't in the source
    except ValueError:
        sentry_sdk.capture_exception()
    sentry_sdk.flush()
    assert len(reported) == 1
    text = str(reported[0])
    assert "person@example.test" not in text and "hunter2" not in text
    assert "no account for [email]" in text
    frames = reported[0]["exception"]["values"][0]["stacktrace"]["frames"]
    assert all("vars" not in frame for frame in frames)


def test_sentry_stays_off_without_a_dsn():
    assert sentry_sdk.get_client().dsn is None
