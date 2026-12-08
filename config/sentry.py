"""Error reports to Sentry, switched on in production only when SENTRY_DSN is set.

Privacy first (Privacy Policy, docs/AI_DEVELOPMENT_GUIDELINES.md): Sentry gets the error, the
page it happened on and an internal user id, never personal data. No cookies, headers, form
or query data, no variable values from the code, no breadcrumbs, and email addresses and long
numbers (phones, codes, cards) are blanked in messages. Errors only: no tracing or replay.
"""
from __future__ import annotations

import re

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
LONG_NUMBER_RE = re.compile(r"\+?\d[\d \-]{4,}\d")  # phone numbers, one-time codes, card numbers


def _blank(text):
    if not isinstance(text, str):
        return text
    return LONG_NUMBER_RE.sub("[number]", EMAIL_RE.sub("[email]", text))


def scrub(event, hint=None):
    """Sentry's before_send: keep only what helps fix the error."""
    request = event.get("request") or {}
    if request:
        event["request"] = {"method": request.get("method"), "url": (request.get("url") or "").split("?")[0]}
    user = event.get("user") or {}
    event["user"] = {"id": str(user["id"])} if user.get("id") else {}
    event.pop("breadcrumbs", None)
    event.pop("extra", None)
    if "message" in event:
        event["message"] = _blank(event["message"])
    logentry = event.get("logentry") or {}
    for key in ("message", "formatted"):
        if key in logentry:
            logentry[key] = _blank(logentry[key])
    logentry.pop("params", None)
    for exception in (event.get("exception") or {}).get("values") or []:
        exception["value"] = _blank(exception.get("value"))
    return event


def init(dsn: str, environment: str) -> None:
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        # Collect as little as possible; scrub() below removes the rest before anything is sent.
        data_collection={"http_bodies": [], "stack_frame_variables": False,
                         "database_query_data": False, "queues": False},
        max_breadcrumbs=0,
        traces_sample_rate=0,
        before_send=scrub,
    )
