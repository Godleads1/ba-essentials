from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import StaffRole, User
from apps.accounts.permissions import MESSAGES_REVIEW, SUPPORT_HANDLE, has_perm
from apps.audit import services as audit_service
from apps.core.exceptions import PermissionFailure, ValidationFailure
from apps.core.sequences import next_value
from apps.organizations.models import Membership, MembershipRole
from apps.tasks.access import can_view_task
from apps.tasks.models import TaskStatus

from . import screening
from .models import (
    AuthorRole,
    MessageRevision,
    Notification,
    NotificationKind,
    ReviewStatus,
    SupportPriority,
    SupportTicket,
    SupportTicketStatus,
    TaskMessage,
    TicketMessage,
)

MAX_MESSAGE_LENGTH = 4000


def _staff_actor(user) -> bool:
    return bool(getattr(user, "staff_role", ""))


def _actor_name(user) -> str:
    """Kept on each message. A client without a name is "Client", never their email address:
    specialists read these threads and don't need clients' contact details."""
    name = (getattr(user, "full_name", "") or "").strip()
    if name:
        return name[:150]
    return (getattr(user, "email", "") or "")[:150] if _staff_actor(user) else "Client"


def _clean_body(body: str) -> str:
    text = (body or "").strip()
    if not text:
        raise ValidationFailure("Write a message before sending.")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise ValidationFailure("That message is too long.")
    return text


def _client_recipients(task) -> list[User]:
    users = {
        membership.user
        for membership in Membership.objects.filter(
            organization_id=task.organization_id,
            role=MembershipRole.OWNER,
            user__is_active=True,
        ).select_related("user")
    }
    if task.created_by is not None and task.created_by.is_active:
        users.add(task.created_by)
    return list(users)


def _task_staff_recipients(task) -> list[User]:
    assignment = task.active_assignment
    if assignment is not None:
        return [assignment.specialist]
    return list(
        User.objects.filter(staff_role=StaffRole.OPERATIONS, is_active=True)
    )


def _support_recipients() -> list[User]:
    return list(
        User.objects.filter(
            staff_role__in=[StaffRole.SUPPORT, StaffRole.OPERATIONS, StaffRole.ADMIN],
            is_active=True,
        )
    )


def _ticket_client_recipients(ticket) -> list[User]:
    users = {
        membership.user
        for membership in Membership.objects.filter(
            organization_id=ticket.organization_id,
            role=MembershipRole.OWNER,
            user__is_active=True,
        ).select_related("user")
    }
    if ticket.created_by is not None and ticket.created_by.is_active:
        users.add(ticket.created_by)
    return list(users)


def notify(
    users,
    *,
    organization_id=None,
    kind: str,
    title: str,
    task=None,
    ticket=None,
    exclude=None,
    email_updates: bool = True,
) -> None:
    exclude_id = getattr(exclude, "pk", None)
    seen: set = set()
    rows = []
    for user in users:
        if user is None or not user.is_active or user.pk in seen:
            continue
        if exclude_id is not None and user.pk == exclude_id:
            continue
        seen.add(user.pk)
        rows.append(
            Notification(
                user=user,
                organization_id=organization_id,
                kind=kind,
                title=title[:160],
                task=task,
                ticket=ticket,
            )
        )
    if rows:
        Notification.objects.bulk_create(rows)
        if email_updates:
            _email_updates(rows, kind)


def _email_updates(rows, kind: str) -> None:
    """Clients who want request updates by email get one per notification.

    The email names the reference only (like the notification title), never the
    message or file, and links to the app. Billing notices have their own emails.
    """
    from django.conf import settings

    from apps.core.models import OutboxEvent

    if kind == NotificationKind.BILLING:
        return
    link = f"{settings.APP_BASE_URL.rstrip('/')}/app/notifications/"
    events = [
        OutboxEvent(
            topic=OutboxEvent.Topic.EMAIL,
            payload={
                "to": [n.user.email],
                "subject": f"B&A Essentials: {n.title}"[:200],
                "body": (
                    f"Hello {n.user.full_name or ''},\n\n{n.title}.\n\n"
                    f"Sign in to see it: {link}\n\n"
                    "You get these because request updates by email are on. "
                    f"Turn them off in Profile & security: {settings.APP_BASE_URL.rstrip('/')}/app/security/#contact\n"
                ),
            },
        )
        for n in rows
        if n.user.is_client_account and n.user.updates_by_email and n.user.email_verified and n.user.email
    ]
    if events:
        OutboxEvent.objects.bulk_create(events)


