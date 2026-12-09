"""Renewal edge cases not covered in test_renewals.py: the scheduled command itself, owner-only
choices without a plan, undo rules, downgrade direction, and requests held while a renewal is
unpaid being cancelled when the plan ends."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.billing import renewals
from apps.billing.models import Invoice, InvoiceStatus, Plan, Subscription, SubscriptionStatus
from apps.core.exceptions import ValidationFailure
from apps.tasks.models import Task, TaskStatus

from .test_renewals import _subscribe


@pytest.fixture
def plans(db, organization):
    call_command("seed_plans", stdout=open("/dev/null", "w"))  # noqa: SIM115
    organization.country = "NG"
    organization.save(update_fields=["country"])
    return {p.slug: p for p in Plan.objects.all()}


def _owner(owner):
    return owner.memberships.get()


def _end_unpaid(sub):
    """Run renewals through the period end, grace and the 30-day pause until the plan ends."""
    renewals.run(sub.period_end + timedelta(minutes=1))
    sub.refresh_from_db()
    paused_at = sub.grace_until + timedelta(minutes=1)
    renewals.run(paused_at)
    return renewals.run(paused_at + timedelta(days=30, minutes=1))


def test_the_scheduled_command_reports_counts_and_is_safe_to_repeat(plans, organization, owner, capsys):
    _subscribe(organization, plans["starter"], ends_in=timedelta(hours=20))
    call_command("run_renewals")
    first = capsys.readouterr().out
    assert "reminded 1" in first
    call_command("run_renewals")
    assert "reminded 0" in capsys.readouterr().out
    assert Invoice.objects.filter(organization=organization, status=InvoiceStatus.ISSUED).count() == 1


def test_plan_choices_need_an_active_plan(plans, organization, owner):
    for change in (renewals.cancel_renewal, renewals.undo_cancel, renewals.undo_downgrade):
        with pytest.raises(ValidationFailure, match="no active plan"):
            change(organization, _owner(owner))


def test_saying_you_wont_renew_twice_changes_nothing_the_second_time(plans, organization, owner):
    _subscribe(organization, plans["starter"])
    first = renewals.cancel_renewal(organization, _owner(owner))
    second = renewals.cancel_renewal(organization, _owner(owner))
    assert second.cancel_requested_at == first.cancel_requested_at
    assert AuditEvent.objects.filter(action="billing.renewal_cancelled").count() == 1


def test_undo_is_refused_while_the_account_is_closing(plans, organization, owner):
    _subscribe(organization, plans["starter"])
    renewals.cancel_renewal(organization, _owner(owner))
    type(organization).objects.filter(pk=organization.pk).update(closure_requested_at=timezone.now())
    with pytest.raises(ValidationFailure, match="set to close"):
        renewals.undo_cancel(organization, _owner(owner))


def test_undo_is_refused_once_the_period_has_ended(plans, organization, owner):
    sub = _subscribe(organization, plans["starter"])
    renewals.cancel_renewal(organization, _owner(owner))
    Subscription.objects.filter(pk=sub.pk).update(period_end=timezone.now() - timedelta(hours=1))
    with pytest.raises(ValidationFailure, match="already ended"):
        renewals.undo_cancel(organization, _owner(owner))


@pytest.mark.parametrize("target", ["starter", "growth", "no-such-plan"])
def test_a_downgrade_must_be_to_a_smaller_active_plan(plans, organization, owner, target):
    _subscribe(organization, plans["starter"])
    with pytest.raises(ValidationFailure, match="smaller plan"):
        renewals.schedule_downgrade(organization, _owner(owner), target)


def test_a_scheduled_downgrade_can_be_undone(plans, organization, owner):
    sub = _subscribe(organization, plans["growth"])
    renewals.schedule_downgrade(organization, _owner(owner), "starter")
    renewals.undo_downgrade(organization, _owner(owner))
    sub.refresh_from_db()
    assert sub.next_plan is None
    assert AuditEvent.objects.filter(action="billing.downgrade_cancelled").count() == 1


def test_requests_held_for_an_unpaid_renewal_are_cancelled_when_the_plan_ends(
    plans, organization, owner, make_task, monkeypatch
):
    sub = _subscribe(organization, plans["starter"], ends_in=timedelta(hours=20))
    held = [make_task(organization, owner, title=f"Held {i}") for i in range(2)]
    Task.objects.filter(pk__in=[t.pk for t in held]).update(held_for_renewal=True)

    # The first cancellation fails; the second request must still be cancelled.
    from apps.tasks import transitions

    real = transitions.transition
    failed = []

    def flaky(*, task, **kwargs):
        if not failed:
            failed.append(task.pk)
            raise RuntimeError("synthetic failure")
        return real(task=task, **kwargs)

    monkeypatch.setattr(transitions, "transition", flaky)
    assert _end_unpaid(sub)["ended"] == 1
    statuses = dict(Task.objects.filter(pk__in=[t.pk for t in held]).values_list("pk", "status"))
    assert statuses[failed[0]] != TaskStatus.CANCELLED
    assert [s for pk, s in statuses.items() if pk != failed[0]] == [TaskStatus.CANCELLED]
    sub.refresh_from_db()
    assert sub.status == SubscriptionStatus.CANCELLED


def test_a_paid_renewal_is_left_alone_by_later_runs(plans, organization, owner):
    sub = _subscribe(organization, plans["starter"], ends_in=timedelta(hours=20))
    renewals.run()
    Invoice.objects.filter(organization=organization, status=InvoiceStatus.ISSUED).update(status=InvoiceStatus.PAID)
    counts = renewals.run(sub.period_end - timedelta(hours=1))
    assert counts.get("reminded", 0) == 0 and counts.get("grace", 0) == 0


def test_only_the_owner_can_remove_a_saved_card(plans, organization, owner, member):
    from apps.core.exceptions import PermissionFailure

    with pytest.raises(PermissionFailure, match="Only the business owner"):
        renewals.remove_card(organization, member.memberships.get())
