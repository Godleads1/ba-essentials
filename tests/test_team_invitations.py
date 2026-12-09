"""Client team invitations decide who can see a business's requests, files and invoices, so each
rule is tested: only owners invite or remove, an invitation works once, only for the address it
was sent to, only before it expires or is revoked, and a business always keeps an owner."""

from __future__ import annotations

import re
import uuid
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.core.exceptions import PermissionFailure, ValidationFailure
from apps.organizations import services
from apps.organizations.models import Invitation, Membership, MembershipRole

from .conftest import login_client, make_user

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("subscription")]


def _token(link):
    return re.search(r"/invite/([^/]+)/", link).group(1)


def _messages(response):
    return " ".join(str(m) for m in response.context["messages"]) if response.context else ""


# ---------- the rules ----------


def test_an_owner_invites_by_email_and_the_link_is_emailed(organization, owner):
    invitation, link = services.invite_member(organization, owner, "  New.Person@Example.test ")
    assert (
        invitation.email == "new.person@example.test" and invitation.role == MembershipRole.MEMBER
    )
    assert invitation.token_hash != _token(link)  # only a hash is stored
    assert mail.outbox[-1].to == ["new.person@example.test"] and link in mail.outbox[-1].body
    assert AuditEvent.objects.filter(action="organization.invitation_sent").count() == 1


@pytest.mark.parametrize(
    "email,role,message",
    [
        ("", MembershipRole.MEMBER, "Enter an email"),
        ("x@example.test", MembershipRole.OWNER, "Ownership transfer"),
        ("member@example.test", MembershipRole.MEMBER, "already a member"),
    ],
)
def test_invitations_that_are_refused(organization, owner, member, email, role, message):
    with pytest.raises(ValidationFailure, match=message):
        services.invite_member(organization, owner, email, role)


def test_only_owners_can_invite_or_revoke(organization, owner, member):
    invitation, _ = services.invite_member(organization, owner, "new@example.test")
    with pytest.raises(PermissionFailure):
        services.invite_member(organization, member, "another@example.test")
    with pytest.raises(PermissionFailure):
        services.revoke_invitation(organization, invitation.pk, member)


def test_inviting_again_replaces_the_old_link(organization, owner):
    first, first_link = services.invite_member(organization, owner, "new@example.test")
    services.invite_member(organization, owner, "new@example.test")
    first.refresh_from_db()
    assert first.revoked_at is not None
    invitee = make_user("new@example.test")
    with pytest.raises(ValidationFailure, match="no longer valid"):
        services.accept_invitation(invitee, _token(first_link))


def test_accepting_joins_once_and_only_for_the_invited_address(organization, owner):
    _, link = services.invite_member(organization, owner, "new@example.test")
    stranger = make_user("stranger@example.test")
    with pytest.raises(ValidationFailure, match="different email address"):
        services.accept_invitation(stranger, _token(link))
    invitee = make_user("new@example.test")
    membership = services.accept_invitation(invitee, _token(link))
    assert membership.organization == organization and membership.role == MembershipRole.MEMBER
    with pytest.raises(ValidationFailure, match="no longer valid"):
        services.accept_invitation(invitee, _token(link))
    assert not Membership.objects.filter(user=stranger).exists()


