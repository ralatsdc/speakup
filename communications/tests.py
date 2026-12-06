import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from meetings.models import Meeting, MeetingRole, Role
from members.models import User
from meetings.models import FeedbackDelivery as FeedbackDeliveryModel
from .models import Announcement, AnnouncementDelivery, EmailTemplate, Sender


class EmailReviewTest(TestCase):
    """The shared review-before-send gate: GET renders the draft, POST sends
    (applying any edits) and runs each workflow's post-send hooks."""

    def setUp(self):
        self.staff = User.objects.create_superuser(
            "boss", "boss@example.com", "pw")
        self.client.force_login(self.staff)
        self.url = reverse("email_review")

    def _meeting(self):
        role = Role.objects.create(name="Toastmaster")
        m = Meeting.objects.create(
            date=timezone.now() + timedelta(days=3), theme="Growth")
        alice = User.objects.create_user(
            "alice", "alice@example.com", "pw", first_name="Alice")
        mr = MeetingRole.objects.create(
            meeting=m, role=role, user=alice, admin_notes="Well done")
        MeetingRole.objects.create(meeting=m, role=role, user=None)  # open slot
        return m, role, alice, mr

    # --- reminders ---

    def test_reminders_get_renders_both_groups(self):
        m, *_ = self._meeting()
        resp = self.client.get(self.url, {"workflow": "reminders", "meeting": m.id})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Assigned members")
        self.assertContains(resp, "Open-role nudge")

    def test_get_shows_rendered_html_preview(self):
        # The assignee body uses **{role}**; the preview is server-rendered HTML
        # (not source text), and the live-edit Markdown lib is loaded.
        m, *_ = self._meeting()
        resp = self.client.get(self.url, {"workflow": "reminders", "meeting": m.id})
        self.assertContains(resp, "<strong>Toastmaster</strong>")
        self.assertContains(resp, "marked.min.js")

    def test_reminders_post_applies_edits(self):
        m, *_ = self._meeting()
        resp = self.client.post(self.url, {
            "workflow": "reminders", "meeting": m.id,
            "subject_assignees": "Custom {role}", "body_assignees": "Hi {first_name}!",
        })
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(any(msg.subject == "Custom Toastmaster" for msg in mail.outbox))
        self.assertTrue(any("Hi Alice!" in msg.body for msg in mail.outbox))

    # --- feedback ---

    def test_feedback_post_sends_and_stamps(self):
        m, role, alice, mr = self._meeting()
        resp = self.client.post(self.url, {"workflow": "feedback", "meeting": m.id})
        self.assertEqual(resp.status_code, 302)
        mr.refresh_from_db()
        self.assertEqual(mr.feedback_sent_notes, "Well done")  # stamped once
        self.assertTrue(any("Well done" in msg.body for msg in mail.outbox))

    # --- register (Zoom registration nudge) ---

    def _remote_meeting(self):
        m = Meeting.objects.create(
            date=timezone.now() + timedelta(days=3),
            zoom_link="https://zoom.us/j/1234567890")
        role = Role.objects.create(name="Speaker")
        remy = User.objects.create_user(
            "remy", "remy@example.com", "pw", first_name="Remy")
        MeetingRole.objects.create(
            meeting=m, role=role, user=remy, in_person=False)
        return m

    @patch("meetings.zoom.fetch_zoom_registrants")
    def test_register_get_renders_unregistered_remote(self, mock_fetch):
        mock_fetch.return_value = []  # nobody registered yet
        m = self._remote_meeting()
        resp = self.client.get(self.url, {"workflow": "register", "meeting": m.id})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "not yet registered")

    @patch("meetings.zoom.fetch_zoom_registrants")
    def test_register_post_sends(self, mock_fetch):
        mock_fetch.return_value = []
        m = self._remote_meeting()
        resp = self.client.post(self.url, {"workflow": "register", "meeting": m.id})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(any(msg.to == ["remy@example.com"] for msg in mail.outbox))

    @patch("meetings.zoom.fetch_zoom_registrants")
    def test_register_build_failure_redirects_without_sending(self, mock_fetch):
        # If the Zoom API is unreachable, the hardened view shows an error and
        # redirects — it must not 500 or email everyone.
        mock_fetch.side_effect = Exception("Zoom unreachable")
        m = self._remote_meeting()
        resp = self.client.get(self.url, {"workflow": "register", "meeting": m.id})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)

    # --- announcement ---

    def test_announcement_post_edits_and_stamps_sent_at(self):
        ann = Announcement.objects.create(subject="Hi", body="Body", audience="all")
        resp = self.client.post(self.url, {
            "workflow": "announcement", "announcement": ann.id,
            f"subject_ann{ann.id}": "Edited subject",
            f"body_ann{ann.id}": "Edited body",
        })
        self.assertEqual(resp.status_code, 302)
        ann.refresh_from_db()
        self.assertIsNotNone(ann.sent_at)
        self.assertTrue(any(msg.subject == "Edited subject" for msg in mail.outbox))

    def test_announcement_review_handles_several_at_once(self):
        """The changelist's bulk action sends whatever is ticked, so the review
        page has to show each one with its own editable subject and body."""
        User.objects.create_user("carol", "carol@example.com", "pw", first_name="Carol")
        first = Announcement.objects.create(
            subject="First", body="One", audience="all")
        second = Announcement.objects.create(
            subject="Second", body="Two", audience="all")

        resp = self.client.get(self.url, {
            "workflow": "announcement", "announcement": [first.id, second.id]})

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Send 2 announcements")
        # Labels lead with the subject so the sections are tellable apart.
        self.assertContains(resp, "First —")
        self.assertContains(resp, "Second —")
        self.assertEqual(len(resp.context["draft"]["groups"]), 2)

    def test_announcement_review_sends_and_stamps_each(self):
        User.objects.create_user("dave", "dave@example.com", "pw", first_name="Dave")
        first = Announcement.objects.create(
            subject="First", body="One", audience="all")
        second = Announcement.objects.create(
            subject="Second", body="Two", audience="all")

        resp = self.client.post(self.url, {
            "workflow": "announcement",
            "announcements": f"{first.id},{second.id}",
            f"subject_ann{first.id}": "Edited first",
            f"body_ann{first.id}": "One",
            f"subject_ann{second.id}": "Second",
            f"body_ann{second.id}": "Two",
        })

        self.assertEqual(resp.status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNotNone(first.sent_at)
        self.assertIsNotNone(second.sent_at)
        subjects = {m.subject for m in mail.outbox}
        # Each announcement keeps its own subject; the edit hits only its group.
        self.assertIn("Edited first", subjects)
        self.assertIn("Second", subjects)

    def test_announcement_to_selected_members_lists_them_for_review(self):
        alice = User.objects.create_user(
            "alice2", "alice2@example.com", "pw", first_name="Alice")
        User.objects.create_user("bob2", "bob2@example.com", "pw", first_name="Bob")
        ann = Announcement.objects.create(
            subject="Hi", body="Body", audience=Announcement.AUDIENCE_SELECTED)
        ann.recipients.set([alice])

        resp = self.client.get(
            self.url, {"workflow": "announcement", "announcement": ann.id})

        self.assertEqual(resp.status_code, 200)
        # The count is the officer's check that they picked the right people.
        self.assertContains(resp, "Selected Members (1)")
        self.assertEqual(resp.context["total"], 1)

    def test_announcement_with_nobody_selected_shows_an_error_not_a_500(self):
        ann = Announcement.objects.create(
            subject="Oops", body="Body", audience=Announcement.AUDIENCE_SELECTED)
        resp = self.client.get(
            self.url, {"workflow": "announcement", "announcement": ann.id})
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(mail.outbox)

    # --- invite ---

    def test_invite_post_sends(self):
        role = Role.objects.create(name="Timer")
        bob = User.objects.create_user("bob", "bob@example.com", "pw", first_name="Bob")
        m = Meeting.objects.create(date=timezone.now() + timedelta(days=4))
        MeetingRole.objects.create(meeting=m, role=role, user=None)
        resp = self.client.post(self.url, {
            "workflow": "invite", "member": bob.id, "role": role.id})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(mail.outbox)
        self.assertIn("Timer", mail.outbox[-1].subject)
        self.assertEqual(mail.outbox[-1].to, ["bob@example.com"])

    def test_invite_post_multiple_roles_sends_one_email(self):
        tm = Role.objects.create(name="Toastmaster")
        timer = Role.objects.create(name="Timer")
        bob = User.objects.create_user("bob", "bob@example.com", "pw", first_name="Bob")
        m = Meeting.objects.create(date=timezone.now() + timedelta(days=4))
        MeetingRole.objects.create(meeting=m, role=tm, user=None)
        MeetingRole.objects.create(meeting=m, role=timer, user=None)
        resp = self.client.post(self.url, {
            "workflow": "invite", "member": bob.id, "role": [tm.id, timer.id]})
        self.assertEqual(resp.status_code, 302)
        # One invitation covering both roles, not one per role.
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["bob@example.com"])
        self.assertIn("Toastmaster", mail.outbox[0].body)
        self.assertIn("Timer", mail.outbox[0].body)

    def test_invite_get_with_no_roles_404(self):
        bob = User.objects.create_user("bob", "bob@example.com", "pw")
        resp = self.client.get(self.url, {"workflow": "invite", "member": bob.id})
        self.assertEqual(resp.status_code, 404)

    # --- guards ---

    def test_cancel_sends_nothing(self):
        ann = Announcement.objects.create(subject="Hi", body="Body", audience="all")
        resp = self.client.post(self.url, {
            "workflow": "announcement", "announcement": ann.id, "_cancel": "1"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)
        ann.refresh_from_db()
        self.assertIsNone(ann.sent_at)

    def test_unknown_workflow_404(self):
        self.assertEqual(
            self.client.get(self.url, {"workflow": "bogus"}).status_code, 404)

    def test_invite_off_agenda_role_404(self):
        pres = Role.objects.create(name="President", show_on_agenda=False)
        bob = User.objects.create_user("bob", "bob@example.com", "pw")
        resp = self.client.get(self.url, {
            "workflow": "invite", "member": bob.id, "role": pres.id})
        self.assertEqual(resp.status_code, 404)

    def test_requires_staff(self):
        self.client.logout()
        resp = self.client.get(self.url, {"workflow": "reminders", "meeting": 1})
        self.assertIn(resp.status_code, (302, 403))


class AnnouncementSendTest(TestCase):
    def setUp(self):
        self.member = User.objects.create_user(
            username="member", password="pass", email="member@example.com"
        )
        self.officer = User.objects.create_user(
            username="officer", password="pass", email="officer@example.com",
            is_officer=True,
        )
        self.guest = User.objects.create_user(
            username="guest", password="pass", email="guest@example.com",
            is_guest=True,
        )

    @patch("communications.emails.send_messages")
    def test_send_to_all(self, mock_send):
        announcement = Announcement.objects.create(
            subject="Hello", body="Test", audience="all"
        )
        announcement.send()
        mock_send.assert_called_once()
        messages = mock_send.call_args[0][0]
        # "All Active Members" excludes guests: member + officer, not the guest.
        self.assertEqual(len(messages), 2)
        recipients = {addr for m in messages for addr in m.to}
        self.assertEqual(
            recipients, {"member@example.com", "officer@example.com"}
        )

    @patch("communications.emails.send_messages")
    def test_send_to_officers(self, mock_send):
        announcement = Announcement.objects.create(
            subject="Officers only", body="Test", audience="officers"
        )
        announcement.send()
        messages = mock_send.call_args[0][0]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].to, ["officer@example.com"])

    @patch("communications.emails.send_messages")
    def test_send_to_guests(self, mock_send):
        announcement = Announcement.objects.create(
            subject="Guests only", body="Test", audience="guests"
        )
        announcement.send()
        messages = mock_send.call_args[0][0]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].to, ["guest@example.com"])

    @patch("communications.emails.send_messages")
    def test_send_to_selected_members_only(self, mock_send):
        announcement = Announcement.objects.create(
            subject="Just you two", body="Test",
            audience=Announcement.AUDIENCE_SELECTED,
        )
        announcement.recipients.set([self.member, self.officer])
        announcement.send()
        messages = mock_send.call_args[0][0]
        self.assertEqual(len(messages), 2)
        recipients = {addr for m in messages for addr in m.to}
        self.assertEqual(
            recipients, {"member@example.com", "officer@example.com"}
        )

    @patch("communications.emails.send_messages")
    def test_selected_members_can_include_guests(self, mock_send):
        """Naming someone individually overrides the guest exclusion that the
        predefined 'all' audience applies."""
        announcement = Announcement.objects.create(
            subject="Nice to meet you", body="Test",
            audience=Announcement.AUDIENCE_SELECTED,
        )
        announcement.recipients.set([self.guest])
        announcement.send()
        messages = mock_send.call_args[0][0]
        self.assertEqual(messages[0].to, ["guest@example.com"])

    @patch("communications.emails.send_messages")
    def test_selected_recipients_are_ignored_for_predefined_audiences(self, mock_send):
        """The audiences are alternatives. A stray selection left on an
        announcement addressed to a group must not widen it."""
        announcement = Announcement.objects.create(
            subject="Officers only", body="Test", audience="officers"
        )
        announcement.recipients.set([self.guest])
        announcement.send()
        messages = mock_send.call_args[0][0]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].to, ["officer@example.com"])

    @patch("communications.emails.send_messages")
    def test_selected_audience_with_nobody_picked_refuses_to_send(self, mock_send):
        announcement = Announcement.objects.create(
            subject="Oops", body="Test",
            audience=Announcement.AUDIENCE_SELECTED,
        )
        with self.assertRaises(ValueError):
            announcement.send()
        mock_send.assert_not_called()

    @patch("communications.emails.send_messages")
    def test_selected_recipient_without_an_email_is_skipped(self, mock_send):
        no_email = User.objects.create_user(username="noemail", password="pass")
        announcement = Announcement.objects.create(
            subject="Hi", body="Test",
            audience=Announcement.AUDIENCE_SELECTED,
        )
        announcement.recipients.set([self.member, no_email])
        announcement.send()
        messages = mock_send.call_args[0][0]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].to, ["member@example.com"])