@transaction.atomic
def post_task_message(*, task, author, body: str, internal: bool = False) -> TaskMessage:
    if not can_view_task(author, task):
        raise PermissionFailure("You cannot access that request.")
    staff = _staff_actor(author)
    internal = bool(internal)
    if internal and not staff:
        raise PermissionFailure("Internal notes are only available to staff.")
    if not staff and task.status == TaskStatus.CANCELLED:
        raise ValidationFailure("This request is closed. Start a new request instead.")

    text = _clean_body(body)
    review, reasons = _screen(text, staff=staff, internal=internal)
    message = TaskMessage.objects.create(
        task=task,
        organization_id=task.organization_id,
        author=author,
        author_name=_actor_name(author),
        author_role=AuthorRole.STAFF if staff else AuthorRole.CLIENT,
        body=text,
        is_internal=internal or review == ReviewStatus.HELD,
        review_status=review,
        review_reason=screening.describe(reasons),
    )
    audit_service.record(
        action="message.posted",
        actor=author,
        organization_id=task.organization_id,
        resource_type="task",
        resource_id=str(task.pk),
        metadata={"message_id": str(message.pk), "internal": internal, **({"review": review} if review else {})},
    )
    if review:
        _record_review_needed(message)
    if not internal and review != ReviewStatus.HELD:
        _announce_task_message(message, task, staff=staff)
    return message


def _announce_task_message(message: TaskMessage, task, *, staff: bool) -> None:
    if staff:
        notify(
            _client_recipients(task),
            organization_id=task.organization_id,
            kind=NotificationKind.TASK_MESSAGE,
            title=f"New message on {task.reference}",
            task=task,
            exclude=message.author,
        )
    else:
        notify(
            _task_staff_recipients(task),
            organization_id=task.organization_id,
            kind=NotificationKind.TASK_MESSAGE,
            title=f"Client replied on {task.reference}",
            task=task,
            exclude=message.author,
        )


@transaction.atomic
def create_ticket(
    *,
    organization,
    author,
    subject: str,
    body: str,
    priority: str = SupportPriority.MEDIUM,
) -> SupportTicket:
    subject = (subject or "").strip()
    if len(subject) < 5:
        raise ValidationFailure("Give the ticket a clearer subject.")
    if len(subject) > 160:
        raise ValidationFailure("That subject is too long.")
    if priority not in SupportPriority.values:
        raise ValidationFailure("Choose a valid priority.")
    if not Membership.objects.filter(organization=organization, user=author).exists():
        raise PermissionFailure("You cannot open a ticket for that organization.")

    from apps.organizations.account_manager import manager_for
    from apps.organizations.models import Organization

    # Read fresh: the manager may have changed since this organization was loaded.
    manager = manager_for(Organization.objects.select_related("account_manager").get(pk=organization.pk))
    from .service_levels import plan_rank, reply_due

    now = timezone.now()
    rank = plan_rank(organization)
    ticket = SupportTicket.objects.create(
        reference=f"SUP-{next_value('support.reference', start=1000)}",
        organization=organization,
        created_by=author,
        subject=subject,
        priority=priority,
        last_message_at=now,
        assigned_to=manager,
        plan_rank=rank,
        reply_due_at=reply_due(now, rank),
    )
    TicketMessage.objects.create(
        ticket=ticket,
        author=author,
        author_name=_actor_name(author),
        author_role=AuthorRole.CLIENT,
        body=_clean_body(body),
    )
    audit_service.record(
        action="support.opened",
        actor=author,
        organization_id=organization.pk,
        resource_type="support_ticket",
        resource_id=str(ticket.pk),
        metadata={"reference": ticket.reference},
    )
    notify(
        ([manager] if manager else []) + _support_recipients(),
        organization_id=organization.pk,
        kind=NotificationKind.SUPPORT,
        title=f"New support ticket {ticket.reference}",
        ticket=ticket,
        exclude=author,
    )
    return ticket