def test_unverified_expired_revoked_and_made_up_links_are_refused(organization, owner):
    unverified = make_user("new@example.test", email_verified_at=None)
    _, link = services.invite_member(organization, owner, "new@example.test")
    with pytest.raises(ValidationFailure, match="Verify your email"):
        services.accept_invitation(unverified, _token(link))
    verified = make_user("other.new@example.test")
    with pytest.raises(ValidationFailure, match="no longer valid"):
        services.accept_invitation(verified, "made-up-token")

    invitation2, link2 = services.invite_member(organization, owner, "other.new@example.test")
    Invitation.objects.filter(pk=invitation2.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    with pytest.raises(ValidationFailure, match="no longer valid"):
        services.accept_invitation(verified, _token(link2))

    invitation3, link3 = services.invite_member(organization, owner, "other.new@example.test")
    services.revoke_invitation(organization, invitation3.pk, owner)
    with pytest.raises(ValidationFailure, match="no longer valid"):
        services.accept_invitation(verified, _token(link3))
    with pytest.raises(ValidationFailure, match="cannot be revoked"):
        services.revoke_invitation(organization, uuid.uuid4(), owner)


def test_an_owner_cannot_revoke_another_business_invitation(
    organization, owner, other_organization, other_owner
):
    theirs, _ = services.invite_member(other_organization, other_owner, "new@example.test")
    with pytest.raises(ValidationFailure, match="cannot be revoked"):
        services.revoke_invitation(organization, theirs.pk, owner)
    theirs.refresh_from_db()
    assert theirs.revoked_at is None


def test_removing_members_keeps_an_owner_and_not_yourself(organization, owner, member):
    with pytest.raises(ValidationFailure, match="yourself"):
        services.remove_member(organization, owner.memberships.get(), owner)
    second_owner = make_user("second.owner@example.test")
    Membership.objects.create(
        organization=organization, user=second_owner, role=MembershipRole.OWNER
    )
    services.remove_member(organization, member.memberships.get(), owner)
    assert not Membership.objects.filter(user=member).exists()
    with pytest.raises(PermissionFailure):
        services.remove_member(organization, owner.memberships.get(), make_member(organization))


def make_member(organization):
    user = make_user("plain.member@example.test")
    Membership.objects.create(organization=organization, user=user, role=MembershipRole.MEMBER)
    return user


# ---------- the pages ----------


def test_team_page_invite_revoke_and_remove(organization, owner, member):
    c = login_client(owner)
    page = c.post(reverse("team-invite"), {"email": "new@example.test"}, follow=True)
    assert "Invitation sent to new@example.test" in _messages(page)
    invitation = Invitation.objects.get(email="new@example.test")
    assert "Invitation revoked" in _messages(
        c.post(reverse("team-invitation-revoke", args=[invitation.pk]), follow=True)
    )
    assert "Enter a valid email" in _messages(
        c.post(reverse("team-invite"), {"email": "not-an-email"}, follow=True)
    )
    assert "already a member" in _messages(
        c.post(reverse("team-invite"), {"email": "member@example.test"}, follow=True)
    )
    removed = c.post(reverse("team-member-remove", args=[member.memberships.get().pk]), follow=True)
    assert "Member removed" in _messages(removed)
    refused = c.post(reverse("team-member-remove", args=[owner.memberships.get().pk]), follow=True)
    assert "yourself" in _messages(refused) and Membership.objects.filter(user=owner).exists()


def test_members_cannot_change_the_team(organization, owner, member):
    c = login_client(member)
    invitation, _ = services.invite_member(organization, owner, "new@example.test")
    for url, data in (
        (reverse("team-invite"), {"email": "x@example.test"}),
        (reverse("team-invitation-revoke", args=[invitation.pk]), {}),
        (reverse("team-member-remove", args=[owner.memberships.get().pk]), {}),
    ):
        assert "Only the business owner" in _messages(c.post(url, data, follow=True))
    invitation.refresh_from_db()
    assert invitation.revoked_at is None and Membership.objects.filter(user=owner).exists()


def test_another_business_member_cannot_be_removed(organization, owner, other_owner):
    response = login_client(owner).post(
        reverse("team-member-remove", args=[other_owner.memberships.get().pk])
    )
    assert response.status_code == 404


def test_the_invitation_page(organization, owner):
    _, link = services.invite_member(organization, owner, "new@example.test")
    path = reverse("invitation-accept", args=[_token(link)])
    from django.test import Client

    signed_out = Client().get(path)
    assert signed_out.status_code == 302 and signed_out.url.startswith("/login/?next=/invite/")

    unverified = make_user("new@example.test", email_verified_at=None)
    assert login_client(unverified).get(path).url == reverse("verify-email")
    unverified.email_verified_at = timezone.now()
    unverified.save(update_fields=["email_verified_at"])

    invitee = login_client(unverified)
    assert invitee.get(path).context["valid"] is True
    joined = invitee.post(path, follow=True)
    assert "You joined Synthetic Studio" in _messages(joined)
    assert invitee.get(path).context["valid"] is False
    assert "no longer valid" in _messages(invitee.post(path, follow=True))


def test_an_expired_invitation_page_says_so(organization, owner):
    invitation, link = services.invite_member(organization, owner, "new@example.test")
    Invitation.objects.filter(pk=invitation.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    page = login_client(make_user("new@example.test")).get(
        reverse("invitation-accept", args=[_token(link)])
    )
    assert page.context["valid"] is False


def test_switching_business_only_to_your_own(organization, owner, other_organization):
    c = login_client(owner)
    response = c.post(reverse("switch-organization", args=[other_organization.pk]), follow=True)
    assert "do not have access" in _messages(response)
    assert c.session.get("organization_id") != str(other_organization.pk)