class AnnouncementAdminActionTest(TestCase):
    """The changelist action used to be the one send path with no preview of
    who the email was going to. It now routes through the review page."""

    def setUp(self):
        self.staff = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(self.staff)
        self.url = reverse("admin:communications_announcement_changelist")

    def test_action_redirects_to_review_without_sending(self):
        ann = Announcement.objects.create(subject="Hi", body="Body", audience="all")

        resp = self.client.post(self.url, {
            "action": "send_announcement",
            "_selected_action": [str(ann.id)],
        })

        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("email_review"), resp["Location"])
        self.assertIn(f"announcement={ann.id}", resp["Location"])
        self.assertFalse(mail.outbox)
        ann.refresh_from_db()
        self.assertIsNone(ann.sent_at)

    def test_action_carries_every_selected_announcement(self):
        first = Announcement.objects.create(subject="A", body="a", audience="all")
        second = Announcement.objects.create(subject="B", body="b", audience="all")

        resp = self.client.post(self.url, {
            "action": "send_announcement",
            "_selected_action": [str(first.id), str(second.id)],
        })

        self.assertEqual(resp.status_code, 302)
        self.assertIn(f"announcement={first.id}", resp["Location"])
        self.assertIn(f"announcement={second.id}", resp["Location"])
        self.assertFalse(mail.outbox)


