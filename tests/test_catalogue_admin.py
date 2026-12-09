"""The staff catalogue decides which services clients can request. Only admins change it, only
the current version of a service changes, and every change is written to the audit log."""

from __future__ import annotations

import pytest
from django.urls import reverse

from apps.accounts.models import StaffRole
from apps.audit.models import AuditEvent
from apps.catalogue import services
from apps.catalogue.models import ServiceState
from apps.core.exceptions import ValidationFailure

from .conftest import login_client, make_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin(db):
    return make_user("admin@example.test", staff_role=StaffRole.ADMIN, mfa=True, is_staff=True)


def _messages(response):
    return " ".join(str(m) for m in response.context["messages"])


def test_publishing_needs_scope_and_deliverables(service_version):
    with pytest.raises(ValidationFailure, match="required"):
        services.publish_version(
            service_version.definition, scope_summary=" ", deliverables_summary="Files"
        )


def test_publishing_replaces_the_current_version(service_version, admin):
    new = services.publish_version(
        service_version.definition,
        scope_summary="New scope",
        deliverables_summary="New files",
        actor=admin,
    )
    service_version.refresh_from_db()
    assert new.version_number == 2 and new.is_current and not service_version.is_current


def test_available_lists_only_current_available_active_services(service_version):
    assert list(services.available_versions()) == [service_version]
    services.set_state(service_version, ServiceState.SCOPING_ONLY, actor=None)
    assert list(services.available_versions()) == []
    assert list(services.submittable_versions()) == [service_version]


def test_state_changes_are_checked_and_audited(service_version, admin):
    with pytest.raises(ValidationFailure, match="Unknown"):
        services.set_state(service_version, "made-up", actor=admin)
    old = service_version
    services.publish_version(
        old.definition, scope_summary="S", deliverables_summary="D", actor=admin
    )
    old.refresh_from_db()
    with pytest.raises(ValidationFailure, match="Only the current version"):
        services.set_state(old, ServiceState.AVAILABLE, actor=admin)


def test_admin_changes_availability_from_the_page(service_version, admin):
    c = login_client(admin)
    assert c.get(reverse("staff-catalogue")).status_code == 200
    url = reverse("staff-catalogue-state", args=[service_version.pk])
    done = c.post(url, {"state": ServiceState.SCOPING_ONLY}, follow=True)
    assert "Logo Refresh is now" in _messages(done)
    service_version.refresh_from_db()
    assert service_version.state == ServiceState.SCOPING_ONLY
    assert AuditEvent.objects.filter(action="catalogue.state_changed").exists()
    assert "Unknown service state" in _messages(c.post(url, {"state": "made-up"}, follow=True))


def test_an_old_or_missing_version_is_not_found(service_version, admin):
    c = login_client(admin)
    services.publish_version(
        service_version.definition, scope_summary="S", deliverables_summary="D"
    )
    response = c.post(
        reverse("staff-catalogue-state", args=[service_version.pk]),
        {"state": ServiceState.AVAILABLE},
        follow=True,
    )
    assert "not found" in _messages(response)


@pytest.mark.parametrize("role", [StaffRole.OPERATIONS, StaffRole.SPECIALIST, StaffRole.FINANCE])
def test_other_staff_cannot_change_the_catalogue(service_version, role):
    staff = make_user(f"{role}@example.test", staff_role=role, mfa=True, is_staff=True)
    c = login_client(staff)
    c.post(
        reverse("staff-catalogue-state", args=[service_version.pk]),
        {"state": ServiceState.UNAVAILABLE},
    )
    service_version.refresh_from_db()
    assert service_version.state == ServiceState.AVAILABLE
    assert c.get(reverse("staff-catalogue")).status_code == 302


def test_clients_cannot_reach_the_staff_catalogue(service_version, owner):
    c = login_client(owner)
    c.post(
        reverse("staff-catalogue-state", args=[service_version.pk]),
        {"state": ServiceState.SCOPING_ONLY},
    )
    service_version.refresh_from_db()
    assert service_version.state == ServiceState.AVAILABLE
