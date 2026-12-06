"""
One-at-a-time role feedback: the officer customizes and sends each role-holder
their own message in turn.

Who is offered depends on the meeting's admin notes:

* If any role-holder has notes, only those whose notes haven't been emailed yet
  are offered (the same people the normal feedback send reaches), each starting
  from the standard feedback email with their notes filled in.
* If nobody has notes, every role-holder is offered, starting from a short
  thank-you for the officer to add to.

A ``FeedbackDelivery`` row marks a role-holder as handled for the notes they
had at the time. Editing the notes offers them again. Every change locks the
meeting row first, so two tabs or two officers can't act on the same meeting at
once. Guest thank-yous are not part of this; they stay on the normal send.
"""

from contextlib import contextmanager

from django.db import transaction
from django.utils import timezone

from communications.emails import build_messages, resolve_sender, send_messages

from .emails import (FEEDBACK_BLANK_BODY, FEEDBACK_BODY, FEEDBACK_SUBJECT)
from .models import FeedbackDelivery, Meeting, MeetingRole


class NotAvailable(Exception):
    """The requested step no longer applies (already handled, or no longer on
    the list). The message is shown as is."""


def _role_holders(meeting):
    return (meeting.roles.filter(user__isnull=False)
            .exclude(user__email="")
            .select_related("user", "role", "feedback_delivery")
            .order_by("sort_order", "pk"))


def has_notes(meeting):
    """Whether any role-holder has admin notes (sent or not)."""
    return meeting.roles.filter(user__isnull=False).exclude(
        admin_notes="").exists()


def is_handled(role):
    """Sent or skipped for the role's current notes."""
    delivery = getattr(role, "feedback_delivery", None)
    return delivery is not None and delivery.notes == role.admin_notes


def skipped_role_ids(meeting):
    """Roles skipped one at a time (for their current notes). The normal
    feedback send leaves these out."""
    return {r.pk for r in _role_holders(meeting)
            if r.admin_notes and is_handled(r)
            and r.feedback_delivery.status == FeedbackDelivery.SKIPPED}


def _candidate(role, meeting_date):
    user = role.user
    return {
        "user_id": user.pk, "role_id": role.pk, "email": user.email,
        "name": str(user), "role_name": role.role.name,
        "context": {"first_name": user.first_name, "role": role.role.name,
                    "meeting_date": meeting_date, "notes": role.admin_notes},
    }


def remaining(meeting):
    """Role-holders still waiting, in meeting order."""
    meeting_date = meeting.date.strftime("%A, %B %d")
    noted = has_notes(meeting)
    out = []
    for role in _role_holders(meeting):
        if is_handled(role):
            continue
        if noted and (not role.admin_notes
                      or role.admin_notes == role.feedback_sent_notes):
            continue
        out.append(_candidate(role, meeting_date))
    return out


def starting_text(candidate):
    """The subject and body templates to start this person's message from."""
    subject = FEEDBACK_SUBJECT
    body = FEEDBACK_BODY if candidate["context"]["notes"] else FEEDBACK_BLANK_BODY
    return subject, body


def deliveries(meeting):
    """Role-holders handled for their current notes, oldest first. Anyone
    whose notes changed since is waiting again and isn't listed."""
    rows = [r.feedback_delivery for r in _role_holders(meeting)
            if is_handled(r)]
    return sorted(rows, key=lambda d: (d.handled_at, d.pk))


@contextmanager
def _locked(meeting_id):
    with transaction.atomic():
        yield Meeting.objects.select_for_update().get(pk=meeting_id)


def _claim(meeting, role_id, officer, **fields):
    """Record the outcome for a role-holder who is still waiting."""
    candidate = next(
        (r for r in remaining(meeting) if r["role_id"] == role_id), None)
    if candidate is None:
        raise NotAvailable(
            "That person was already handled or is no longer on the list. "
            "Nothing was sent.")
    role = MeetingRole.objects.get(pk=role_id)
    # Starts blank each time, so a re-send after edited notes doesn't keep the
    # previous message.
    defaults = dict(
        user_id=candidate["user_id"], name=candidate["name"],
        email=candidate["email"], role_name=candidate["role_name"],
        notes=role.admin_notes, handled_by=officer,
        handled_at=timezone.now(), sender="", subject="", body="")
    defaults.update(fields)
    delivery, _ = FeedbackDelivery.objects.update_or_create(
        meeting_role=role, defaults=defaults)
    return candidate, role, delivery


def send_one(meeting_id, role_id, officer, subject, body, sender_id=""):
    """Send one role-holder their copy. The record and the send share a
    transaction: if the send fails, no record is kept and it can be retried."""
    header = resolve_sender(sender_id)
    with _locked(meeting_id) as meeting:
        candidate, role, delivery = _claim(
            meeting, role_id, officer, status=FeedbackDelivery.SENT,
            sender=header)
        message, = build_messages([{
            "key": "one", "subject": subject, "body": body,
            "recipients": [candidate],
        }], {"one": {"sender": sender_id}})
        delivery.subject = message.subject
        delivery.body = message.body
        delivery.save(update_fields=["subject", "body"])
        if not send_messages([message]):
            raise RuntimeError("The email service did not accept the message.")
        # So the normal send doesn't repeat it. update(), not save(): saving a
        # role would run its post-save hooks.
        MeetingRole.objects.filter(pk=role.pk).update(
            feedback_sent_notes=role.admin_notes)
    return delivery


def skip_one(meeting_id, role_id, officer):
    with _locked(meeting_id) as meeting:
        _, _, delivery = _claim(
            meeting, role_id, officer, status=FeedbackDelivery.SKIPPED)
    return delivery


def restore(meeting_id, delivery_id):
    """Put a skipped role-holder back in line."""
    with _locked(meeting_id):
        deleted, _ = FeedbackDelivery.objects.filter(
            pk=delivery_id, meeting_role__meeting_id=meeting_id,
            status=FeedbackDelivery.SKIPPED).delete()
        if not deleted:
            raise NotAvailable("That person isn’t on the skipped list.")