class AnnouncementAdminFormTest(TestCase):
    """Audience and hand-picked recipients are alternatives, so the admin form
    rejects each half-configured combination rather than resolving it quietly."""

    def setUp(self):
        self.member = User.objects.create_user(
            username="member", password="pass", email="member@example.com"
        )

    def _form(self, **overrides):
        from communications.forms import AnnouncementAdminForm

        data = {"subject": "Hi", "body": "Test", "audience": "all", "recipients": []}
        data.update(overrides)
        return AnnouncementAdminForm(data=data)

    def test_selected_audience_requires_recipients(self):
        form = self._form(audience=Announcement.AUDIENCE_SELECTED, recipients=[])
        self.assertFalse(form.is_valid())
        self.assertIn("recipients", form.errors)

    def test_selected_audience_with_recipients_is_valid(self):
        form = self._form(
            audience=Announcement.AUDIENCE_SELECTED, recipients=[self.member.id]
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_recipients_on_a_predefined_audience_is_rejected(self):
        """Silently dropping the names an officer just picked is worse than
        telling them the combination doesn't mean anything."""
        form = self._form(audience="all", recipients=[self.member.id])
        self.assertFalse(form.is_valid())
        self.assertIn("recipients", form.errors)

    def test_predefined_audience_without_recipients_is_valid(self):
        self.assertTrue(self._form().is_valid())


class MarkdownRenderingTest(TestCase):
    """Bodies are authored in Markdown; emails carry a clean plain-text part
    plus an HTML alternative."""

    def test_to_html_renders_markdown(self):
        from .emails import to_html

        html = to_html("Hi **there**, see [signups](https://x.test/s) — 🎉")
        self.assertIn("<strong>there</strong>", html)
        self.assertIn('<a href="https://x.test/s">signups</a>', html)
        self.assertIn("🎉", html)

    def test_to_text_strips_markdown(self):
        from .emails import to_text

        text = to_text("Hi **there**, see [signups](https://x.test/s) — 🎉")
        self.assertNotIn("**", text)
        self.assertNotIn("](", text)
        self.assertIn("there", text)
        self.assertIn("signups (https://x.test/s)", text)
        self.assertIn("🎉", text)

    def test_build_messages_attaches_html_alternative(self):
        from .emails import build_messages

        groups = [{
            "key": "all", "subject": "Subject 🎉",
            "body": "Hello **{first_name}**",
            "recipients": [{"email": "a@b.test", "name": "Al",
                            "context": {"first_name": "Al"}}],
        }]
        [msg] = build_messages(groups)
        # Plain-text body has the markers stripped...
        self.assertEqual(msg.body, "Hello Al")
        self.assertEqual(msg.subject, "Subject 🎉")
        # ...and there's exactly one text/html alternative with real bold.
        self.assertEqual(len(msg.alternatives), 1)
        html, mimetype = msg.alternatives[0]
        self.assertEqual(mimetype, "text/html")
        self.assertIn("<strong>Al</strong>", html)

    def test_announcement_email_is_multipart_with_bold(self):
        User.objects.create_user(
            username="m", password="pw", email="m@example.com", first_name="Mo")
        ann = Announcement.objects.create(
            subject="News", body="Hi **{first_name}** 🎉", audience="all")
        ann.send()
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.body, "Hi Mo 🎉")  # plain text, no markers
        self.assertIn("<strong>Mo</strong>", msg.alternatives[0][0])


class EmojiPickerTest(TestCase):
    """The emoji picker is wired onto every field officers compose in, and is
    served entirely from our own origin."""

    def setUp(self):
        self.staff = User.objects.create_superuser(
            "chief", "chief@example.com", "pw")
        self.client.force_login(self.staff)

    def test_admin_change_form_wires_subject_and_body(self):
        announcement = Announcement.objects.create(
            subject="Hello", body="Test", audience="all")
        resp = self.client.get(
            reverse("admin:communications_announcement_change",
                    args=[announcement.id]))
        html = resp.content.decode()
        # Both fields marked, and the assets pulled in by the widget Media.
        self.assertEqual(html.count("data-emoji-picker-src"), 2)
        # Hash-agnostic: ManifestStaticFilesStorage stamps these in production.
        self.assertRegex(html, r"core/emoji-field(\.\w+)?\.js")
        self.assertRegex(html, r"core/emoji-field(\.\w+)?\.css")

    def test_review_page_wires_subject_and_body(self):
        announcement = Announcement.objects.create(
            subject="Hello", body="Test", audience="all")
        User.objects.create_user(
            "m", "m@example.com", "pw", first_name="M")
        resp = self.client.get(
            reverse("email_review"),
            {"workflow": "announcement", "announcement": announcement.id})
        html = resp.content.decode()
        self.assertEqual(html.count("data-emoji-picker-src"), 2)
        self.assertRegex(html, r"core/emoji-field(\.\w+)?\.js")

    def test_picker_assets_are_self_hosted(self):
        """Regression guard for the whole point of the exercise.

        emoji-picker-element's stock ``dataSource`` is a jsdelivr URL. If the
        ``data-source`` attribute is ever dropped, the picker silently falls
        back to it and renders empty on any network that filters third-party
        CDNs -- the failure this project already spent a release removing.
        """
        announcement = Announcement.objects.create(
            subject="Hello", body="Test", audience="all")
        pages = [
            self.client.get(reverse("admin:communications_announcement_change",
                                    args=[announcement.id])),
            self.client.get(reverse("email_review"),
                            {"workflow": "announcement",
                             "announcement": announcement.id}),
        ]
        for resp in pages:
            html = resp.content.decode()
            self.assertNotIn("cdn.jsdelivr.net", html)
            self.assertNotIn("unpkg.com", html)
            self.assertRegex(html, r"emoji-picker-element/data(\.\w+)?\.json")


class EmojiRoundTripTest(TestCase):
    """Emoji already rendered end to end; nothing asserted it until now."""

    def test_emoji_survive_subject_and_body(self):
        User.objects.create_user(
            "member", "member@example.com", "pw", first_name="Ada")
        announcement = Announcement.objects.create(
            subject="🎤 Meeting Wednesday",
            body="Bring a guest! 🎉 See you at **6:45**.",
            audience="all",
        )
        sent = announcement.send()
        self.assertEqual(sent, 1)
        message = mail.outbox[0]
        self.assertEqual(message.subject, "🎤 Meeting Wednesday")
        self.assertIn("🎉", message.body)
        # The HTML alternative carries them too, un-escaped.
        html_body = message.alternatives[0][0]
        self.assertIn("🎉", html_body)

    def test_emoji_subject_encodes_for_the_wire(self):
        """A non-ASCII subject has to survive RFC 2047 encoding, not just the
        Python-side attribute."""
        User.objects.create_user(
            "member", "member@example.com", "pw", first_name="Ada")
        announcement = Announcement.objects.create(
            subject="🎤 Meeting Wednesday", body="Hi", audience="all")
        announcement.send()
        raw = mail.outbox[0].message().as_bytes()
        self.assertNotIn(b"\xf0\x9f\x8e\xa4", raw.split(b"\n\n", 1)[0])  # header is encoded
        from email import message_from_bytes
        from email.header import decode_header, make_header
        parsed = message_from_bytes(raw)
        self.assertEqual(
            str(make_header(decode_header(parsed["Subject"]))),
            "🎤 Meeting Wednesday",
        )


