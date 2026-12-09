"""A refused action on a request page goes back to that request with the reason, never a server
error. Before the fix these handlers redirected to a page name that needs the request's id, so
every refusal raised NoReverseMatch (HTTP 500)."""
from __future__ import annotations

import pytest
from django.urls import reverse

from .conftest import login_client
from .test_client_files_messages_support import _deliver

pytestmark = pytest.mark.django_db


def _version_id(task):
    from apps.reviews.models import DeliverableVersion

    return str(DeliverableVersion.objects.get(deliverable__task=task).pk)


def _back_with_reason(response, url):
    assert response.status_code == 200
    assert response.redirect_chain[-1][0] == url
    assert [m for m in response.context["messages"] if m.level_tag == "error"]


def test_answering_when_nothing_was_asked(submitted_task, owner):
    url = reverse("task-detail", args=[submitted_task.pk])
    response = login_client(owner).post(reverse("task-provide-information", args=[submitted_task.pk]),
                                        {"information": ""}, follow=True)
    _back_with_reason(response, url)


def test_cancelling_a_request_twice(submitted_task, owner):
    c = login_client(owner)
    cancel = reverse("task-cancel", args=[submitted_task.pk])
    c.post(cancel, {"reason": "No longer needed."})
    _back_with_reason(c.post(cancel, {"reason": "Again."}, follow=True),
                      reverse("task-detail", args=[submitted_task.pk]))


def test_deciding_on_a_deliverable_before_delivery(submitted_task, owner):
    _deliver(submitted_task, owner)
    response = login_client(owner).post(reverse("deliverable-decide", args=[submitted_task.pk]),
                                        {"version_id": _version_id(submitted_task), "decision": "accept"},
                                        follow=True)
    _back_with_reason(response, reverse("task-detail", args=[submitted_task.pk]))


def test_releasing_before_approval(submitted_task, owner, ops_user):
    _deliver(submitted_task, owner)
    response = login_client(ops_user).post(reverse("staff-release", args=[submitted_task.pk]),
                                           {"version_id": _version_id(submitted_task)}, follow=True)
    _back_with_reason(response, reverse("staff-task-detail", args=[submitted_task.pk]))
