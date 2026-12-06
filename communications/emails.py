"""
Shared "review before send" email plumbing.

A *draft* is a uniform structure the review page renders and the send step
dispatches:

    {
      "workflow": "announcement",
      "title": "...",            # heading on the review page
      "back_url": "...",         # Cancel target
      "groups": [
        {
          "key": "all",
          "label": "All active members (89)",
          "subject": "<editable template>",   # may contain {placeholders}
          "body": "<editable template>",
          "placeholders": ["first_name", ...],
          "recipients": [
            {"email": "...", "name": "...", "context": {"first_name": "..."}}
          ],
        },
      ],
    }

Builders produce a draft (no send). The subject/body templates are authored in
Markdown. ``build_messages`` applies per-group subject/body/sender overrides (the edits
from the review form, falling back to the draft's own templates), renders each
recipient's copy, and returns ``EmailMultiAlternatives`` objects carrying a
clean plain-text body plus an HTML alternative rendered from the Markdown. The
per-app ``utils`` send functions own the actual ``send_messages`` call.
Placeholder substitution is forgiving: an unknown or fumbled ``{token}`` renders
blank rather than raising.
"""

import re

import markdown as md
from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.urls import reverse

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def default_sender():
    return settings.DEFAULT_FROM_EMAIL


def active_senders():
    from .models import Sender

    return list(Sender.objects.filter(is_active=True))


def resolve_sender(sender_id):
    """The From header for a ``Sender`` pk ('' / None -> the default). Raises
    ``ValueError`` if it is missing or retired, so a stale choice fails
    loudly instead of mailing from an address we no longer vouch for."""
    if not sender_id:
        return default_sender()
    from .models import Sender

    try:
        return Sender.objects.get(pk=sender_id, is_active=True).header
    except (Sender.DoesNotExist, ValueError):
        raise ValueError("The chosen sender is no longer available. "
                         "Pick another “Send from” address.")


def render(template, context):
    r"""Substitute ``{name}`` tokens from ``context``; missing keys -> ''.
    Stray braces that don't match ``{\w+}`` are left untouched."""
    return _PLACEHOLDER.sub(lambda m: str(context.get(m.group(1), "")), template or "")


# --- Markdown rendering ----------------------------------------------------

_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_MD_EMPHASIS = re.compile(r"(\*\*|__|\*|_)(.+?)\1")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)

_HTML_TEMPLATE = (
    '<!DOCTYPE html><html><body style="font-family:-apple-system,Segoe UI,'
    'Roboto,Helvetica,Arial,sans-serif;font-size:15px;line-height:1.5;'
    'color:#222;">{inner}</body></html>'
)


def to_html_fragment(text):
    """Render Markdown ``text`` to HTML without a document around it, for
    showing inside a page. Single newlines become ``<br>`` (``nl2br``) so
    bodies authored as plain paragraphs keep their line breaks; ``extra``
    covers links, lists, bold/italic, etc."""
    return md.markdown(text or "", extensions=["extra", "nl2br", "sane_lists"])


def to_html(text):
    """Render Markdown ``text`` to the standalone HTML document we email."""
    return _HTML_TEMPLATE.format(inner=to_html_fragment(text))


def to_text(text):
    """Best-effort plain-text rendering of Markdown ``text``: turn
    ``[label](url)`` into ``label (url)`` and strip emphasis/heading markers so
    text-only clients don't see literal ``**`` or ``#``. Leaves list dashes and
    everything else intact."""
    text = _MD_LINK.sub(r"\1 (\2)", text or "")
    text = _MD_HEADING.sub("", text)
    # Collapse emphasis markers, innermost first (handles ``**bold**`` then any
    # remaining single-marker emphasis).
    for _ in range(2):
        text = _MD_EMPHASIS.sub(r"\2", text)
    return text


# --- message building / sending --------------------------------------------


def build_messages(groups, edits=None):
    """Turn draft groups into ``EmailMultiAlternatives`` (plain-text body + HTML
    alternative), applying ``edits`` (``{group_key: {"subject": ..., "body":
    ...}}``) over the defaults."""
    edits = edits or {}
    out = []
    for group in groups:
        override = edits.get(group["key"], {})
        sender = resolve_sender(override.get("sender"))
        subject_t = override.get("subject") or group["subject"]
        body_t = override.get("body") or group["body"]
        for r in group["recipients"]:
            subject = render(subject_t, r["context"])
            body_md = render(body_t, r["context"])
            msg = EmailMultiAlternatives(
                subject, to_text(body_md), sender, [r["email"]])
            msg.attach_alternative(to_html(body_md), "text/html")
            out.append(msg)
    return out