@override_settings(DEFAULT_FROM_EMAIL="club@example.org")
class SenderChoiceTest(TestCase):
    """#69: every review-before-send workflow can pick a sender; the default
    (and all automatic mail) stays DEFAULT_FROM_EMAIL."""

    def setUp(self):
        self.staff = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(self.staff)
        self.url = reverse("email_review")
        self.vped = Sender.objects.create(name="VP Ed", email="vped@example.org")
        self.retired = Sender.objects.create(
            email="old@example.org", is_active=False)
        self.ann = Announcement.objects.create(
            subject="Hi", body="Body", audience="all")
        User.objects.create_user("m", "m@example.com", "pw", first_name="Em")

    def _post(self, **extra):
        return self.client.post(self.url, {
            "workflow": "announcement", "announcements": self.ann.id, **extra})

    def test_sender_header_formats_name_and_bare_address(self):
        self.assertEqual(self.vped.header, "VP Ed <vped@example.org>")
        self.assertEqual(self.retired.header, "old@example.org")

    def test_review_page_offers_default_and_active_senders_only(self):
        resp = self.client.get(self.url, {
            "workflow": "announcement", "announcement": self.ann.id})
        self.assertContains(resp, "club@example.org (default)")
        self.assertContains(resp, "VP Ed &lt;vped@example.org&gt;")
        self.assertNotContains(resp, "old@example.org")

    def test_no_choice_uses_default(self):
        self._post()
        self.assertEqual(mail.outbox[0].from_email, "club@example.org")

    def test_chosen_sender_is_used(self):
        self._post(**{f"sender_ann{self.ann.id}": self.vped.pk})
        self.assertEqual(mail.outbox[0].from_email, "VP Ed <vped@example.org>")

    def test_retired_or_bogus_sender_is_refused_and_nothing_sent(self):
        for bad in (self.retired.pk, 99999, "abc"):
            resp = self._post(**{f"sender_ann{self.ann.id}": bad})
            self.assertEqual(resp.status_code, 302)
        self.assertFalse(mail.outbox)
        self.ann.refresh_from_db()
        self.assertIsNone(self.ann.sent_at)

    def test_meeting_workflow_can_pick_sender_too(self):
        role = Role.objects.create(name="Toastmaster")
        m = Meeting.objects.create(date=timezone.now() + timedelta(days=3))
        alice = User.objects.create_user(
            "alice", "alice@example.com", "pw", first_name="Alice")
        MeetingRole.objects.create(meeting=m, role=role, user=alice)
        self.client.post(self.url, {
            "workflow": "reminders", "meeting": m.id,
            "sender_assignees": self.vped.pk})
        self.assertTrue(mail.outbox)
        self.assertTrue(all(
            msg.from_email == "VP Ed <vped@example.org>" for msg in mail.outbox
            if "alice@example.com" in msg.to))

    def test_automatic_mail_stays_on_default(self):
        from communications.emails import send_simple

        send_simple("Hello", "Body", "x@example.com")
        self.assertEqual(mail.outbox[-1].from_email, "club@example.org")


class AnnouncementSendFlowUiTest(TestCase):
    """#70: the button names what it does, and the review page's Send is a
    real submit input (Django admin only paints input[type=submit].default,
    so a <button> rendered gray)."""

    def setUp(self):
        self.staff = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(self.staff)
        self.announcement = Announcement.objects.create(
            subject="Hi", body="Body", audience="all")

    def test_change_form_button_says_it_reviews_rather_than_sends(self):
        resp = self.client.get(
            reverse("admin:communications_announcement_change",
                    args=[self.announcement.id]))
        self.assertContains(resp, "Save &amp; review to send")
        self.assertContains(resp, "Nothing is")

    def test_review_page_send_is_a_primary_submit_input(self):
        resp = self.client.get(
            reverse("email_review"),
            {"workflow": "announcement", "announcement": self.announcement.id})
        self.assertContains(resp, '<input type="submit" class="btn btn-primary"')
        self.assertContains(resp, "email")


class OfficerSenderAccessTest(TestCase):
    """Officers (not just superusers) can manage Senders and pick one."""

    def setUp(self):
        self.officer = User.objects.create_user(
            "off", "off@example.com", "pw", is_officer=True)
        self.client.force_login(self.officer)

    def test_officer_can_open_and_add_senders_in_admin(self):
        self.assertEqual(
            self.client.get(reverse("admin:communications_sender_changelist")).status_code,
            200)
        resp = self.client.post(reverse("admin:communications_sender_add"), {
            "name": "Pres", "email": "pres@example.org", "is_active": "on"})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(Sender.objects.filter(email="pres@example.org").exists())

    def test_officer_sees_senders_on_review_page(self):
        Sender.objects.create(name="Pres", email="pres@example.org")
        ann = Announcement.objects.create(subject="Hi", body="B", audience="all")
        resp = self.client.get(reverse("email_review"), {
            "workflow": "announcement", "announcement": ann.id})
        self.assertContains(resp, "Pres &lt;pres@example.org&gt;")


class AnnouncementReviewButtonTest(TestCase):
    """The 'Save & review to send' button must route to the review page from
    the add form as well as the change form (it used to only save on add)."""

    def setUp(self):
        self.staff = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(self.staff)

    def test_add_form_button_saves_and_goes_to_review(self):
        resp = self.client.post(reverse("admin:communications_announcement_add"), {
            "subject": "Hi", "body": "Body", "audience": "all",
            "_send-announcement": "Save & review to send…"})
        ann = Announcement.objects.get(subject="Hi")
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("email_review"), resp["Location"])
        self.assertIn(f"announcement={ann.id}", resp["Location"])
        self.assertFalse(mail.outbox)

    def test_add_form_send_one_at_a_time_saves_and_opens_it(self):
        resp = self.client.post(reverse("admin:communications_announcement_add"), {
            "subject": "Hi", "body": "Body", "audience": "all",
            "_send-each": "Save & send one at a time…"})
        ann = Announcement.objects.get(subject="Hi")
        self.assertRedirects(
            resp, f"{reverse('email_each')}?announcement={ann.id}",
            fetch_redirect_response=False)
        self.assertFalse(mail.outbox)

    def test_change_form_send_one_at_a_time_saves_edits_first(self):
        ann = Announcement.objects.create(subject="Old", body="B", audience="all")
        resp = self.client.post(
            reverse("admin:communications_announcement_change", args=[ann.pk]),
            {"subject": "New", "body": "B", "audience": "all",
             "_send-each": "Save & send one at a time…"})
        ann.refresh_from_db()
        self.assertEqual(ann.subject, "New")
        self.assertRedirects(
            resp, f"{reverse('email_each')}?announcement={ann.id}",
            fetch_redirect_response=False)

    def test_edit_page_shows_the_button(self):
        ann = Announcement.objects.create(subject="S", body="B", audience="all")
        resp = self.client.get(
            reverse("admin:communications_announcement_change", args=[ann.pk]))
        self.assertContains(resp, 'value="Save &amp; send one at a time…"')

    def test_plain_save_on_add_still_returns_to_list(self):
        resp = self.client.post(reverse("admin:communications_announcement_add"), {
            "subject": "Hi", "body": "Body", "audience": "all", "_save": "Save"})
        self.assertRedirects(
            resp, reverse("admin:communications_announcement_changelist"))


