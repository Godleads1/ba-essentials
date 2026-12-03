"""Telling the client when we need something from them on a request.

"Needs information" stops the work until the client answers, so the people who can
answer (whoever sent the request, and the business owners) hear about it everywhere:

- in the app (a notification),
- by email, always (not only when "request updates by email" is on),
- by text message, to a confirmed phone number,
- on WhatsApp, to the same number, once a WhatsApp Business template is set up in Termii.

Texts and WhatsApp go through the outbox, so a slow or failing provider never holds up
staff, and the usual limits (Nigerian numbers only, site-wide caps, the pause switch)
apply. No channel carries the question itself, only the reference and a link: messages
can be read on lock screens and shared phones.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.urls import reverse

logger = logging.getLogger("ba.tasks")


def needs_information(task) -> None:
    from apps.accounts import termii
    from apps.communications.models import NotificationKind
    from apps.communications.services import _client_recipients, notify
    from apps.core.models import OutboxEvent

    people = [u for u in _client_recipients(task) if u.is_client_account]
    title = f"We need more information on {task.reference}"
    notify(people, organization_id=task.organization_id, kind=NotificationKind.TASK_MESSAGE, title=title,
           task=task, email_updates=False)

    link = settings.APP_BASE_URL.rstrip("/") + reverse("task-detail", args=[task.pk])
    events = []
    for person in people:
        if person.email and person.email_verified:
            events.append(OutboxEvent(topic=OutboxEvent.Topic.EMAIL, payload={
                "to": [person.email],
                "subject": f"B&A Essentials: {title}",
                "body": (f"Hello {person.full_name or ''},\n\n"
                         f"To carry on with your request {task.reference} ({task.title}), we need a little more "
                         "information from you. Work is paused until you reply.\n\n"
                         f"See our question and answer it here: {link}\n\n"
                         "B & A Essentials"),
            }))
        if not person.phone_verified or not termii.country_allowed(person.phone):
            continue
        text = (f"B&A Essentials: we need more information on your request {task.reference}. "
                f"Please reply here: {link}")
        if termii.sms_enabled():
            events.append(OutboxEvent(topic=OutboxEvent.Topic.TEXT,
                                      payload={"to": person.phone, "text": text, "channel": "sms"}))
        if termii.whatsapp_notices_enabled():
            events.append(OutboxEvent(topic=OutboxEvent.Topic.TEXT,
                                      payload={"to": person.phone, "text": text, "channel": "whatsapp"}))
    if events:
        OutboxEvent.objects.bulk_create(events)
    logger.info("needs_information_alerts task=%s people=%s messages=%s", task.pk, len(people), len(events))