@transaction.atomic
def post_ticket_message(
    *, ticket: SupportTicket, author, body: str, internal: bool = False
) -> TicketMessage:
    staff = _staff_actor(author)
    internal = bool(internal)
    if staff:
        if not has_perm(author, SUPPORT_HANDLE):
            raise PermissionFailure("You cannot access that ticket.")
        if not internal and ticket.status == SupportTicketStatus.CLOSED:
            raise ValidationFailure("Reopen the ticket before replying to the client.")
    else:
        if not Membership.objects.filter(
            organization_id=ticket.organization_id, user=author
        ).exists():
            raise PermissionFailure("You cannot access that ticket.")
        if internal:
            raise PermissionFailure("Internal notes are only available to staff.")
        if ticket.status == SupportTicketStatus.CLOSED:
            raise ValidationFailure("This ticket is closed. Open a new one instead.")

    text = _clean_body(body)
    review, reasons = _screen(text, staff=staff, internal=internal)
    message = TicketMessage.objects.create(
        ticket=ticket,
        author=author,
        author_name=_actor_name(author),
        author_role=AuthorRole.STAFF if staff else AuthorRole.CLIENT,
        body=text,
        is_internal=internal or review == ReviewStatus.HELD,
        review_status=review,
        review_reason=screening.describe(reasons),
    )
    held = review == ReviewStatus.HELD
    if not held:  # a held reply changes nothing on the ticket until it is approved and sent
        _ticket_reply_effects(ticket, message, staff=staff, internal=internal)

    audit_service.record(
        action="support.replied",
        actor=author,
        organization_id=ticket.organization_id,
        resource_type="support_ticket",
        resource_id=str(ticket.pk),
        metadata={"message_id": str(message.pk), "internal": internal, **({"review": review} if review else {})},
    )
    if review:
        _record_review_needed(message)
    if not internal and not held:
        _announce_ticket_message(message, ticket, staff=staff)
    return message


def _ticket_reply_effects(ticket: SupportTicket, message: TicketMessage, *, staff: bool, internal: bool) -> None:
    """What a message does to its ticket: the clock, the status and the first reply."""
    ticket.last_message_at = timezone.now()
    update_fields = ["last_message_at", "updated_at"]
    if staff and not internal and ticket.status == SupportTicketStatus.OPEN:
        ticket.status = SupportTicketStatus.PENDING
        update_fields.append("status")
    if staff and not internal and ticket.first_reply_at is None:
        # The reply target counts until the client hears from a person, not an internal note.
        ticket.first_reply_at = timezone.now()
        update_fields.append("first_reply_at")
    if not staff and ticket.status in (
        SupportTicketStatus.PENDING,
        SupportTicketStatus.RESOLVED,
    ):
        ticket.status = SupportTicketStatus.OPEN
        ticket.resolved_at = None
        update_fields.extend(["status", "resolved_at"])
    ticket.save(update_fields=update_fields)


def _announce_ticket_message(message: TicketMessage, ticket: SupportTicket, *, staff: bool) -> None:
    recipients = (
        _ticket_client_recipients(ticket)
        if staff
        else ([ticket.assigned_to] if ticket.assigned_to else _support_recipients())
    )
    notify(
        recipients,
        organization_id=ticket.organization_id,
        kind=NotificationKind.SUPPORT,
        title=(
            f"Support replied to {ticket.reference}"
            if staff
            else f"Client replied to {ticket.reference}"
        ),
        ticket=ticket,
        exclude=message.author,
    )


# ---------- contact details in chat (apps/communications/screening.py) ----------

def _screen(text: str, *, staff: bool, internal: bool) -> tuple[str, list[str]]:
    """Hold a staff message with contact details; flag a client asking for direct contact."""
    if internal:
        return ReviewStatus.NONE, []
    if staff:
        reasons = screening.contact_details(text)
        return (ReviewStatus.HELD if reasons else ReviewStatus.NONE), reasons
    reasons = screening.asks_for_contact(text)
    return (ReviewStatus.FLAGGED if reasons else ReviewStatus.NONE), reasons


def _reviewers() -> list[User]:
    return [u for u in User.objects.filter(is_active=True).exclude(staff_role="") if has_perm(u, MESSAGES_REVIEW)]


def _message_place(message) -> tuple[str, dict]:
    """The reference, and the notification target, for a task or support message."""
    if isinstance(message, TaskMessage):
        return message.task.reference, {"task": message.task, "organization_id": message.organization_id}
    return message.ticket.reference, {"ticket": message.ticket, "organization_id": message.ticket.organization_id}