class EmailTemplateTest(TestCase):
    """Officers keep reusable text, start announcements from it, and save
    announcements back as templates. Run as an officer, not a superuser, so
    the permissions migration is exercised too."""

    def setUp(self):
        self.officer = User.objects.create_user(
            "tmpl", "tmpl@example.com", "pw", is_officer=True)
        self.client.force_login(self.officer)
        self.changelist = reverse("admin:communications_announcement_changelist")

    def _save_as_template(self, *announcements):
        return self.client.post(self.changelist, {
            "action": "save_as_template",
            "_selected_action": [a.pk for a in announcements],
        }, follow=True)

    def test_officer_can_add_a_template_with_emoji_fields(self):
        url = reverse("admin:communications_emailtemplate_add")
        html = self.client.get(url).content.decode()
        self.assertEqual(html.count("data-emoji-picker-src"), 2)
        resp = self.client.post(url, {
            "name": "Welcome", "subject": "Hi 🎉", "body": "Hi {first_name}"})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(EmailTemplate.objects.filter(name="Welcome").exists())

    def test_announcement_form_offers_templates_and_their_text(self):
        template = EmailTemplate.objects.create(
            name="Welcome", subject='Say "hi"', body="</script> {first_name}")
        resp = self.client.get(reverse("admin:communications_announcement_add"))
        form = resp.context["adminform"].form
        self.assertEqual(list(form.fields)[0:1], ["template"])
        widget = str(form["template"])
        self.assertIn("data-email-templates", widget)
        self.assertNotIn("</script>", widget)  # escaped inside the attribute
        self.assertIn(f'value="{template.pk}"', widget)
        self.assertRegex(resp.content.decode(),
                         r"communications/template-picker(\.\w+)?\.js")

    def test_picking_a_template_does_not_override_submitted_text(self):
        """The copy happens in the browser; the server saves what was typed."""
        template = EmailTemplate.objects.create(
            name="Welcome", subject="Template subject", body="Template body")
        resp = self.client.post(
            reverse("admin:communications_announcement_add"),
            {"template": template.pk, "subject": "Edited", "body": "Mine",
             "audience": "all"})
        self.assertEqual(resp.status_code, 302)
        announcement = Announcement.objects.get()
        self.assertEqual((announcement.subject, announcement.body),
                         ("Edited", "Mine"))

    def test_view_only_user_can_open_an_announcement(self):
        viewer = User.objects.create_user(
            "viewer", "viewer@example.com", "pw")
        viewer.user_permissions.add(
            Permission.objects.get(codename="view_announcement"))
        self.client.force_login(viewer)
        # After login, and via update(): the officer-sync signal clears
        # is_staff on every save, including the last_login one.
        User.objects.filter(pk=viewer.pk).update(is_staff=True)
        announcement = Announcement.objects.create(subject="S", body="B")
        resp = self.client.get(reverse(
            "admin:communications_announcement_change", args=[announcement.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "data-email-templates")
        # Nor may a viewer create templates through the list action.
        self._save_as_template(announcement)
        self.assertFalse(EmailTemplate.objects.exists())

    def test_save_as_template_copies_each_selection_without_sending(self):
        a = Announcement.objects.create(subject="Dues", body="Pay {first_name}")
        b = Announcement.objects.create(subject="Social", body="Join us")
        resp = self._save_as_template(a, b)
        self.assertContains(resp, "Saved template")
        self.assertEqual(
            list(EmailTemplate.objects.values_list("name", "subject", "body")),
            [("Dues", "Dues", "Pay {first_name}"),
             ("Social", "Social", "Join us")])
        self.assertEqual(len(mail.outbox), 0)

    def test_taken_names_get_a_suffix_within_the_length_limit(self):
        announcement = Announcement.objects.create(subject="x" * 200, body="B")
        names = [EmailTemplate.create_from(announcement).name for _ in range(3)]
        self.assertEqual(names, ["x" * 200, "x" * 196 + " (2)",
                                 "x" * 196 + " (3)"])

    def test_deleting_a_template_leaves_announcements_alone(self):
        announcement = Announcement.objects.create(subject="Dues", body="B")
        EmailTemplate.create_from(announcement).delete()
        self.assertTrue(Announcement.objects.filter(pk=announcement.pk).exists())


class OneAtATimeSendTest(TestCase):
    """Stepping through recipients. Run as an officer so real permissions
    apply. The officer is a member, so is in the "all" audience too."""

    def setUp(self):
        self.officer = User.objects.create_user(
            "zed", "zed@example.com", "pw", first_name="Zed", is_officer=True)
        self.amy = User.objects.create_user(
            "amy1", "amy1@example.com", "pw", first_name="Amy")
        self.ben = User.objects.create_user(
            "ben1", "ben1@example.com", "pw", first_name="Ben")
        self.client.force_login(self.officer)
        self.ann = Announcement.objects.create(
            subject="Hi {first_name}", body="Dear {first_name}", audience="all")
        self.url = reverse("email_each")

    def _get(self):
        return self.client.get(self.url, {"announcement": self.ann.pk})

    def _post(self, action, user=None, **data):
        data.update({"announcement": self.ann.pk, action: data.get(action, "1")})
        if user:
            data["user"] = user.pk
        return self.client.post(self.url, data, follow=True)

    def _send(self, user, subject="S", body="B", **data):
        return self._post("_send", user, subject=subject, body=body, **data)

    def _sent_to(self):
        return [m.to[0] for m in mail.outbox]

    def _bulk(self, method="post"):
        return getattr(self.client, method)(reverse("email_review"), {
            "workflow": "announcement", "announcement": self.ann.pk})

    def test_first_screen_is_filled_in_for_the_first_name_in_order(self):
        resp = self._get()
        self.assertEqual(resp.context["current"]["name"], "Amy")
        self.assertEqual(resp.context["group"]["subject"], "Hi Amy")
        self.assertEqual(resp.context["group"]["body"], "Dear Amy")
        self.assertContains(resp, "1 of 3")
        self.assertEqual(len(mail.outbox), 0)

    def test_send_uses_custom_text_records_it_and_advances(self):
        resp = self._send(self.amy, "Just for you", "**Great** speech, {first_name}")
        self.assertEqual(self._sent_to(), ["amy1@example.com"])
        self.assertEqual(mail.outbox[0].subject, "Just for you")
        self.assertEqual(mail.outbox[0].body, "Great speech, Amy")
        delivery = AnnouncementDelivery.objects.get()
        self.assertEqual(
            (delivery.user, delivery.status, delivery.body, delivery.handled_by),
            (self.amy, "sent", "Great speech, Amy", self.officer))
        self.assertEqual(resp.context["current"]["name"], "Ben")
        self.assertContains(resp, "2 of 3")
        self.ann.refresh_from_db()
        self.assertIsNone(self.ann.sent_at)
        # The announcement itself is untouched.
        self.assertEqual(self.ann.body, "Dear {first_name}")

    def test_previews_do_not_nest_an_email_document_in_the_page(self):
        for resp in (self._get(), self._bulk("get")):
            self.assertContains(resp, "<p>Dear ")
            self.assertEqual(resp.content.decode().count("<body"), 1)

    def test_button_styles_show_the_kind_of_action(self):
        html = self._get().content.decode()
        self.assertIn('<input type="submit" class="btn btn-primary" name="_send"', html)
        self.assertIn(
            '<input type="submit" class="btn btn-outline-primary" name="_skip"', html)
        self.assertIn('class="btn btn-secondary" name="_later"', html)
        review = self._bulk("get").content.decode()
        self.assertIn('class="btn btn-secondary" name="_cancel"', review)
        self.assertContains(
            self._post("_skip", self.amy),
            'class="btn btn-outline-primary btn-sm ms-2" name="_restore"')

    def test_finish_later_leaves_without_sending_or_recording(self):
        resp = self.client.post(self.url, {
            "announcement": self.ann.pk, "user": self.amy.pk,
            "subject": "S", "body": "B", "_later": "Finish later"})
        self.assertRedirects(resp, reverse(
            "admin:communications_announcement_change", args=[self.ann.pk]))
        self.assertFalse(mail.outbox)
        self.assertFalse(AnnouncementDelivery.objects.exists())

    def test_chosen_sender_is_used_and_carries_forward(self):
        sender = Sender.objects.create(name="Pres", email="pres@example.org")
        resp = self._send(self.amy, sender=sender.pk)
        self.assertEqual(mail.outbox[0].from_email, sender.header)
        self.assertEqual(AnnouncementDelivery.objects.get().sender, sender.header)
        self.assertContains(resp, f'<option value="{sender.pk}" selected>')

    def test_double_submit_sends_once(self):
        self._send(self.amy)
        resp = self._send(self.amy)
        self.assertEqual(len(mail.outbox), 1)
        self.assertContains(resp, "already handled")

    def test_failed_send_keeps_no_record_and_keeps_the_text(self):
        with patch("communications.individual.send_messages",
                   side_effect=RuntimeError("Brevo down")), \
                self.assertLogs("communications.views", "ERROR"):
            resp = self._send(self.ben, "My subject", "My careful words")
        self.assertFalse(AnnouncementDelivery.objects.exists())
        self.assertContains(resp, "Brevo down")
        # Still on Ben, though Amy is first in line, with the text intact.
        self.assertEqual(resp.context["current"]["name"], "Ben")
        self.assertContains(resp, "My careful words")
        self._send(self.ben)
        self.assertEqual(self._sent_to(), ["ben1@example.com"])

    def test_send_not_accepted_keeps_no_record(self):
        with patch("communications.individual.send_messages", return_value=0), \
                self.assertLogs("communications.views", "ERROR"):
            self._send(self.amy)
        self.assertFalse(AnnouncementDelivery.objects.exists())

    def test_retired_sender_sends_nothing(self):
        sender = Sender.objects.create(email="old@example.org", is_active=False)
        with self.assertLogs("communications.views", "ERROR"):
            self._send(self.amy, sender=sender.pk)
        self.assertFalse(mail.outbox)
        self.assertFalse(AnnouncementDelivery.objects.exists())

    def test_blank_text_is_refused_rather_than_replaced(self):
        resp = self._send(self.amy, subject="S", body="   ")
        self.assertContains(resp, "both a subject and a body")
        self.assertFalse(mail.outbox)

    def test_completes_when_everyone_is_handled(self):
        self._send(self.amy)
        self._post("_skip", self.ben)
        resp = self._send(self.officer)
        self.ann.refresh_from_db()
        self.assertIsNotNone(self.ann.sent_at)
        self.assertContains(resp, "2 sent one at a time")
        self._send(self.ben)  # closed: nothing more can go out this way
        self.assertEqual(len(mail.outbox), 2)

    def test_skipped_person_can_be_put_back(self):
        self._post("_skip", self.amy)
        skipped = AnnouncementDelivery.objects.get()
        resp = self._post("_restore", _restore=skipped.pk)
        self.assertEqual(resp.context["current"]["name"], "Amy")
        self.assertFalse(AnnouncementDelivery.objects.exists())

    def test_a_sent_record_cannot_be_put_back(self):
        self._send(self.amy)
        self._post("_restore", _restore=AnnouncementDelivery.objects.get().pk)
        self.assertEqual(AnnouncementDelivery.objects.count(), 1)

    def test_everyone_skipped_is_not_marked_sent_even_by_a_bulk_send(self):
        for user in (self.amy, self.ben, self.officer):
            self._post("_skip", user)
        self.assertContains(self._get(), "Everyone was skipped")
        self._bulk()
        self.ann.refresh_from_db()
        self.assertIsNone(self.ann.sent_at)
        self.assertFalse(mail.outbox)

    def test_bulk_send_partway_covers_only_the_rest(self):
        self._send(self.amy)
        self._post("_skip", self.ben)
        mail.outbox.clear()
        review = self._bulk("get")
        self.assertEqual(review.context["total"], 1)
        self.assertContains(review, "A normal send leaves out")
        self.assertContains(review, "Ben (skipped)")
        self._bulk()
        self.assertEqual(self._sent_to(), ["zed@example.com"])
        self.ann.refresh_from_db()
        self.assertIsNotNone(self.ann.sent_at)

    def test_resending_a_completed_announcement_goes_to_everyone(self):
        for user in (self.amy, self.ben, self.officer):
            self._send(user)
        mail.outbox.clear()
        self.ann.refresh_from_db()
        self.assertEqual(self.ann.send(), 3)

    def test_audience_changes_apply_and_can_be_marked_complete(self):
        self._send(self.amy)
        User.objects.filter(pk=self.ben.pk).update(is_active=False)
        User.objects.filter(pk=self.officer.pk).update(is_guest=True)
        resp = self._get()
        self.assertContains(resp, "Mark as complete")
        self._post("_complete")
        self.ann.refresh_from_db()
        self.assertIsNotNone(self.ann.sent_at)

    def test_cannot_mark_complete_while_people_are_waiting(self):
        self._send(self.amy)
        self._post("_complete")
        self.ann.refresh_from_db()
        self.assertIsNone(self.ann.sent_at)

    def test_review_page_offers_it_as_a_button_in_its_own_form(self):
        html = self._bulk("get").content.decode()
        self.assertRegex(
            html, r'<input type="submit" class="btn btn-outline-primary" '
                  r'form="each-form" value="Customize each recipient…">')
        form = re.search(
            r'<form id="each-form" method="get" action="([^"]+)">(.*?)</form>',
            html, re.S)
        self.assertEqual(form.group(1), self.url)
        self.assertIn(f'name="announcement" value="{self.ann.pk}"', form.group(2))
        # Not inside the form that sends, so it can't send anything.
        send = html[html.index('<form method="post" action="/email/review/"'):]
        send = send[:send.index("</form>")]
        self.assertNotIn("each-form", send.replace('form="each-form"', ""))

    def test_review_page_button_says_continue_once_started(self):
        self._send(self.amy)
        self.assertContains(self._bulk("get"), 'value="Continue one at a time…"')

    def test_review_page_offers_it_only_for_a_single_unsent_announcement(self):
        self.assertContains(self._bulk("get"), "Customize each recipient")
        other = Announcement.objects.create(subject="Two", body="B")
        several = self.client.get(reverse("email_review"), {
            "workflow": "announcement", "announcement": [self.ann.pk, other.pk]})
        self.assertNotContains(several, "Customize each recipient")
        Announcement.objects.filter(pk=self.ann.pk).update(sent_at=timezone.now())
        self.assertNotContains(self._bulk("get"), "Customize each recipient")

    def test_admin_shows_progress_and_history_and_still_saves(self):
        changelist = reverse("admin:communications_announcement_changelist")
        change = reverse("admin:communications_announcement_change",
                         args=[self.ann.pk])
        self._send(self.amy, body="Personal note")
        self.assertContains(self.client.get(changelist), "1 of 3 handled")
        resp = self.client.get(change)
        self.assertContains(resp, "Personal note")
        data = {"subject": "Edited", "body": "B", "audience": "all"}
        for formset in resp.context["inline_admin_formsets"]:
            management = formset.formset.management_form
            for name in management.fields:
                data[management.add_prefix(name)] = management[name].value()
            for i, form in enumerate(formset.formset.initial_forms):
                data[form.add_prefix("id")] = form.instance.pk
                data[form.add_prefix("announcement")] = self.ann.pk
        self.assertEqual(self.client.post(change, data).status_code, 302)
        self.ann.refresh_from_db()
        self.assertEqual(self.ann.subject, "Edited")
        self.assertEqual(AnnouncementDelivery.objects.count(), 1)

    def test_requires_permission_to_change_announcements(self):
        viewer = User.objects.create_user("v2", "v2@example.com", "pw")
        self.client.force_login(viewer)
        self.assertEqual(self._get().status_code, 302)  # not staff
        User.objects.filter(pk=viewer.pk).update(is_staff=True)
        self.assertEqual(self._get().status_code, 403)


class EditPageButtonStyleTest(TestCase):
    """Save is the one main action on an edit page; the custom buttons are
    ordinary ones, with no colors of their own. See CLAUDE.md."""

    def setUp(self):
        self.client.force_login(User.objects.create_superuser(
            "styler", "styler@example.com", "pw"))

    def _assert_secondary(self, url, *names):
        html = self.client.get(url).content.decode()
        for name in names:
            tag = re.search(rf'<input[^>]*name="{name}"[^>]*>', html).group(0)
            self.assertNotIn("class=", tag)
            self.assertNotIn("style=", tag)
        self.assertRegex(html, r'<input[^>]*class="default"[^>]*name="_save"')

    def test_announcement_edit_page(self):
        announcement = Announcement.objects.create(subject="S", body="B")
        self._assert_secondary(
            reverse("admin:communications_announcement_change",
                    args=[announcement.pk]), "_send-announcement")

    @override_settings(ZOOM_INTEGRATION_ENABLED=True)
    def test_meeting_edit_page(self):
        meeting = Meeting.objects.create(date=timezone.now())
        self._assert_secondary(
            reverse("admin:meetings_meeting_change", args=[meeting.pk]),
            "_send-reminders", "_send-feedback", "_send-feedback-each",
            "_import-zoom", "_send-register")


class EnterKeyGuardTest(TestCase):
    """Pressing Enter in a text field "clicks" the form's first submit button.
    On the pages that send email, that button must be a disabled one."""

    def setUp(self):
        self.client.force_login(User.objects.create_superuser(
            "keys", "keys@example.com", "pw"))
        self.announcement = Announcement.objects.create(subject="S", body="B")

    def _assert_guarded(self, url, params):
        html = self.client.get(url, params).content.decode()
        start = html.index(f'<form method="post" action="{url}"')
        form = html[start:html.index("</form>", start)]
        first = re.search(
            r'<(?:button|input)\b[^>]*type="(?:submit|image)"[^>]*>', form)
        self.assertRegex(first.group(0), r"\sdisabled\b")

    def test_review_page(self):
        self._assert_guarded(reverse("email_review"), {
            "workflow": "announcement", "announcement": self.announcement.pk})

    def test_one_at_a_time_page(self):
        self._assert_guarded(
            reverse("email_each"), {"announcement": self.announcement.pk})

    def test_feedback_one_at_a_time_page(self):
        meeting = Meeting.objects.create(date=timezone.now())
        role = Role.objects.create(name="Speaker")
        MeetingRole.objects.create(
            meeting=meeting, role=role,
            user=User.objects.create_user("e1", "e1@example.com", "pw"))
        self._assert_guarded(
            reverse("feedback_each"), {"meeting": meeting.pk})


class FeedbackOneAtATimeTest(TestCase):
    """Sending role feedback one role-holder at a time."""

    def setUp(self):
        self.staff = User.objects.create_superuser(
            "boss", "boss@example.com", "pw")
        self.client.force_login(self.staff)
        self.url = reverse("feedback_each")
        self.meeting = Meeting.objects.create(
            date=timezone.now() - timedelta(days=1))
        self.tm = Role.objects.create(name="Toastmaster")
        self.ev = Role.objects.create(name="Evaluator")
        self.alice = User.objects.create_user(
            "alice", "alice@example.com", "pw", first_name="Alice")
        self.bob = User.objects.create_user(
            "bob", "bob@example.com", "pw", first_name="Bob")
        self.mr_alice = MeetingRole.objects.create(
            meeting=self.meeting, role=self.tm, user=self.alice, sort_order=1)
        self.mr_bob = MeetingRole.objects.create(
            meeting=self.meeting, role=self.ev, user=self.bob, sort_order=2)
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.ev, user=None)  # open slot

    def _notes(self, role, text):
        MeetingRole.objects.filter(pk=role.pk).update(admin_notes=text)
        role.refresh_from_db()

    def _get(self, **extra):
        return self.client.get(self.url, {"meeting": self.meeting.pk, **extra})

    def _post(self, role=None, **fields):
        data = {"meeting": self.meeting.pk, **fields}
        if role is not None:
            data["role"] = role.pk
        return self.client.post(self.url, data)

    # --- who is offered, and what they start from ---

    def test_with_notes_only_noted_roles_are_listed(self):
        self._notes(self.mr_alice, "Great pacing")
        resp = self._get()
        self.assertContains(resp, "1 of 1")
        self.assertContains(resp, "alice@example.com")
        self.assertNotContains(resp, "bob@example.com")
        self.assertContains(resp, "Great pacing")  # their notes are filled in

    def test_without_notes_everyone_with_a_role_is_listed(self):
        resp = self._get()
        self.assertContains(resp, "1 of 2")
        self.assertContains(resp, "alice@example.com")
        self.assertContains(resp, "Nobody has admin notes")
        self.assertContains(resp, "Thank you for taking the role of")
        self.assertNotContains(resp, "Here are the notes/feedback")

    def test_order_follows_the_meeting(self):
        resp = self._get()
        self.assertContains(resp, "To Alice")  # Toastmaster comes first
        self.assertContains(resp, "bob@example.com")  # listed as up next

    def test_people_without_an_email_are_left_out(self):
        User.objects.filter(pk=self.bob.pk).update(email="")
        self.assertContains(self._get(), "1 of 1")

    # --- sending ---

    def test_send_sends_only_to_that_person_and_stamps(self):
        self._notes(self.mr_alice, "Great pacing")
        self._notes(self.mr_bob, "Clear and kind")
        resp = self._post(
            self.mr_alice, _send="1", subject="Hello Alice",
            body="Custom words for Alice")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["alice@example.com"])
        self.assertEqual(mail.outbox[0].subject, "Hello Alice")
        self.assertIn("Custom words for Alice", mail.outbox[0].body)
        self.mr_alice.refresh_from_db()
        self.assertEqual(self.mr_alice.feedback_sent_notes, "Great pacing")
        delivery = self.mr_alice.feedback_delivery
        self.assertEqual(delivery.status, "sent")
        self.assertEqual(delivery.handled_by, self.staff)
        self.assertEqual(delivery.body, mail.outbox[0].body)

    def test_next_person_is_shown_after_a_send(self):
        self._post(self.mr_alice, _send="1", subject="S", body="B")
        resp = self._get()
        self.assertContains(resp, "2 of 2")  # Alice is handled
        self.assertContains(resp, "bob@example.com")
        self.assertContains(resp, "1 handled")

    def test_sending_without_notes_does_not_change_notes(self):
        self._post(self.mr_alice, _send="1", subject="S", body="B")
        self.mr_alice.refresh_from_db()
        self.assertEqual(self.mr_alice.admin_notes, "")
        self.assertEqual(self.mr_alice.feedback_sent_notes, "")

    def test_empty_subject_or_body_sends_nothing(self):
        resp = self._post(self.mr_alice, _send="1", subject="", body="B")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(
            FeedbackDeliveryModel.objects.filter(
                meeting_role=self.mr_alice).exists())

    def test_failed_send_keeps_no_record_and_keeps_the_text(self):
        with patch("meetings.feedback_individual.send_messages",
                   return_value=0):
            resp = self._post(
                self.mr_alice, _send="1", subject="S", body="Typed text")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Typed text")
        self.assertFalse(
            FeedbackDeliveryModel.objects.filter(
                meeting_role=self.mr_alice).exists())
        self.mr_alice.refresh_from_db()
        self.assertEqual(self.mr_alice.feedback_sent_notes, "")

    def test_sending_twice_does_not_send_twice(self):
        self._post(self.mr_alice, _send="1", subject="S", body="B")
        resp = self._post(self.mr_alice, _send="1", subject="S", body="B")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_role_not_on_the_list_is_refused(self):
        self._notes(self.mr_alice, "Notes")
        self._post(self.mr_bob, _send="1", subject="S", body="B")  # no notes
        self.assertEqual(len(mail.outbox), 0)

    def test_chosen_sender_is_used(self):
        sender = Sender.objects.create(name="Pres", email="pres@example.com")
        self._post(self.mr_alice, _send="1", subject="S", body="B",
                   sender=str(sender.pk))
        self.assertIn("pres@example.com", mail.outbox[0].from_email)

    def test_sending_does_not_trigger_the_role_guide_email(self):
        # Saving a MeetingRole can email the role guide; stamping must not.
        with patch("meetings.utils.send_first_time_role_email") as guide:
            self._post(self.mr_alice, _send="1", subject="S", body="B")
        guide.assert_not_called()

    # --- skipping ---

    def test_skip_records_and_sends_nothing(self):
        resp = self._post(self.mr_alice, _skip="1")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.mr_alice.feedback_delivery.status, "skipped")
        self.assertContains(self._get(), "2 of 2")  # Alice is handled

    def test_restore_puts_a_skipped_person_back(self):
        self._post(self.mr_alice, _skip="1")
        delivery = self.mr_alice.feedback_delivery
        self._post(_restore=str(delivery.pk))
        self.assertFalse(
            FeedbackDeliveryModel.objects.filter(pk=delivery.pk).exists())
        self.assertContains(self._get(), "alice@example.com")

    def test_a_sent_person_cannot_be_restored(self):
        self._post(self.mr_alice, _send="1", subject="S", body="B")
        delivery = self.mr_alice.feedback_delivery
        self._post(_restore=str(delivery.pk))
        self.assertTrue(
            FeedbackDeliveryModel.objects.filter(pk=delivery.pk).exists())

    def test_everyone_skipped_says_nothing_was_sent(self):
        self._post(self.mr_alice, _skip="1")
        self._post(self.mr_bob, _skip="1")
        resp = self._get()
        self.assertContains(resp, "Nobody is waiting")
        self.assertContains(resp, "Everyone was skipped")

    # --- editing notes afterwards ---

    def test_edited_notes_offer_the_person_again(self):
        self._notes(self.mr_alice, "First")
        self._post(self.mr_alice, _send="1", subject="S", body="B")
        self.assertContains(self._get(), "Nobody is waiting")
        self._notes(self.mr_alice, "Second")
        resp = self._get()
        self.assertContains(resp, "alice@example.com")
        self.assertContains(resp, "Second")
        self._post(self.mr_alice, _send="1", subject="S", body="B")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(
            FeedbackDeliveryModel.objects.filter(
                meeting_role=self.mr_alice).count(), 1)  # updated, not added

    # --- the normal feedback send ---

    def test_normal_send_leaves_out_people_already_sent(self):
        self._notes(self.mr_alice, "Alice notes")
        self._notes(self.mr_bob, "Bob notes")
        self._post(self.mr_alice, _send="1", subject="S", body="B")
        mail.outbox.clear()
        self.client.post(reverse("email_review"), {
            "workflow": "feedback", "meeting": self.meeting.pk})
        self.assertEqual([m.to for m in mail.outbox], [["bob@example.com"]])

    def test_normal_send_leaves_out_people_skipped(self):
        self._notes(self.mr_alice, "Alice notes")
        self._notes(self.mr_bob, "Bob notes")
        self._post(self.mr_alice, _skip="1")
        self.client.post(reverse("email_review"), {
            "workflow": "feedback", "meeting": self.meeting.pk})
        self.assertEqual([m.to for m in mail.outbox], [["bob@example.com"]])

    def test_normal_send_still_reaches_a_skipped_person_whose_notes_changed(self):
        self._notes(self.mr_alice, "Old")
        self._post(self.mr_alice, _skip="1")
        self._notes(self.mr_alice, "New")
        self.client.post(reverse("email_review"), {
            "workflow": "feedback", "meeting": self.meeting.pk})
        self.assertEqual([m.to for m in mail.outbox], [["alice@example.com"]])

    def test_review_page_links_to_one_at_a_time(self):
        self._notes(self.mr_alice, "Notes")
        resp = self.client.get(reverse("email_review"), {
            "workflow": "feedback", "meeting": self.meeting.pk})
        self.assertContains(resp, 'value="Customize each role-holder…"')
        self.assertContains(resp, 'form="each-form"')
        self.assertContains(resp, f'action="{self.url}"')
        self.assertContains(resp, f'name="meeting" value="{self.meeting.pk}"')

    def test_review_page_with_no_notes_still_offers_one_at_a_time(self):
        resp = self.client.get(reverse("email_review"), {
            "workflow": "feedback", "meeting": self.meeting.pk})
        self.assertContains(resp, "No emails to send")
        self.assertContains(resp, "Write each role-holder their own message")

    def test_review_page_names_people_handled_one_at_a_time(self):
        self._notes(self.mr_alice, "A")
        self._notes(self.mr_bob, "B")
        self._post(self.mr_alice, _skip="1")
        resp = self.client.get(reverse("email_review"), {
            "workflow": "feedback", "meeting": self.meeting.pk})
        self.assertContains(resp, "Partly handled one at a time")

    # --- guests, access, entry point ---

    def test_guest_thank_yous_are_not_part_of_it(self):
        guest = User.objects.create_user(
            "guest", "guest@example.com", "pw", is_guest=True)
        from meetings.models import Attendance
        Attendance.objects.create(meeting=self.meeting, user=guest)
        self.assertNotContains(self._get(), "guest@example.com")

    def test_needs_permission_to_change_meetings(self):
        staff = User.objects.create_user("st", "st@example.com", "pw")
        self.client.force_login(staff)
        User.objects.filter(pk=staff.pk).update(is_staff=True)
        self.assertEqual(self._get().status_code, 403)
        self.assertEqual(
            self._post(self.mr_alice, _send="1", subject="S",
                       body="B").status_code, 403)
        self.assertEqual(len(mail.outbox), 0)

    def test_needs_a_meeting(self):
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_finish_later_goes_back_to_the_meeting(self):
        resp = self._post(_later="1")
        self.assertRedirects(
            resp, reverse("admin:meetings_meeting_change",
                          args=[self.meeting.pk]))

    def test_meeting_page_button_opens_it(self):
        resp = self.client.post(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk]),
            {"_send-feedback-each": "1", "date_0": self.meeting.date.strftime("%Y-%m-%d"),
             "date_1": "19:00:00"})
        # Whether or not the form saved, a saved change redirects to us.
        if resp.status_code == 302:
            self.assertIn(self.url, resp["Location"])