def send_messages(messages):
    """Send pre-built ``EmailMultiAlternatives`` over a single connection.
    Returns the number of messages accepted for delivery."""
    if not messages:
        return 0
    return get_connection().send_messages(messages) or 0


def send_simple(subject, body_md, to_email):
    """Send a single transactional email (magic-link, welcome, email-change
    confirmation) authored in Markdown, with a plain-text body and an HTML
    alternative — the same rendering the bulk workflows use. ``to_email`` may be
    a string or a list. Returns the number of messages accepted for delivery."""
    recipients = [to_email] if isinstance(to_email, str) else list(to_email)
    msg = EmailMultiAlternatives(
        subject, to_text(body_md), settings.DEFAULT_FROM_EMAIL, recipients)
    msg.attach_alternative(to_html(body_md), "text/html")
    return get_connection().send_messages([msg]) or 0


def total_recipients(groups):
    return sum(len(g["recipients"]) for g in groups)


# --- announcement workflow -------------------------------------------------


def announcement_recipients(announcement):
    from django.contrib.auth import get_user_model

    from .models import Announcement

    User = get_user_model()
    if announcement.audience == Announcement.AUDIENCE_SELECTED:
        # Hand-picked. No is_guest filter: naming someone individually is the
        # whole point, and "email these two visitors" is a real reason to use
        # this. Ordered by name so the review page reads predictably.
        qs = announcement.recipients.order_by("first_name", "last_name")
        if not qs.exists():
            raise ValueError(
                "This announcement is addressed to “Selected Members” but no "
                "members are selected."
            )
    elif announcement.audience == "officers":
        qs = User.objects.filter(is_officer=True, is_active=True)
    elif announcement.audience == "guests":
        qs = User.objects.filter(is_guest=True, is_active=True)
    else:
        qs = User.objects.filter(is_active=True, is_guest=False)
    return [
        {"user_id": u.pk, "email": u.email, "name": str(u),
         "context": {"first_name": u.first_name}}
        for u in qs if u.email
    ]


def announcement_group_key(announcement):
    """Group key for an announcement's section of the review form.

    Keyed per announcement rather than a fixed string so several can be
    reviewed on one page — the bulk admin action sends whatever is ticked in
    the changelist — and each still carries its own editable subject/body.
    """
    return f"ann{announcement.id}"


def build_announcement_draft(announcements, back_url=""):
    """Build a review draft for one or more announcements (one group each)."""
    if not isinstance(announcements, (list, tuple)):
        announcements = [announcements]

    multiple = len(announcements) > 1
    groups = []
    for announcement in announcements:
        recipients = announcement_recipients(announcement)
        handled = []
        # Partway through one-at-a-time sending, a normal send covers only the
        # people not yet sent or skipped.
        if announcement.sent_at is None:
            handled = list(announcement.deliveries.all())
            done = {d.user_id for d in handled}
            recipients = [r for r in recipients if r["user_id"] not in done]
        audience = f"{announcement.get_audience_display()} ({len(recipients)})"
        groups.append({
            "announcement_id": announcement.id,
            "can_send_individually": announcement.sent_at is None,
            "handled": handled,
            "key": announcement_group_key(announcement),
            # With several on the page the audience alone doesn't say which
            # announcement a section belongs to, so lead with the subject.
            "label": f"{announcement.subject} — {audience}" if multiple else audience,
            "subject": announcement.subject,
            "body": announcement.body,
            "placeholders": ["first_name"],
            "recipients": recipients,
        })

    title = (
        f"Send {len(announcements)} announcements"
        if multiple
        else f"Send announcement: {announcements[0].subject}"
    )
    each = None
    if len(groups) == 1 and groups[0]["can_send_individually"] and (
            groups[0]["recipients"] or groups[0]["handled"]):
        each = {
            "action": reverse("email_each"),
            "field": "announcement",
            "value": announcements[0].id,
            "label": ("Continue one at a time…" if groups[0]["handled"]
                      else "Customize each recipient…"),
            "note": "Starts from the saved announcement, so edits made on "
                    "this page don’t carry over.",
        }
    return {
        "workflow": "announcement",
        "title": title,
        "back_url": back_url,
        "groups": groups,
        "each": each,
    }