def _record_review_needed(message) -> None:
    reference, target = _message_place(message)
    held = message.review_status == ReviewStatus.HELD
    audit_service.record(
        action="message.held" if held else "message.contact_request_flagged",
        actor=message.author,
        organization_id=target["organization_id"],
        resource_type="message",
        resource_id=str(message.pk),
        metadata={"reference": reference, "reason": message.review_reason},
    )
    notify(
        _reviewers(),
        kind=NotificationKind.TASK_MESSAGE if "task" in target else NotificationKind.SUPPORT,
        title=(f"Message held for review on {reference}" if held
               else f"Client asked for direct contact on {reference}"),
        exclude=message.author,
        **target,
    )


def review_queue(*, held: bool = True):
    """Messages waiting for a decision (held) or flagged and not yet checked, newest first."""
    status = ReviewStatus.HELD if held else ReviewStatus.FLAGGED
    tasks = list(TaskMessage.objects.filter(review_status=status)
                 .select_related("task", "task__organization", "author").order_by("-created_at")[:200])
    tickets = list(TicketMessage.objects.filter(review_status=status)
                   .select_related("ticket", "ticket__organization", "author").order_by("-created_at")[:200])
    return sorted(tasks + tickets, key=lambda m: m.created_at, reverse=True)


def find_reviewable(kind: str, message_id):
    model = TaskMessage if kind == "task" else TicketMessage if kind == "support" else None
    if model is None:
        return None
    return model.objects.filter(pk=message_id).select_related("author").first()


@transaction.atomic
def release_message(message, reviewer) -> None:
    """Approve a held staff message: it is sent to the client as if posted now."""
    if not has_perm(reviewer, MESSAGES_REVIEW):
        raise PermissionFailure("You cannot review messages.")
    message = type(message).objects.select_for_update().get(pk=message.pk)
    if message.review_status != ReviewStatus.HELD:
        raise ValidationFailure("That message has already been reviewed.")
    if message.author_id == reviewer.pk:
        raise PermissionFailure("Someone else must review your own message.")
    message.is_internal = False
    message.review_status = ReviewStatus.RELEASED
    message.reviewed_by = reviewer
    message.reviewed_at = timezone.now()
    message.save(update_fields=["is_internal", "review_status", "reviewed_by", "reviewed_at"])
    reference, place = _message_place(message)
    audit_service.record(action="message.released", actor=reviewer, resource_type="message",
                         resource_id=str(message.pk), organization_id=place["organization_id"],
                         metadata={"reference": reference})
    if isinstance(message, TaskMessage):
        _announce_task_message(message, message.task, staff=True)
    else:
        _ticket_reply_effects(message.ticket, message, staff=True, internal=False)
        _announce_ticket_message(message, message.ticket, staff=True)


@transaction.atomic
def reject_message(message, reviewer, note: str = "") -> None:
    """Don't send a held message. It stays visible to staff, marked "Not sent"."""
    if not has_perm(reviewer, MESSAGES_REVIEW):
        raise PermissionFailure("You cannot review messages.")
    message = type(message).objects.select_for_update().get(pk=message.pk)
    if message.review_status != ReviewStatus.HELD:
        raise ValidationFailure("That message has already been reviewed.")
    if message.author_id == reviewer.pk:
        raise PermissionFailure("Someone else must review your own message.")
    message.review_status = ReviewStatus.REJECTED
    message.reviewed_by = reviewer
    message.reviewed_at = timezone.now()
    message.save(update_fields=["review_status", "reviewed_by", "reviewed_at"])
    reference, target = _message_place(message)
    audit_service.record(action="message.rejected", actor=reviewer, resource_type="message",
                         resource_id=str(message.pk), organization_id=target["organization_id"], metadata={"reference": reference, "note": (note or "")[:300]})
    if message.author is not None:
        notify([message.author],
               kind=NotificationKind.TASK_MESSAGE if "task" in target else NotificationKind.SUPPORT,
               title=f"Your message on {reference} wasn't sent", **target)


@transaction.atomic
def mark_flag_checked(message, reviewer) -> None:
    if not has_perm(reviewer, MESSAGES_REVIEW):
        raise PermissionFailure("You cannot review messages.")
    updated = type(message).objects.filter(pk=message.pk, review_status=ReviewStatus.FLAGGED).update(
        review_status=ReviewStatus.CHECKED, reviewed_by=reviewer, reviewed_at=timezone.now())
    if updated:
        reference, target = _message_place(message)
        audit_service.record(action="message.flag_checked", actor=reviewer, resource_type="message",
                             resource_id=str(message.pk), organization_id=target["organization_id"], metadata={"reference": reference})