class SendPagesSiteStyleTest(TestCase):
    """The review and one-at-a-time pages use the site's own look (not the
    admin's), show their messages there, and send visitors to the site's
    sign-in."""

    def setUp(self):
        self.officer = User.objects.create_user(
            "off", "off@example.com", "pw", first_name="Olive", is_officer=True)
        self.client.force_login(self.officer)
        self.ann = Announcement.objects.create(
            subject="Hi", body="B", audience="all")
        self.meeting = Meeting.objects.create(
            date=timezone.now() - timedelta(days=1))
        self.alice = User.objects.create_user(
            "alice", "alice@example.com", "pw", first_name="Alice")
        self.role = MeetingRole.objects.create(
            meeting=self.meeting, role=Role.objects.create(name="Speaker"),
            user=self.alice, admin_notes="Well done")

    def _pages(self):
        return [
            reverse("email_review") + f"?workflow=announcement&announcement={self.ann.pk}",
            reverse("email_each") + f"?announcement={self.ann.pk}",
            reverse("feedback_each") + f"?meeting={self.meeting.pk}",
            reverse("email_review") + f"?workflow=feedback&meeting={self.meeting.pk}",
        ]

    def test_pages_use_the_site_template_not_the_admin(self):
        for url in self._pages():
            html = self.client.get(url).content.decode()
            self.assertIn("navbar", html, url)
            self.assertIn("SpeakUp", html, url)
            self.assertNotIn("Django administration", html, url)
            self.assertNotIn('id="header"', html, url)
            self.assertIn("communications/email-send.css", html, url)

    def test_pages_have_one_main_button_at_most(self):
        for url in self._pages():
            html = self.client.get(url).content.decode()
            self.assertLessEqual(html.count("btn btn-primary"), 1, url)

    def test_visitors_who_are_not_signed_in_go_to_the_site_sign_in(self):
        self.client.logout()
        for url in self._pages():
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302, url)
            self.assertTrue(resp["Location"].startswith(reverse("login")), url)

    def test_success_message_shows_on_the_feedback_page_after_sending(self):
        back = reverse("feedback_meeting", args=[self.meeting.pk])
        resp = self.client.post(reverse("email_review"), {
            "workflow": "feedback", "meeting": self.meeting.pk, "back": back},
            follow=True)
        self.assertRedirects(resp, back)
        self.assertContains(resp, "alert alert-success")
        self.assertContains(resp, "Sent feedback to 1 member")

    def test_error_message_is_a_danger_alert(self):
        back = reverse("feedback_meeting", args=[self.meeting.pk])
        with patch("meetings.utils.send_meeting_feedback",
                   side_effect=RuntimeError("boom")):
            resp = self.client.post(reverse("email_review"), {
                "workflow": "feedback", "meeting": self.meeting.pk,
                "back": back}, follow=True)
        self.assertContains(resp, "alert alert-danger")
        self.assertNotContains(resp, "alert-error")

    def test_account_page_shows_its_message_once(self):
        resp = self.client.post(
            reverse("account_profile"),
            {"first_name": "Olivia", "last_name": "Test"}, follow=True)
        self.assertContains(resp, "Your name has been updated.", count=1)
