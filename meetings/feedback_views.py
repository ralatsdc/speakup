"""
Officer feedback page: a phone-friendly place to write each role-holder's
feedback during or after a meeting, without the Django admin.

It edits the same ``MeetingRole.admin_notes`` the admin does, so the existing
feedback emails (normal and one at a time) send what is written here. Unlike
the check-in kiosk it requires login: this is private text about named
members that ends up in their email.
"""

from datetime import timedelta
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import Meeting, MeetingRole
from .views import _build_agenda_sections

# A meeting about to start counts as "current", so the page is ready when
# people sit down.
CURRENT_FROM = timedelta(hours=6)

NOT_SENT = "not_sent"
SENT = "sent"
CHANGED = "changed"
EMPTY = ""

STATUS_LABELS = {
    NOT_SENT: ("Not sent yet", "text-muted"),
    SENT: ("Sent", "text-success"),
    CHANGED: ("Changed since sent", "text-warning-emphasis"),
    EMPTY: ("", "text-muted"),
}


def feedback_status(role):
    """Where a role's feedback stands against what was last emailed."""
    notes = role.admin_notes.strip()
    if not notes:
        return EMPTY
    sent = role.feedback_sent_notes.strip()
    if notes == sent:
        return SENT
    return CHANGED if sent else NOT_SENT


def _status_context(role, saved=False):
    label, css = STATUS_LABELS[feedback_status(role)]
    return {"role_id": role.pk, "label": label, "css": css, "saved": saved}


def ready_count(meeting):
    """Roles whose feedback hasn't been emailed (or changed since it was)."""
    return sum(
        feedback_status(r) in (NOT_SENT, CHANGED)
        for r in meeting.roles.filter(user__isnull=False))


def _is_officer(user):
    return user.is_officer or user.is_superuser


def default_meeting(now=None):
    """The meeting to open: the latest one that has started or starts soon,
    else the next one coming up."""
    now = now or timezone.now()
    return (
        Meeting.objects.filter(date__lte=now + CURRENT_FROM).order_by("-date").first()
        or Meeting.objects.filter(date__gt=now).order_by("date").first()
    )


@login_required
def feedback_page(request, meeting_id=None):
    if not _is_officer(request.user):
        return HttpResponseForbidden("Only officers can write feedback.")

    meeting = (get_object_or_404(Meeting, pk=meeting_id) if meeting_id
               else default_meeting())
    if meeting is None:
        return render(request, "meetings/feedback.html", {"meeting": None})

    sections = []
    for section in _build_agenda_sections(meeting):
        rows = []
        for role in section["roles"]:
            if role.user_id is None:
                continue
            rows.append({"role": role, "status": _status_context(role)})
        if rows:
            sections.append({"session": section["session"], "rows": rows})

    earlier = Meeting.objects.filter(date__lt=meeting.date).order_by("-date").first()
    later = Meeting.objects.filter(date__gt=meeting.date).order_by("date").first()
    here = reverse("feedback_meeting", args=[meeting.pk])
    review_url = reverse("email_review") + "?" + urlencode(
        {"workflow": "feedback", "meeting": meeting.pk, "back": here})
    return render(request, "meetings/feedback.html", {
        "meeting": meeting,
        "sections": sections,
        "ready": ready_count(meeting),
        "earlier": earlier,
        "later": later,
        "review_url": review_url,
    })


@login_required
@require_POST
def save_feedback(request, role_id):
    """HTMX endpoint: save one role's feedback and return its status label."""
    if not _is_officer(request.user):
        return HttpResponseForbidden("Only officers can write feedback.")
    role = get_object_or_404(MeetingRole, pk=role_id)
    if role.user_id is None:
        return HttpResponseBadRequest("Nobody holds this role.")
    notes = request.POST.get("admin_notes", "").strip()
    # update(), not save(): saving a role runs its post-save hooks (such as the
    # first-time role guide email), which feedback must never trigger.
    MeetingRole.objects.filter(pk=role.pk).update(admin_notes=notes)
    role.admin_notes = notes
    return render(request, "meetings/partials/feedback_status.html", {
        **_status_context(role, saved=True),
        # Also refreshes the count beside the Review & send button.
        "ready": ready_count(role.meeting),
        "oob": True,
    })