@transaction.atomic
def assign_ticket(ticket: SupportTicket, actor, assignee) -> SupportTicket:
    if not has_perm(actor, SUPPORT_HANDLE):
        raise PermissionFailure("You cannot assign tickets.")
    if assignee.staff_role not in (
        StaffRole.SUPPORT,
        StaffRole.OPERATIONS,
        StaffRole.ADMIN,
    ):
        raise ValidationFailure("Choose a support team member.")
    if not assignee.is_active:
        raise ValidationFailure("That account is inactive.")
    ticket.assigned_to = assignee
    ticket.save(update_fields=["assigned_to", "updated_at"])
    audit_service.record(
        action="support.assigned",
        actor=actor,
        organization_id=ticket.organization_id,
        resource_type="support_ticket",
        resource_id=str(ticket.pk),
        metadata={"assignee_id": str(assignee.pk)},
    )
    notify(
        [assignee],
        organization_id=ticket.organization_id,
        kind=NotificationKind.SUPPORT,
        title=f"Ticket {ticket.reference} assigned to you",
        ticket=ticket,
        exclude=actor,
    )
    return ticket


@transaction.atomic
def set_ticket_status(ticket: SupportTicket, actor, status: str) -> SupportTicket:
    if not has_perm(actor, SUPPORT_HANDLE):
        raise PermissionFailure("You cannot change ticket status.")
    if status not in SupportTicketStatus.values:
        raise ValidationFailure("Choose a valid ticket status.")
    previous = ticket.status
    ticket.status = status
    ticket.resolved_at = (
        timezone.now()
        if status in (SupportTicketStatus.RESOLVED, SupportTicketStatus.CLOSED)
        else None
    )
    ticket.save(update_fields=["status", "resolved_at", "updated_at"])
    audit_service.record(
        action="support.status_changed",
        actor=actor,
        organization_id=ticket.organization_id,
        resource_type="support_ticket",
        resource_id=str(ticket.pk),
        metadata={"from": previous, "to": status},
    )
    if status in (SupportTicketStatus.RESOLVED, SupportTicketStatus.CLOSED):
        notify(
            _ticket_client_recipients(ticket),
            organization_id=ticket.organization_id,
            kind=NotificationKind.SUPPORT,
            title=f"Ticket {ticket.reference} was {status}",
            ticket=ticket,
            exclude=actor,
        )
    return ticket


@transaction.atomic
def close_ticket_by_client(ticket: SupportTicket, actor) -> SupportTicket:
    if not Membership.objects.filter(
        organization_id=ticket.organization_id, user=actor
    ).exists():
        raise PermissionFailure("You cannot access that ticket.")
    if ticket.status == SupportTicketStatus.CLOSED:
        return ticket
    ticket.status = SupportTicketStatus.CLOSED
    ticket.resolved_at = timezone.now()
    ticket.save(update_fields=["status", "resolved_at", "updated_at"])
    audit_service.record(
        action="support.closed_by_client",
        actor=actor,
        organization_id=ticket.organization_id,
        resource_type="support_ticket",
        resource_id=str(ticket.pk),
    )
    return ticket


def task_thread(task, viewer):
    messages = task.messages.select_related("author")
    if not _staff_actor(viewer):
        messages = messages.filter(is_internal=False)
    return messages


def ticket_thread(ticket: SupportTicket, viewer):
    messages = ticket.messages.select_related("author")
    if not _staff_actor(viewer):
        messages = messages.filter(is_internal=False)
    return messages


def mark_notifications_read(user, *, ids=None) -> int:
    queryset = Notification.objects.filter(user=user, read_at__isnull=True)
    if ids:
        queryset = queryset.filter(pk__in=ids)
    return queryset.update(read_at=timezone.now())


def unread_count(user) -> int:
    if user is None or not getattr(user, "is_authenticated", False):
        return 0
    return Notification.objects.filter(user=user, read_at__isnull=True).count()


# ---------- correcting a message shortly after sending ----------

EDIT_WINDOW = timedelta(minutes=10)


def edit_deadline(message):
    return message.created_at + EDIT_WINDOW


def can_edit(message, user) -> bool:
    """Only the writer, only for EDIT_WINDOW after sending, and not while it's held or after it was refused."""
    if user is None or not getattr(user, "is_authenticated", False) or message.author_id != user.pk:
        return False
    if message.review_status in (ReviewStatus.HELD, ReviewStatus.REJECTED) or _conversation_closed(message):
        return False
    return timezone.now() <= edit_deadline(message)


def _conversation_closed(message) -> bool:
    task = getattr(message, "task", None)
    if task is not None:
        return task.status == TaskStatus.CANCELLED
    ticket = getattr(message, "ticket", None)
    return ticket is not None and ticket.status == SupportTicketStatus.CLOSED


@transaction.atomic
def edit_message(message, editor, body: str):
    """Change the wording of the editor's own recent message.

    The earlier wording is kept (MessageRevision). The edit is checked for contact details
    like a new message: a staff edit that adds them is held until reviewed (and leaves the
    client's view meanwhile); a client edit asking for direct contact is flagged.
    Nobody is notified of an edit; the message shows "Edited".
    """
    message = type(message).objects.select_for_update().get(pk=message.pk)
    task = getattr(message, "task", None)
    ticket = getattr(message, "ticket", None)
    if task is not None and not can_view_task(editor, task):
        raise PermissionFailure("You cannot access that request.")
    if ticket is not None and not (_staff_actor(editor) or _client_member(editor, ticket.organization_id)):
        raise PermissionFailure("You cannot access that support request.")
    if message.author_id != editor.pk:
        raise PermissionFailure("You can only edit your own messages.")
    if message.review_status in (ReviewStatus.HELD, ReviewStatus.REJECTED):
        raise ValidationFailure("This message is being reviewed, so it can't be edited.")
    if _conversation_closed(message):
        raise ValidationFailure("This conversation is closed, so messages can't be edited.")
    if timezone.now() > edit_deadline(message):
        raise ValidationFailure("Messages can only be edited for 10 minutes after sending.")
    text = _clean_body(body)
    if text == message.body:
        return message

    MessageRevision.objects.create(
        task_message=message if task is not None else None,
        ticket_message=message if ticket is not None else None,
        previous_body=message.body, edited_by=editor)
    message.body = text
    message.edited_at = timezone.now()
    fields = ["body", "edited_at"]

    staff = _staff_actor(editor)
    was_internal_note = message.is_internal and message.review_status in ("", ReviewStatus.NONE)
    review, reasons = _screen(text, staff=staff, internal=was_internal_note)
    newly_flagged = False
    if review == ReviewStatus.HELD:
        message.is_internal = True  # out of the client's view until approved
        message.review_status = ReviewStatus.HELD
        message.review_reason = screening.describe(reasons)
        message.reviewed_by = None
        message.reviewed_at = None
        fields += ["is_internal", "review_status", "review_reason", "reviewed_by", "reviewed_at"]
    elif review == ReviewStatus.FLAGGED and message.review_status != ReviewStatus.FLAGGED:
        message.review_status = ReviewStatus.FLAGGED
        message.review_reason = screening.describe(reasons)
        fields += ["review_status", "review_reason"]
        newly_flagged = True
    message.save(update_fields=fields)

    reference, place = _message_place(message)
    audit_service.record(
        action="message.edited", actor=editor, organization_id=place["organization_id"],
        resource_type="message", resource_id=str(message.pk),
        metadata={"reference": reference, **({"review": review} if review else {})})
    if review == ReviewStatus.HELD or newly_flagged:
        _record_review_needed(message)
    return message


def _client_member(user, organization_id) -> bool:
    return Membership.objects.filter(user=user, organization_id=organization_id, user__is_active=True).exists()


def find_own_message(kind: str, message_id):
    model = TaskMessage if kind == "task" else TicketMessage if kind == "support" else None
    if model is None or message_id is None:
        return None
    return model.objects.filter(pk=message_id).select_related("author").first()


# ---------- marking notifications read when the thing they point to is opened ----------

def mark_read_for(user, *, task=None, ticket=None, kinds=()) -> int:
    """Opening a request, a support conversation, Billing or Profile clears its notifications."""
    if user is None or not getattr(user, "is_authenticated", False):
        return 0
    queryset = Notification.objects.filter(user=user, read_at__isnull=True)
    if task is not None:
        queryset = queryset.filter(task=task)
    elif ticket is not None:
        queryset = queryset.filter(ticket=ticket)
    elif kinds:
        queryset = queryset.filter(kind__in=kinds, task__isnull=True, ticket__isnull=True)
    else:
        return 0
    return queryset.update(read_at=timezone.now())
