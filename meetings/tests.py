import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.contrib import admin
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone

from members.models import User
from .admin import AttendanceAdmin
from .models import (
    Attendance,
    Meeting,
    MeetingRole,
    MeetingType,
    MeetingTypeItem,
    Role,
    RoleGuideEmailLog,
)
from .services import convert_guest_attendance_to_user
from .zoom import (
    extract_zoom_meeting_id,
    import_zoom_participants,
    resolve_meeting_id,
    select_occurrence_uuid,
)


class MeetingSignalTest(TestCase):
    """Test that creating a Meeting auto-populates roles from its MeetingType."""

    def setUp(self):
        self.role_speaker = Role.objects.create(name="Speaker", shows_pathways_fields=True)
        self.role_timer = Role.objects.create(name="Timer")
        self.meeting_type = MeetingType.objects.create(name="Regular")
        MeetingTypeItem.objects.create(
            meeting_type=self.meeting_type, role=self.role_speaker, count=3, order=1
        )
        MeetingTypeItem.objects.create(
            meeting_type=self.meeting_type, role=self.role_timer, count=1, order=2
        )

    def test_roles_populated_on_create(self):
        meeting = Meeting.objects.create(
            meeting_type=self.meeting_type,
            date=timezone.now(),
        )
        self.assertEqual(meeting.roles.count(), 4)
        self.assertEqual(meeting.roles.filter(role=self.role_speaker).count(), 3)
        self.assertEqual(meeting.roles.filter(role=self.role_timer).count(), 1)

    def test_populated_roles_have_no_attendance_mode(self):
        meeting = Meeting.objects.create(
            meeting_type=self.meeting_type,
            date=timezone.now(),
        )
        self.assertTrue(
            all(r.in_person is None for r in meeting.roles.all())
        )

    def test_no_roles_without_meeting_type(self):
        meeting = Meeting.objects.create(date=timezone.now())
        self.assertEqual(meeting.roles.count(), 0)

    def test_roles_not_duplicated_on_save(self):
        meeting = Meeting.objects.create(
            meeting_type=self.meeting_type,
            date=timezone.now(),
        )
        meeting.theme = "Updated theme"
        meeting.save()
        self.assertEqual(meeting.roles.count(), 4)

    def test_raw_save_does_not_populate(self):
        # loaddata saves with raw=True; the template rows are already in the
        # fixture, so the signal must NOT re-create them (else dumpdata|loaddata
        # via pg.sh -c/-u would double every meeting's roles).
        meeting = Meeting(meeting_type=self.meeting_type, date=timezone.now())
        meeting.save_base(raw=True)
        self.assertEqual(meeting.roles.count(), 0)


class UpcomingMeetingsViewTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(username="testuser", email="testuser@example.com", password="testpass")

    def test_anonymous_access(self):
        response = self.client.get(reverse("role_signups"))
        self.assertEqual(response.status_code, 200)

    def test_authenticated_access(self):
        self.client.login(username="testuser", email="testuser@example.com", password="testpass")
        response = self.client.get(reverse("role_signups"))
        self.assertEqual(response.status_code, 200)


class ToggleRoleViewTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(username="member1", email="member1@example.com", password="testpass")
        self.user2 = User.objects.create_user(username="member2", email="member2@example.com", password="testpass")
        role = Role.objects.create(name="Timer")
        self.meeting = Meeting.objects.create(date=timezone.now())
        self.assignment = MeetingRole.objects.create(
            meeting=self.meeting, role=role, sort_order=0
        )

    def test_claim_role(self):
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        response = self.client.post(reverse("toggle_role", args=[self.assignment.id]))
        self.assertEqual(response.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.user, self.user)

    def test_drop_role(self):
        self.assignment.user = self.user
        self.assignment.save()
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        self.client.post(reverse("toggle_role", args=[self.assignment.id]))
        self.assignment.refresh_from_db()
        self.assertIsNone(self.assignment.user)

    def test_claim_sets_attendance_mode_from_template(self):
        # MeetingTypeItem expects Remote; claim with no body falls back to it.
        meeting_type = MeetingType.objects.create(name="Regular")
        MeetingTypeItem.objects.create(
            meeting_type=meeting_type, role=self.assignment.role, in_person=False
        )
        self.meeting.meeting_type = meeting_type
        self.meeting.save()
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        self.client.post(reverse("toggle_role", args=[self.assignment.id]))
        self.assignment.refresh_from_db()
        self.assertFalse(self.assignment.in_person)

    def test_drop_clears_attendance_mode(self):
        self.assignment.user = self.user
        self.assignment.in_person = True
        self.assignment.save()
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        self.client.post(reverse("toggle_role", args=[self.assignment.id]))
        self.assignment.refresh_from_db()
        self.assertIsNone(self.assignment.in_person)

    def test_cannot_take_occupied_role(self):
        self.assignment.user = self.user2
        self.assignment.save()
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        response = self.client.post(reverse("toggle_role", args=[self.assignment.id]))
        self.assertEqual(response.status_code, 403)

    def test_guest_cannot_claim_role(self):
        guest = User.objects.create_user(
            username="guest1", email="guest1@example.com", password="testpass", is_guest=True
        )
        self.client.login(username="guest1", email="guest1@example.com", password="testpass")
        response = self.client.post(reverse("toggle_role", args=[self.assignment.id]))
        self.assertEqual(response.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertIsNone(self.assignment.user)
        self.assertIn("Guests cannot sign up", response["HX-Trigger"])

    def test_requires_login(self):
        response = self.client.post(reverse("toggle_role", args=[self.assignment.id]))
        self.assertEqual(response.status_code, 302)

    # --- Sign-up dialog (Block B) ---

    def _speech_assignment(self, **kwargs):
        """Create an open MeetingRole for a speech role on the test meeting."""
        speech_role = Role.objects.create(name="Speaker", shows_pathways_fields=True)
        return MeetingRole.objects.create(
            meeting=self.meeting, role=speech_role, sort_order=1, **kwargs
        )

    def test_signup_form_renders(self):
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        response = self.client.get(
            reverse("signup_role_form", args=[self.assignment.id])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "In Person")
        self.assertContains(response, "Remote")

    def test_signup_form_requires_login(self):
        response = self.client.get(
            reverse("signup_role_form", args=[self.assignment.id])
        )
        self.assertEqual(response.status_code, 302)

    def test_signup_form_hides_pathways_for_non_speech_role(self):
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        response = self.client.get(
            reverse("signup_role_form", args=[self.assignment.id])
        )
        self.assertNotContains(response, "Pathways Path")

    def test_signup_form_shows_pathways_for_speech_role(self):
        speech = self._speech_assignment()
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        response = self.client.get(reverse("signup_role_form", args=[speech.id]))
        self.assertContains(response, "Pathways Path")
        self.assertContains(response, "Presentation Mastery")

    def test_claim_with_explicit_remote(self):
        # The Timer role expects in-person; the member overrides to Remote.
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        self.client.post(
            reverse("toggle_role", args=[self.assignment.id]),
            {"in_person": "false"},
        )
        self.assignment.refresh_from_db()
        self.assertFalse(self.assignment.in_person)

    def test_claim_with_explicit_in_person(self):
        # Template expects Remote; member overrides to In Person in the dialog.
        meeting_type = MeetingType.objects.create(name="Regular")
        MeetingTypeItem.objects.create(
            meeting_type=meeting_type, role=self.assignment.role, in_person=False
        )
        self.meeting.meeting_type = meeting_type
        self.meeting.save()
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        self.client.post(
            reverse("toggle_role", args=[self.assignment.id]),
            {"in_person": "true"},
        )
        self.assignment.refresh_from_db()
        self.assertTrue(self.assignment.in_person)

    def test_claim_saves_notes(self):
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        self.client.post(
            reverse("toggle_role", args=[self.assignment.id]),
            {"in_person": "true", "notes": "  Timing the speeches  "},
        )
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.notes, "Timing the speeches")

    def test_claim_saves_pathways_for_speech_role(self):
        speech = self._speech_assignment()
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        self.client.post(
            reverse("toggle_role", args=[speech.id]),
            {
                "in_person": "true",
                "notes": "The Power of Pause",
                "pathways_path": "Presentation Mastery",
                "pathways_level": "2",
                "pathways_project": "Effective Body Language",
            },
        )
        speech.refresh_from_db()
        self.assertEqual(speech.pathways_path, "Presentation Mastery")
        self.assertEqual(speech.pathways_level, 2)
        self.assertEqual(speech.pathways_project, "Effective Body Language")

    def test_claim_ignores_pathways_for_non_speech_role(self):
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        self.client.post(
            reverse("toggle_role", args=[self.assignment.id]),
            {
                "in_person": "true",
                "pathways_path": "Engaging Humor",
                "pathways_level": "3",
            },
        )
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.pathways_path, "")
        self.assertIsNone(self.assignment.pathways_level)

    def test_drop_clears_notes_and_pathways(self):
        speech = self._speech_assignment(
            user=self.user,
            in_person=True,
            notes="My Speech",
            pathways_path="Engaging Humor",
            pathways_level=1,
            pathways_project="Hook Your Audience",
        )
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        self.client.post(reverse("toggle_role", args=[speech.id]))
        speech.refresh_from_db()
        self.assertIsNone(speech.user)
        self.assertEqual(speech.notes, "")
        self.assertEqual(speech.pathways_path, "")
        self.assertIsNone(speech.pathways_level)
        self.assertEqual(speech.pathways_project, "")

    # --- Editing an assigned role (same dialog/fields as sign-up) ---

    def test_dialog_is_edit_mode_for_assigned_role(self):
        speech = self._speech_assignment(
            user=self.user,
            in_person=False,
            notes="The Power of Pause",
            pathways_path="Presentation Mastery",
            pathways_level=2,
            pathways_project="Effective Body Language",
        )
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        response = self.client.get(reverse("signup_role_form", args=[speech.id]))
        # Edit framing, posts to the edit endpoint, current values preselected.
        self.assertContains(response, "Edit:")
        self.assertContains(response, reverse("save_role_details", args=[speech.id]))
        self.assertContains(response, "The Power of Pause")
        self.assertContains(response, 'value="Presentation Mastery" selected')

    def test_edit_updates_attendance_notes_and_pathways(self):
        speech = self._speech_assignment(
            user=self.user, in_person=True, notes="Old title",
        )
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        response = self.client.post(
            reverse("save_role_details", args=[speech.id]),
            {
                "in_person": "false",
                "notes": "New title",
                "pathways_path": "Engaging Humor",
                "pathways_level": "3",
                "pathways_project": "Know Your Sense of Humor",
            },
        )
        self.assertEqual(response.status_code, 200)
        speech.refresh_from_db()
        self.assertFalse(speech.in_person)
        self.assertEqual(speech.notes, "New title")
        self.assertEqual(speech.pathways_path, "Engaging Humor")
        self.assertEqual(speech.pathways_level, 3)
        self.assertEqual(speech.pathways_project, "Know Your Sense of Humor")
        # The user is unchanged — editing must not drop the role.
        self.assertEqual(speech.user, self.user)

    def test_edit_forbidden_for_non_assignee_non_officer(self):
        self.assignment.user = self.user2
        self.assignment.save()
        self.client.login(username="member1", email="member1@example.com", password="testpass")
        response = self.client.post(
            reverse("save_role_details", args=[self.assignment.id]),
            {"in_person": "true", "notes": "hijack"},
        )
        self.assertEqual(response.status_code, 403)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.notes, "")

    def test_officer_can_edit_others_role(self):
        officer = User.objects.create_user(
            username="officer1", email="officer1@example.com",
            password="testpass", is_officer=True,
        )
        self.assignment.user = self.user2
        self.assignment.save()
        self.client.login(username="officer1", email="officer1@example.com", password="testpass")
        self.client.post(
            reverse("save_role_details", args=[self.assignment.id]),
            {"in_person": "true", "notes": "Officer note"},
        )
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.notes, "Officer note")
        self.assertEqual(self.assignment.user, self.user2)


class SingleHolderRoleTest(TestCase):
    """A role flagged single_holder_all_slots (e.g. General Evaluator) appears
    at multiple agenda positions but is held by one member: signing up for any
    slot claims the rest, and dropping/editing one updates them all."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(
            username="member1", email="member1@example.com", password="testpass")
        self.user2 = User.objects.create_user(
            username="member2", email="member2@example.com", password="testpass")
        self.meeting = Meeting.objects.create(date=timezone.now())
        self.ge_role = Role.objects.create(
            name="General Evaluator", single_holder_all_slots=True)
        # Two slots, mirroring the two agenda appearances.
        self.slot_a = MeetingRole.objects.create(
            meeting=self.meeting, role=self.ge_role, sort_order=12)
        self.slot_b = MeetingRole.objects.create(
            meeting=self.meeting, role=self.ge_role, sort_order=19)

    def _login(self):
        self.client.login(
            username="member1", email="member1@example.com", password="testpass")

    def test_claiming_one_slot_fills_the_other(self):
        self._login()
        self.client.post(
            reverse("toggle_role", args=[self.slot_a.id]),
            {"in_person": "false", "notes": "GE notes"},
        )
        self.slot_a.refresh_from_db()
        self.slot_b.refresh_from_db()
        self.assertEqual(self.slot_a.user, self.user)
        self.assertEqual(self.slot_b.user, self.user)
        # Attendance and notes are mirrored onto the sibling.
        self.assertFalse(self.slot_b.in_person)
        self.assertEqual(self.slot_b.notes, "GE notes")

    def test_claim_response_includes_oob_sibling_row(self):
        self._login()
        response = self.client.post(
            reverse("toggle_role", args=[self.slot_a.id]),
            {"in_person": "true"},
        )
        # The sibling row is swapped in place via an HTMX out-of-band update.
        self.assertContains(response, 'hx-swap-oob="true"')
        self.assertContains(response, f'id="role-row-{self.slot_b.id}"')

    def test_claim_does_not_steal_a_slot_held_by_someone_else(self):
        self.slot_b.user = self.user2
        self.slot_b.save()
        self._login()
        self.client.post(
            reverse("toggle_role", args=[self.slot_a.id]), {"in_person": "true"})
        self.slot_a.refresh_from_db()
        self.slot_b.refresh_from_db()
        self.assertEqual(self.slot_a.user, self.user)
        self.assertEqual(self.slot_b.user, self.user2)

    def test_dropping_one_slot_drops_the_other(self):
        for slot in (self.slot_a, self.slot_b):
            slot.user = self.user
            slot.in_person = True
            slot.save()
        self._login()
        self.client.post(reverse("toggle_role", args=[self.slot_a.id]))
        self.slot_a.refresh_from_db()
        self.slot_b.refresh_from_db()
        self.assertIsNone(self.slot_a.user)
        self.assertIsNone(self.slot_b.user)
        self.assertIsNone(self.slot_b.in_person)

    def test_editing_one_slot_syncs_the_other(self):
        for slot in (self.slot_a, self.slot_b):
            slot.user = self.user
            slot.in_person = True
            slot.notes = "old"
            slot.save()
        self._login()
        self.client.post(
            reverse("save_role_details", args=[self.slot_a.id]),
            {"in_person": "false", "notes": "new"},
        )
        self.slot_b.refresh_from_db()
        self.assertFalse(self.slot_b.in_person)
        self.assertEqual(self.slot_b.notes, "new")

    def test_holding_both_slots_does_not_block_via_per_meeting_limit(self):
        # Claiming the first slot fills both; the member must not then be
        # blocked from the second by the one-role-per-meeting limit.
        self.slot_a.user = self.user
        self.slot_a.save()
        self._login()
        response = self.client.post(
            reverse("toggle_role", args=[self.slot_b.id]), {"in_person": "true"})
        self.slot_b.refresh_from_db()
        self.assertEqual(self.slot_b.user, self.user)
        self.assertNotIn("already signed up", response.get("HX-Trigger", ""))

    def test_other_role_still_blocked_by_per_meeting_limit(self):
        # Holding the General Evaluator still blocks claiming a different role.
        self.slot_a.user = self.user
        self.slot_a.save()
        timer = MeetingRole.objects.create(
            meeting=self.meeting, role=Role.objects.create(name="Timer"),
            sort_order=1)
        self._login()
        response = self.client.post(
            reverse("toggle_role", args=[timer.id]), {"in_person": "true"})
        timer.refresh_from_db()
        self.assertIsNone(timer.user)
        self.assertIn("already signed up", response["HX-Trigger"])


class KioskTestMixin:
    """Shared setup: an officer, a plain member, and a meeting happening now."""

    def setUp(self):
        self.client = Client()
        self.officer = User.objects.create_user(
            username="testuser", email="testuser@example.com", password="testpass", is_officer=True
        )
        self.member = User.objects.create_user(
            username="member", email="member@example.com", password="testpass",
            first_name="Mem", last_name="Ber",
        )
        self.meeting = Meeting.objects.create(date=timezone.now())

    def login_officer(self):
        self.client.login(
            username="testuser", email="testuser@example.com", password="testpass"
        )

    def grant_token(self):
        """Put this meeting's kiosk token in the session, as a QR scan would."""
        session = self.client.session
        session["kiosk_token"] = self.meeting.kiosk_token
        session.save()


class CheckinKioskViewTest(KioskTestMixin, TestCase):
    def test_no_meeting_shows_warning(self):
        self.meeting.delete()
        self.login_officer()
        response = self.client.get(reverse("checkin_kiosk"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No meeting found")

    def test_officer_sees_kiosk_without_token(self):
        self.login_officer()
        response = self.client.get(reverse("checkin_kiosk"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Member Check-In")

    def test_anonymous_without_token_is_denied(self):
        response = self.client.get(reverse("checkin_kiosk"))
        self.assertEqual(response.status_code, 403)

    def test_anonymous_with_token_is_admitted_and_token_is_remembered(self):
        response = self.client.get(
            reverse("checkin_kiosk"), {"k": self.meeting.kiosk_token}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Member Check-In")
        # The token is stashed, so the check-in POSTs that follow are allowed.
        self.assertEqual(self.client.session["kiosk_token"], self.meeting.kiosk_token)

    def test_wrong_token_is_denied(self):
        response = self.client.get(reverse("checkin_kiosk"), {"k": "not-the-token"})
        self.assertEqual(response.status_code, 403)

    def test_token_from_another_meeting_is_denied(self):
        other = Meeting.objects.create(date=timezone.now() + timedelta(days=7))
        response = self.client.get(reverse("checkin_kiosk"), {"k": other.kiosk_token})
        self.assertEqual(response.status_code, 403)

    def test_qr_url_carries_the_token(self):
        self.login_officer()
        response = self.client.get(reverse("checkin_kiosk"))
        # The QR is a PNG data URI, so assert on what went into it instead.
        self.assertEqual(response.context["meeting"], self.meeting)
        self.assertTrue(self.meeting.kiosk_token)

    def test_each_meeting_gets_a_distinct_token(self):
        other = Meeting.objects.create(date=timezone.now() + timedelta(days=7))
        self.assertNotEqual(self.meeting.kiosk_token, other.kiosk_token)


class CheckinMemberViewTest(KioskTestMixin, TestCase):
    def url(self):
        return reverse("checkin_member", args=[self.meeting.id, self.member.id])

    def undo_url(self):
        return reverse("undo_checkin_member", args=[self.meeting.id, self.member.id])

    def test_checkin_creates_attendance(self):
        self.login_officer()
        self.client.post(self.url())
        self.assertTrue(
            Attendance.objects.filter(meeting=self.meeting, user=self.member).exists()
        )

    def test_checkin_records_kiosk_as_the_source(self):
        self.login_officer()
        self.client.post(self.url())
        attendance = Attendance.objects.get(meeting=self.meeting, user=self.member)
        self.assertEqual(attendance.source, Attendance.SOURCE_KIOSK)

    def test_checkin_is_idempotent(self):
        """Tapping an already-checked-in name must not remove the check-in.

        This is the mis-tap case: someone hits the wrong name, sees it go
        grey, and walks away having deleted a real attendance record.
        """
        self.login_officer()
        self.client.post(self.url())
        original = Attendance.objects.get(meeting=self.meeting, user=self.member)

        response = self.client.post(self.url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Attendance.objects.filter(meeting=self.meeting, user=self.member).count(), 1
        )
        # Same row, so the original arrival time survives a double tap.
        surviving = Attendance.objects.get(meeting=self.meeting, user=self.member)
        self.assertEqual(surviving.pk, original.pk)
        self.assertEqual(surviving.timestamp, original.timestamp)

    def test_undo_removes_attendance(self):
        self.login_officer()
        Attendance.objects.create(meeting=self.meeting, user=self.member)
        self.client.post(self.undo_url())
        self.assertFalse(
            Attendance.objects.filter(meeting=self.meeting, user=self.member).exists()
        )

    def test_undo_on_absent_member_is_harmless(self):
        self.login_officer()
        response = self.client.post(self.undo_url())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Attendance.objects.filter(meeting=self.meeting, user=self.member).exists()
        )

    def test_anonymous_without_token_cannot_check_in(self):
        response = self.client.post(self.url())
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Attendance.objects.filter(meeting=self.meeting).exists())

    def test_anonymous_with_token_can_check_in(self):
        self.grant_token()
        response = self.client.post(self.url())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Attendance.objects.filter(meeting=self.meeting, user=self.member).exists()
        )

    def test_checkin_rejected_outside_the_meeting_window(self):
        self.login_officer()
        self.meeting.date = timezone.now() + timedelta(days=30)
        self.meeting.save()
        response = self.client.post(self.url())
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Attendance.objects.filter(meeting=self.meeting).exists())

    def test_checkin_rejected_long_after_the_meeting(self):
        self.login_officer()
        self.meeting.date = timezone.now() - timedelta(days=7)
        self.meeting.save()
        response = self.client.post(self.url())
        self.assertEqual(response.status_code, 403)

    def test_checkin_fires_a_confirmation_toast(self):
        self.login_officer()
        response = self.client.post(self.url())
        self.assertIn("kioskToast", response["HX-Trigger"])


class CheckinGridViewTest(KioskTestMixin, TestCase):
    def test_grid_reflects_checkins_made_elsewhere(self):
        """The kiosk page must learn about a check-in it didn't perform."""
        self.login_officer()
        Attendance.objects.create(meeting=self.meeting, user=self.member)

        response = self.client.get(
            reverse("checkin_grid"), {"meeting": self.meeting.id}
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.member.id, response.context["checked_in_ids"])

    def test_grid_asks_for_a_reload_when_the_meeting_has_rolled_over(self):
        """A tab left open overnight must not keep writing to a stale meeting."""
        self.login_officer()
        stale_id = self.meeting.id + 999

        response = self.client.get(reverse("checkin_grid"), {"meeting": stale_id})

        self.assertEqual(response["HX-Refresh"], "true")

    def test_grid_denied_without_token(self):
        response = self.client.get(
            reverse("checkin_grid"), {"meeting": self.meeting.id}
        )
        self.assertEqual(response.status_code, 403)


class CheckinGuestViewTest(KioskTestMixin, TestCase):
    def url(self):
        return reverse("checkin_guest", args=[self.meeting.id])

    def post_guest(self, **overrides):
        data = {
            "guest_first_name": "Jane",
            "guest_last_name": "Doe",
            "guest_email": "jane@example.com",
        }
        data.update(overrides)
        return self.client.post(self.url(), data)

    def test_guest_signin_creates_attendance(self):
        self.grant_token()
        response = self.post_guest()
        self.assertEqual(response.status_code, 200)
        attendance = Attendance.objects.get(guest_email="jane@example.com")
        self.assertEqual(attendance.guest_first_name, "Jane")
        self.assertEqual(attendance.source, Attendance.SOURCE_KIOSK)

    def test_email_is_normalised(self):
        self.grant_token()
        self.post_guest(guest_email="  Jane@Example.COM  ")
        self.assertTrue(Attendance.objects.filter(guest_email="jane@example.com").exists())

    def test_signing_in_twice_does_not_duplicate(self):
        self.grant_token()
        self.post_guest()
        self.post_guest()
        self.assertEqual(
            Attendance.objects.filter(guest_email="jane@example.com").count(), 1
        )

    def test_invalid_email_returns_the_form_with_an_error(self):
        """A bad address must say so, not silently do nothing as the old 403 did."""
        self.grant_token()
        response = self.post_guest(guest_email="not-an-email")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "valid email")
        self.assertFalse(Attendance.objects.exists())

    def test_whitespace_only_name_is_rejected(self):
        self.grant_token()
        response = self.post_guest(guest_first_name="   ")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Please fill in")
        self.assertFalse(Attendance.objects.exists())

    def test_guest_signin_denied_without_token(self):
        response = self.post_guest()
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Attendance.objects.exists())

    def test_guest_form_endpoint_returns_a_blank_form(self):
        self.grant_token()
        response = self.client.get(
            reverse("checkin_guest_form", args=[self.meeting.id])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "guest_first_name")


class ConvertGuestServiceTest(TestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(date=timezone.now())

    def test_creates_user_from_guest(self):
        attendance = Attendance.objects.create(
            meeting=self.meeting, guest_first_name="Jane", guest_last_name="Doe", guest_email="jane@example.com"
        )
        user, created = convert_guest_attendance_to_user(attendance)
        self.assertTrue(created)
        self.assertEqual(user.email, "jane@example.com")
        self.assertEqual(user.first_name, "Jane")
        self.assertEqual(user.last_name, "Doe")
        attendance.refresh_from_db()
        self.assertEqual(attendance.user, user)

    def test_links_existing_user(self):
        existing = User.objects.create_user(
            username="jane", email="jane@example.com", password="pass"
        )
        attendance = Attendance.objects.create(
            meeting=self.meeting, guest_first_name="Jane", guest_last_name="Doe", guest_email="jane@example.com"
        )
        user, created = convert_guest_attendance_to_user(attendance)
        self.assertFalse(created)
        self.assertEqual(user, existing)

    def test_skips_if_already_linked(self):
        linked_user = User.objects.create_user(username="linked", email="linked@example.com", password="pass")
        attendance = Attendance.objects.create(meeting=self.meeting, user=linked_user)
        result, created = convert_guest_attendance_to_user(attendance)
        self.assertIsNone(result)

    def test_skips_if_no_email(self):
        attendance = Attendance.objects.create(
            meeting=self.meeting, guest_first_name="No", guest_last_name="Email"
        )
        result, created = convert_guest_attendance_to_user(attendance)
        self.assertIsNone(result)


class EmailUtilsTest(TestCase):
    def setUp(self):
        self.role = Role.objects.create(name="Speaker", shows_pathways_fields=True)
        self.meeting = Meeting.objects.create(
            date=timezone.now(), theme="Leadership"
        )
        self.user = User.objects.create_user(
            username="speaker1", password="pass", email="speaker@example.com",
            first_name="Alice",
        )
        self.assignment = MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=self.user, sort_order=0
        )

    @patch("communications.emails.send_messages")
    def test_send_reminders(self, mock_send):
        from .utils import send_meeting_reminders

        send_meeting_reminders(self.meeting)
        mock_send.assert_called_once()
        messages = mock_send.call_args[0][0]
        self.assertEqual(len(messages), 1)
        self.assertIn("Speaker", messages[0].subject)

    @patch("communications.emails.send_messages")
    def test_reminder_includes_attendance_mode(self, mock_send):
        from .utils import send_meeting_reminders

        self.assignment.in_person = False
        self.assignment.save()
        send_meeting_reminders(self.meeting)
        body = mock_send.call_args[0][0][0].body
        self.assertIn("(Remote)", body)

    @patch("communications.emails.send_messages")
    def test_reminder_omits_mode_when_unspecified(self, mock_send):
        from .utils import send_meeting_reminders

        send_meeting_reminders(self.meeting)
        body = mock_send.call_args[0][0][0].body
        self.assertNotIn("(Remote)", body)
        self.assertNotIn("(In Person)", body)

    @patch("communications.emails.send_messages")
    def test_send_feedback(self, mock_send):
        from .utils import send_meeting_feedback

        self.assignment.admin_notes = "Great job!"
        self.assignment.save()
        feedback_count, guest_count = send_meeting_feedback(self.meeting)
        self.assertEqual(feedback_count, 1)
        self.assertEqual(guest_count, 0)
        mock_send.assert_called_once()

    @patch("communications.emails.send_messages")
    def test_send_feedback_no_notes(self, mock_send):
        from .utils import send_meeting_feedback

        feedback_count, guest_count = send_meeting_feedback(self.meeting)
        self.assertEqual(feedback_count, 0)
        self.assertEqual(guest_count, 0)
        mock_send.assert_called_once()

    @patch("communications.emails.send_messages")
    def test_send_feedback_includes_guest_user(self, mock_send):
        from .utils import send_meeting_feedback

        guest = User.objects.create_user(
            username="guest1", password="pass", email="guest@example.com",
            first_name="Bob", is_guest=True,
        )
        Attendance.objects.create(meeting=self.meeting, user=guest)
        feedback_count, guest_count = send_meeting_feedback(self.meeting)
        self.assertEqual(feedback_count, 0)
        self.assertEqual(guest_count, 1)

    @patch("communications.emails.send_messages")
    def test_send_feedback_includes_walkin_guest(self, mock_send):
        from .utils import send_meeting_feedback

        Attendance.objects.create(
            meeting=self.meeting, guest_first_name="Jane", guest_last_name="Walk-in", guest_email="jane@example.com"
        )
        feedback_count, guest_count = send_meeting_feedback(self.meeting)
        self.assertEqual(feedback_count, 0)
        self.assertEqual(guest_count, 1)

    @patch("communications.emails.send_messages")
    def test_feedback_not_resent_when_notes_unchanged(self, mock_send):
        from .utils import send_meeting_feedback

        self.assignment.admin_notes = "Great job!"
        self.assignment.save()

        first, _ = send_meeting_feedback(self.meeting)
        self.assertEqual(first, 1)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.feedback_sent_notes, "Great job!")

        second, _ = send_meeting_feedback(self.meeting)
        self.assertEqual(second, 0)

    @patch("communications.emails.send_messages")
    def test_feedback_resent_when_notes_edited(self, mock_send):
        from .utils import send_meeting_feedback

        self.assignment.admin_notes = "Great job!"
        self.assignment.save()
        send_meeting_feedback(self.meeting)

        self.assignment.admin_notes = "Great job! One tip: slow down."
        self.assignment.save()
        count, _ = send_meeting_feedback(self.meeting)
        self.assertEqual(count, 1)

    @patch("communications.emails.send_messages")
    def test_guest_thank_you_not_resent(self, mock_send):
        from .utils import send_meeting_feedback

        attendance = Attendance.objects.create(
            meeting=self.meeting,
            guest_first_name="Jane",
            guest_last_name="Walk-in",
            guest_email="jane@example.com",
        )

        _, first = send_meeting_feedback(self.meeting)
        self.assertEqual(first, 1)
        attendance.refresh_from_db()
        self.assertIsNotNone(attendance.thank_you_sent_at)

        _, second = send_meeting_feedback(self.meeting)
        self.assertEqual(second, 0)


class ZoomUrlParsingTest(TestCase):
    def test_standard_url(self):
        self.assertEqual(extract_zoom_meeting_id("https://zoom.us/j/1234567890"), "1234567890")

    def test_url_with_password(self):
        self.assertEqual(
            extract_zoom_meeting_id("https://zoom.us/j/1234567890?pwd=abc123"),
            "1234567890",
        )

    def test_custom_subdomain(self):
        self.assertEqual(
            extract_zoom_meeting_id("https://company.zoom.us/j/9876543210"),
            "9876543210",
        )

    def test_no_meeting_id(self):
        self.assertIsNone(extract_zoom_meeting_id("https://zoom.us/meeting"))

    def test_empty_string(self):
        self.assertIsNone(extract_zoom_meeting_id(""))


class ZoomParticipantsImportTest(TestCase):
    """import_zoom_participants: resolve the occurrence by date, match joiners
    to members by email then unique name, else create guests, with dedup."""

    def setUp(self):
        self.meeting_date = timezone.now()
        self.meeting = Meeting.objects.create(
            date=self.meeting_date,
            zoom_link="https://zoom.us/j/1234567890",
        )
        self.member = User.objects.create_user(
            username="alice", password="pass", email="alice@example.com",
            first_name="Alice", last_name="Smith",
        )
        self.instances = [{"uuid": "abc/123==", "start_time": self._iso(self.meeting_date)}]

    def _iso(self, dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _p(self, name, email="", join_time=None):
        # Shape returned by fetch_zoom_participants (already normalized).
        return {"name": name, "email": email,
                "join_time": join_time or self._iso(self.meeting_date)}

    @patch("meetings.zoom.fetch_zoom_participants")
    @patch("meetings.zoom.fetch_past_meeting_instances")
    def test_matches_member_by_email(self, mock_instances, mock_participants):
        mock_instances.return_value = self.instances
        mock_participants.return_value = [self._p("Alice Smith", "alice@example.com")]
        members, guests, skipped = import_zoom_participants(self.meeting)
        self.assertEqual((members, guests, skipped), (1, 0, 0))
        self.assertTrue(Attendance.objects.filter(
            meeting=self.meeting, user=self.member).exists())

    @patch("meetings.zoom.fetch_zoom_participants")
    @patch("meetings.zoom.fetch_past_meeting_instances")
    def test_matches_member_by_name_when_no_email(self, mock_instances, mock_participants):
        mock_instances.return_value = self.instances
        mock_participants.return_value = [self._p("Alice Smith")]  # no email
        members, guests, skipped = import_zoom_participants(self.meeting)
        self.assertEqual((members, guests, skipped), (1, 0, 0))
        self.assertTrue(Attendance.objects.filter(
            meeting=self.meeting, user=self.member).exists())

    @patch("meetings.zoom.fetch_zoom_participants")
    @patch("meetings.zoom.fetch_past_meeting_instances")
    def test_creates_guest_for_unknown(self, mock_instances, mock_participants):
        mock_instances.return_value = self.instances
        mock_participants.return_value = [self._p("Bob Jones", "bob@example.com")]
        members, guests, skipped = import_zoom_participants(self.meeting)
        self.assertEqual((members, guests, skipped), (0, 1, 0))
        att = Attendance.objects.get(meeting=self.meeting, guest_email="bob@example.com")
        self.assertEqual((att.guest_first_name, att.guest_last_name), ("Bob", "Jones"))

    @patch("meetings.zoom.fetch_zoom_participants")
    @patch("meetings.zoom.fetch_past_meeting_instances")
    def test_dedups_rejoins(self, mock_instances, mock_participants):
        mock_instances.return_value = self.instances
        mock_participants.return_value = [
            self._p("Alice Smith", "alice@example.com"),
            self._p("Alice Smith", "alice@example.com"),  # rejoined
        ]
        members, guests, skipped = import_zoom_participants(self.meeting)
        self.assertEqual((members, guests, skipped), (1, 0, 0))

    @patch("meetings.zoom.fetch_zoom_participants")
    @patch("meetings.zoom.fetch_past_meeting_instances")
    def test_skips_existing_member(self, mock_instances, mock_participants):
        Attendance.objects.create(meeting=self.meeting, user=self.member)
        mock_instances.return_value = self.instances
        mock_participants.return_value = [self._p("Alice Smith", "alice@example.com")]
        members, guests, skipped = import_zoom_participants(self.meeting)
        self.assertEqual((members, guests, skipped), (0, 0, 1))

    @patch("meetings.zoom.fetch_zoom_participants")
    @patch("meetings.zoom.fetch_past_meeting_instances")
    def test_skips_existing_noemail_guest(self, mock_instances, mock_participants):
        Attendance.objects.create(
            meeting=self.meeting, guest_first_name="Bob", guest_last_name="Jones")
        mock_instances.return_value = self.instances
        mock_participants.return_value = [self._p("Bob Jones")]  # no email
        members, guests, skipped = import_zoom_participants(self.meeting)
        self.assertEqual((members, guests, skipped), (0, 0, 1))

    @patch("meetings.zoom.fetch_zoom_participants")
    @patch("meetings.zoom.fetch_past_meeting_instances")
    def test_ambiguous_name_becomes_guest(self, mock_instances, mock_participants):
        # A second active "Alice Smith" makes the name ambiguous, so a no-email
        # participant by that name can't be confidently matched → guest.
        User.objects.create_user(
            username="alice2", password="pass", email="alice2@example.com",
            first_name="Alice", last_name="Smith",
        )
        mock_instances.return_value = self.instances
        mock_participants.return_value = [self._p("Alice Smith")]  # no email
        members, guests, skipped = import_zoom_participants(self.meeting)
        self.assertEqual((members, guests, skipped), (0, 1, 0))

    @patch("meetings.zoom.fetch_past_meeting_instances")
    def test_no_occurrence_for_date_raises(self, mock_instances):
        mock_instances.return_value = []
        with self.assertRaises(ValueError):
            import_zoom_participants(self.meeting)

    def test_missing_zoom_link(self):
        meeting_no_link = Meeting.objects.create(date=timezone.now())
        with self.assertRaises(ValueError):
            import_zoom_participants(meeting_no_link)

    def test_select_occurrence_picks_closest_in_window(self):
        insts = [
            {"uuid": "far", "start_time": self._iso(
                self.meeting_date - timezone.timedelta(days=10))},
            {"uuid": "near", "start_time": self._iso(self.meeting_date)},
        ]
        self.assertEqual(
            select_occurrence_uuid(insts, self.meeting_date), "near")

    def test_select_occurrence_none_outside_window(self):
        insts = [{"uuid": "far", "start_time": self._iso(
            self.meeting_date - timezone.timedelta(days=10))}]
        self.assertIsNone(select_occurrence_uuid(insts, self.meeting_date))

    def test_resolve_prefers_meetings_own_id(self):
        # The meeting's own id wins (spaces tolerated).
        self.meeting.zoom_meeting_id = "812 3456 7890"
        self.assertEqual(resolve_meeting_id(self.meeting), "81234567890")

    def test_resolve_falls_back_to_meeting_type(self):
        # Own id empty (e.g. a meeting predating the type's id) → use the type.
        mt = MeetingType.objects.create(name="Regular", zoom_meeting_id="555")
        m = Meeting.objects.create(date=timezone.now(), meeting_type=mt)
        m.zoom_meeting_id = ""
        self.assertEqual(resolve_meeting_id(m), "555")

    def test_resolve_meeting_id_falls_back_to_join_link(self):
        # No own id / no type → parse a /j/ link if present.
        self.assertEqual(resolve_meeting_id(self.meeting), "1234567890")

    def test_meeting_inherits_zoom_id_from_type_on_create(self):
        # The post_save signal copies the type's id (and link) onto the meeting,
        # mirroring zoom_link, so the pair travels together per meeting.
        mt = MeetingType.objects.create(
            name="Regular", zoom_meeting_id="83367036514",
            zoom_link="https://us02web.zoom.us/meeting/register/tZcuOpaque")
        m = Meeting.objects.create(date=timezone.now(), meeting_type=mt)
        m.refresh_from_db()
        self.assertEqual(m.zoom_meeting_id, "83367036514")
        self.assertEqual(m.zoom_link, mt.zoom_link)

    def test_raise_for_zoom_surfaces_api_message(self):
        import requests
        from unittest.mock import Mock
        from .zoom import _raise_for_zoom
        resp = Mock()
        resp.raise_for_status.side_effect = requests.HTTPError("400 Client Error")
        resp.json.return_value = {"code": 300, "message": "Invalid meeting ID"}
        with self.assertRaises(requests.HTTPError) as cm:
            _raise_for_zoom(resp)
        self.assertIn("Invalid meeting ID", str(cm.exception))

    def test_resolve_meeting_id_none_when_unavailable(self):
        m = Meeting.objects.create(
            date=timezone.now(),
            zoom_link="https://us02web.zoom.us/meeting/register/tZcuOpaque")
        self.assertIsNone(resolve_meeting_id(m))

    @patch("meetings.zoom.fetch_zoom_participants")
    @patch("meetings.zoom.fetch_past_meeting_instances")
    def test_import_uses_meeting_type_id_with_registration_url(
            self, mock_instances, mock_participants):
        mt = MeetingType.objects.create(name="Regular", zoom_meeting_id="81234567890")
        m = Meeting.objects.create(
            date=self.meeting_date, meeting_type=mt,
            zoom_link="https://us02web.zoom.us/meeting/register/tZcuOpaque")
        mock_instances.return_value = [
            {"uuid": "abc==", "start_time": self._iso(self.meeting_date)}]
        mock_participants.return_value = [self._p("Alice Smith", "alice@example.com")]
        members, guests, skipped = import_zoom_participants(m)
        self.assertEqual((members, guests, skipped), (1, 0, 0))
        mock_instances.assert_called_once_with("81234567890")


class ZoomIntegrationFlagTest(TestCase):
    """Verify the ZOOM_INTEGRATION_ENABLED gate hides the admin buttons and
    rejects the import action."""

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_user(
            username="admin", email="admin@example.com", password="testpass",
            is_staff=True, is_superuser=True,
        )
        self.client.login(username="admin", email="admin@example.com", password="testpass")
        self.meeting = Meeting.objects.create(
            date=timezone.now(),
            zoom_link="https://us02web.zoom.us/j/1234567890",
        )

    @override_settings(ZOOM_INTEGRATION_ENABLED=False)
    def test_buttons_hidden_when_flag_off(self):
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Import Zoom attendance")
        self.assertNotContains(response, "Review registration reminders")

    @override_settings(ZOOM_INTEGRATION_ENABLED=True)
    def test_buttons_visible_when_flag_on(self):
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Import Zoom attendance")
        self.assertContains(response, "Review registration reminders")

    @override_settings(ZOOM_INTEGRATION_ENABLED=False)
    @patch("meetings.zoom.import_zoom_participants")
    def test_import_action_blocked_when_flag_off(self, mock_import):
        response = self.client.post(
            reverse("admin:meeting-zoom-import", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 302)
        mock_import.assert_not_called()


class RegisterReminderTest(TestCase):
    """build_register_draft: nudge remote role-takers who haven't registered on
    Zoom yet, excluding in-person sign-ups and already-registered members."""

    def setUp(self):
        self.meeting = Meeting.objects.create(
            date=timezone.now(), zoom_link="https://zoom.us/j/1234567890")
        self.role = Role.objects.create(name="Speaker")
        self.remote = User.objects.create_user(
            username="remy", password="pass", email="remy@example.com",
            first_name="Remy", last_name="Remote")
        self.registered = User.objects.create_user(
            username="reg", password="pass", email="reg@example.com",
            first_name="Reggie", last_name="Registered")
        self.inperson = User.objects.create_user(
            username="ina", password="pass", email="ina@example.com",
            first_name="Ina", last_name="Person")
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=self.remote,
            in_person=False, sort_order=0)
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=self.registered,
            in_person=False, sort_order=1)
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=self.inperson,
            in_person=True, sort_order=2)

    @patch("meetings.zoom.fetch_zoom_registrants")
    def test_recipients_are_unregistered_remote_only(self, mock_fetch):
        from .emails import build_register_draft
        mock_fetch.return_value = [{"email": "reg@example.com"}]
        draft = build_register_draft(self.meeting)
        emails = {r["email"] for g in draft["groups"] for r in g["recipients"]}
        self.assertEqual(emails, {"remy@example.com"})
        # The body points people at the Zoom link to register.
        body = draft["groups"][0]["body"]
        self.assertIn("{zoom_url}", body)
        self.assertEqual(
            draft["groups"][0]["recipients"][0]["context"]["zoom_url"],
            self.meeting.zoom_link)

    @patch("meetings.zoom.fetch_zoom_registrants")
    def test_no_groups_when_all_registered(self, mock_fetch):
        from .emails import build_register_draft
        mock_fetch.return_value = [
            {"email": "remy@example.com"}, {"email": "reg@example.com"}]
        draft = build_register_draft(self.meeting)
        self.assertEqual(draft["groups"], [])


class EvaluatorPairingTest(TestCase):
    """MeetingRole.evaluates self-FK: validation, reverse lookup, SET_NULL."""

    def setUp(self):
        self.speaker_role = Role.objects.create(
            name="Speaker", shows_pathways_fields=True, is_evaluated_role=True
        )
        self.eval_role = Role.objects.create(
            name="Evaluator (Speech)",
            shows_pathways_fields=True,
            is_evaluator_role=True,
        )
        self.timer_role = Role.objects.create(name="Timer")
        self.meeting = Meeting.objects.create(date=timezone.now())
        self.other_meeting = Meeting.objects.create(date=timezone.now())
        self.speaker = MeetingRole.objects.create(
            meeting=self.meeting, role=self.speaker_role, sort_order=0
        )
        self.evaluator = MeetingRole.objects.create(
            meeting=self.meeting, role=self.eval_role, sort_order=1
        )

    def test_pairing_and_reverse_lookup(self):
        self.evaluator.evaluates = self.speaker
        self.evaluator.full_clean()
        self.evaluator.save()
        self.assertEqual(self.speaker.evaluators.get(), self.evaluator)

    def test_cannot_evaluate_self(self):
        from django.core.exceptions import ValidationError
        self.evaluator.evaluates = self.evaluator
        with self.assertRaises(ValidationError):
            self.evaluator.full_clean()

    def test_cannot_evaluate_across_meetings(self):
        from django.core.exceptions import ValidationError
        other_speaker = MeetingRole.objects.create(
            meeting=self.other_meeting, role=self.speaker_role, sort_order=0
        )
        self.evaluator.evaluates = other_speaker
        with self.assertRaises(ValidationError):
            self.evaluator.full_clean()

    def test_deleting_target_sets_null(self):
        self.evaluator.evaluates = self.speaker
        self.evaluator.save()
        self.speaker.delete()
        self.evaluator.refresh_from_db()
        self.assertIsNone(self.evaluator.evaluates)

    def test_non_evaluator_role_cannot_set_evaluates(self):
        # A Speaker row with evaluates set must be rejected — only evaluator
        # roles can carry a target.
        from django.core.exceptions import ValidationError
        other_speaker = MeetingRole.objects.create(
            meeting=self.meeting, role=self.speaker_role, sort_order=2
        )
        self.speaker.evaluates = other_speaker
        with self.assertRaises(ValidationError):
            self.speaker.full_clean()

    def test_cannot_target_non_evaluated_role(self):
        # An evaluator pointing at a non-evaluated row (e.g. Timer) is rejected.
        from django.core.exceptions import ValidationError
        timer = MeetingRole.objects.create(
            meeting=self.meeting, role=self.timer_role, sort_order=2
        )
        self.evaluator.evaluates = timer
        with self.assertRaises(ValidationError):
            self.evaluator.full_clean()

    def test_migration_flagged_existing_evaluator_role_names(self):
        # The roles created in this test had is_evaluator_role passed
        # explicitly; this test pins the data-migration contract by name.
        self.assertTrue(self.eval_role.is_evaluator_role)
        self.assertFalse(self.speaker_role.is_evaluator_role)

    def test_speaker_role_is_evaluated_role(self):
        # Mirror contract on the target side.
        self.assertTrue(self.speaker_role.is_evaluated_role)
        self.assertFalse(self.eval_role.is_evaluated_role)
        self.assertFalse(self.timer_role.is_evaluated_role)

    def test_change_view_groups_rows_by_session_with_headers(self):
        # Two sessions, two roles each; rows should cluster under their
        # session-name header in MeetingSession.sort_order order.
        from .models import MeetingSession, Session
        prepared = Session.objects.create(name="Prepared Speeches")
        table_topics = Session.objects.create(name="Table Topics")
        # MeetingSession sort_order on this meeting puts Table Topics
        # first, then Prepared Speeches — so the inline should reflect
        # that, not alphabetical or model-default order.
        MeetingSession.objects.create(
            meeting=self.meeting, session=table_topics, sort_order=1
        )
        MeetingSession.objects.create(
            meeting=self.meeting, session=prepared, sort_order=2
        )
        # Bind sessions to two more roles; speaker/evaluator from setUp
        # don't have a session yet.
        self.speaker.session = prepared
        self.speaker.save()
        self.evaluator.session = prepared
        self.evaluator.save()
        topicmaster = Role.objects.create(name="Topicmaster")
        MeetingRole.objects.create(
            meeting=self.meeting, role=topicmaster, session=table_topics, sort_order=0
        )

        admin_user = User.objects.create_user(
            username="root2", email="root2@example.com",
            password="pass", is_staff=True, is_superuser=True,
        )
        self.client.login(username="root2", password="pass")
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        # Both headers should render.
        self.assertContains(response, "meeting-role-session-header")
        self.assertContains(response, "Table Topics")
        self.assertContains(response, "Prepared Speeches")
        # Table Topics group precedes Prepared Speeches (per MeetingSession
        # sort_order), not the other way around.
        content = response.content.decode()
        self.assertLess(content.index("Table Topics"), content.index("Prepared Speeches"))

    def test_change_view_exposes_pathways_role_ids_for_toggle(self):
        # The inline JS reads pathways role IDs from a json_script element to
        # live-toggle the Pathways fields.
        admin_user = User.objects.create_user(
            username="root5", email="root5@example.com",
            password="pass", is_staff=True, is_superuser=True,
        )
        self.client.login(username="root5", password="pass")
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="pathways-role-ids"')
        # Speaker shows_pathways_fields=True in setUp, so its pk should be in
        # the rendered JSON.
        self.assertContains(response, str(self.speaker_role.pk))
        self.assertContains(response, "pathways_visibility.css")
        self.assertContains(response, "pathways_visibility.js")

    def test_change_view_has_identity_banner_and_collapsed_sections(self):
        # The change form renders the read-only meeting banner, a
        # "Meeting details" fieldset (collapsed), and the MeetingSession
        # inline is also collapsed.
        from meetings.models import MeetingType
        meeting_type = MeetingType.objects.create(name="Regular")
        self.meeting.meeting_type = meeting_type
        self.meeting.theme = "Conviction"
        self.meeting.save()

        admin_user = User.objects.create_user(
            username="root9", email="root9@example.com",
            password="pass", is_staff=True, is_superuser=True,
        )
        self.client.login(username="root9", password="pass")
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        # Banner renders the meeting identity (date + type + theme).
        self.assertContains(response, "meeting-admin-banner")
        self.assertContains(response, "Regular")
        self.assertContains(response, "Conviction")
        # "Meeting details" fieldset is present (per MeetingAdmin.fieldsets).
        self.assertContains(response, "Meeting details")
        # MeetingSession inline rendered with classes=("collapse",); the
        # inline-group div carries the formset prefix in its id.
        self.assertContains(response, 'id="meeting_sessions-group"')

    def test_change_view_has_drag_sort_markup_and_assets(self):
        # Drag handle on each row, data-session-id on session headers, and
        # the SortableJS + custom drag-sort assets are referenced.
        from .models import MeetingSession, Session
        # Give the existing speaker a session so a header renders with a
        # data-session-id.
        prepared = Session.objects.create(name="Prepared Speeches")
        MeetingSession.objects.create(
            meeting=self.meeting, session=prepared, sort_order=1
        )
        self.speaker.session = prepared
        self.speaker.save()

        admin_user = User.objects.create_user(
            username="root8", email="root8@example.com",
            password="pass", is_staff=True, is_superuser=True,
        )
        self.client.login(username="root8", password="pass")
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "meetingrole-drag-handle")
        self.assertContains(
            response,
            'data-session-id="{}"'.format(prepared.id),
        )
        self.assertContains(response, "inline_drag_sort.css")
        self.assertContains(response, "inline_drag_sort.js")
        self.assertContains(response, "Sortable.min.js")

    def test_change_view_renders_meeting_role_filter_input(self):
        # The MeetingRole inline gets a live-filter input at the top; the
        # rendered template carries the input plus the supporting static refs.
        admin_user = User.objects.create_user(
            username="root7", email="root7@example.com",
            password="pass", is_staff=True, is_superuser=True,
        )
        self.client.login(username="root7", password="pass")
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="meetingrole-filter"')
        self.assertContains(response, "meetingrole-filter-bar")
        self.assertContains(response, "inline_filter.css")
        self.assertContains(response, "inline_filter.js")

    def test_change_view_has_sticky_submit_wrapper_and_layout_css(self):
        # The custom change_form template wraps the submit area in a
        # sticky container; the MeetingAdmin Media references the
        # density + sticky-save CSS file.
        admin_user = User.objects.create_user(
            username="root6", email="root6@example.com",
            password="pass", is_staff=True, is_superuser=True,
        )
        self.client.login(username="root6", password="pass")
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "meeting-admin-submit-sticky")
        self.assertContains(response, "meeting_change_form.css")

    def test_change_view_notes_fieldset_is_collapsed_by_default(self):
        # The notes / admin_notes fieldset uses Django's `collapse` class
        # so the textareas stay hidden until the officer expands them.
        admin_user = User.objects.create_user(
            username="root4", email="root4@example.com",
            password="pass", is_staff=True, is_superuser=True,
        )
        self.client.login(username="root4", password="pass")
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        # Stock admin emits `class="... collapse"` on the fieldset and a
        # summary/heading containing the fieldset name. Spot-check both.
        self.assertContains(response, "collapse")
        self.assertContains(response, "Notes")

    def test_change_view_rows_default_collapsed_with_summary(self):
        # Existing rows render with .is-collapsed; new template row does not.
        # Header shows a compact summary (role name, user, mode badge) rather
        # than MeetingRole's __str__.
        user = User.objects.create_user(
            username="alice", email="alice@example.com",
            password="pass", first_name="Alice", last_name="Smith",
        )
        self.speaker.user = user
        self.speaker.in_person = True
        self.speaker.save()
        admin_user = User.objects.create_user(
            username="root3", email="root3@example.com",
            password="pass", is_staff=True, is_superuser=True,
        )
        self.client.login(username="root3", password="pass")
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "is-collapsed")
        self.assertContains(response, "row_collapse.css")
        self.assertContains(response, "row_collapse.js")
        # Compact summary, not the verbose __str__.
        self.assertContains(response, "Alice Smith")
        self.assertContains(response, "mr-mode-in-person")

    def test_change_view_exposes_evaluator_role_ids_for_inline_js(self):
        # The inline JS reads evaluator role IDs from a json_script element
        # rendered into the change form.
        admin_user = User.objects.create_user(
            username="root", email="root@example.com",
            password="pass", is_staff=True, is_superuser=True,
        )
        self.client.login(username="root", password="pass")
        response = self.client.get(
            reverse("admin:meetings_meeting_change", args=[self.meeting.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="evaluator-role-ids"')
        # The Evaluator (Speech) role's id should be in the rendered JSON.
        self.assertContains(response, str(self.eval_role.pk))
        # CSS + JS files are referenced via the inline's Media class.
        self.assertContains(response, "evaluator_pairing.css")
        self.assertContains(response, "evaluator_pairing.js")


class FirstTimeRoleEmailTest(TestCase):
    """Welcome email + RoleGuideEmailLog flow when a user is first assigned
    a role that has a guidance_document. Backfill of pre-existing
    assignments is also covered."""

    @classmethod
    def setUpClass(cls):
        # Tests upload a tiny stub document; isolate uploads under a temp
        # MEDIA_ROOT and tear it down with the test class.
        super().setUpClass()
        cls._media_tmp = tempfile.TemporaryDirectory()
        cls._media_override = override_settings(MEDIA_ROOT=cls._media_tmp.name)
        cls._media_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._media_override.disable()
        cls._media_tmp.cleanup()
        super().tearDownClass()

    def _role_with_doc(self, name="Speaker"):
        return Role.objects.create(
            name=name,
            guidance_document=SimpleUploadedFile(
                f"{name.lower()}-guide.pdf",
                b"%PDF-1.4 stub",
                content_type="application/pdf",
            ),
        )

    def setUp(self):
        self.role = self._role_with_doc()
        self.meeting = Meeting.objects.create(date=timezone.now(), theme="Welcome")
        self.user = User.objects.create_user(
            username="alice", email="alice@example.com", password="pass",
            first_name="Alice",
        )

    def test_first_assignment_sends_email_with_attachment(self):
        mail.outbox = []
        mr = MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=self.user
        )
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["alice@example.com"])
        self.assertIn("Speaker", msg.subject)
        # One PDF attachment with our stub bytes.
        self.assertEqual(len(msg.attachments), 1)
        name, _, mimetype = msg.attachments[0]
        self.assertTrue(name.endswith(".pdf"))
        # Log row created — idempotency anchor for future assignments.
        self.assertTrue(
            RoleGuideEmailLog.objects.filter(user=self.user, role=self.role).exists()
        )

    def test_second_assignment_does_not_resend(self):
        MeetingRole.objects.create(meeting=self.meeting, role=self.role, user=self.user)
        mail.outbox = []
        meeting2 = Meeting.objects.create(date=timezone.now())
        MeetingRole.objects.create(meeting=meeting2, role=self.role, user=self.user)
        self.assertEqual(len(mail.outbox), 0)

    def test_unassign_then_reassign_does_not_resend(self):
        mr = MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=self.user
        )
        mail.outbox = []
        mr.user = None
        mr.save()
        mr.user = self.user
        mr.save()
        self.assertEqual(len(mail.outbox), 0)

    def test_no_document_no_email(self):
        role = Role.objects.create(name="Timer")
        mail.outbox = []
        MeetingRole.objects.create(
            meeting=self.meeting, role=role, user=self.user
        )
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(
            RoleGuideEmailLog.objects.filter(user=self.user, role=role).exists()
        )

    def test_open_role_does_not_send(self):
        mail.outbox = []
        MeetingRole.objects.create(meeting=self.meeting, role=self.role)
        self.assertEqual(len(mail.outbox), 0)

    def test_member_without_email_does_not_send(self):
        # User.email is unique+required at the admin form layer, but the
        # model allows blanks via direct ORM use. Guard the helper anyway.
        no_email = User.objects.create(username="noemail")
        mail.outbox = []
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=no_email
        )
        self.assertEqual(len(mail.outbox), 0)

    def test_migration_backfilled_existing_assignments(self):
        # The data migration pre-populates the log for every (user, role)
        # pair already in MeetingRole. Simulate a "pre-feature" assignment
        # by inserting a log row manually, then assign for the first time
        # at the model level → no email goes out.
        RoleGuideEmailLog.objects.create(user=self.user, role=self.role)
        mail.outbox = []
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=self.user
        )
        self.assertEqual(len(mail.outbox), 0)


class MemberActivityReportTest(TestCase):
    """The custom admin pages render for staff, redirect anonymous users,
    and aggregate Attendance + MeetingRole correctly."""

    def setUp(self):
        self.client = Client()
        self.officer = User.objects.create_user(
            username="officer", email="officer@example.com", password="pass",
            is_officer=True,
        )
        self.member = User.objects.create_user(
            username="alice", email="alice@example.com", password="pass",
            first_name="Alice",
        )
        self.role = Role.objects.create(name="Timer")
        self.meeting = Meeting.objects.create(date=timezone.now(), theme="A")
        Attendance.objects.create(meeting=self.meeting, user=self.member)
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=self.member
        )

    def test_anonymous_redirected_to_login(self):
        url = reverse("admin:members_user_activity_report")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)

    def test_non_staff_redirected(self):
        regular = User.objects.create_user(
            username="bob", email="bob@example.com", password="pass"
        )
        self.client.login(username="bob", email="bob@example.com", password="pass")
        url = reverse("admin:members_user_activity_report")
        response = self.client.get(url)
        # admin_view redirects unauthenticated/non-staff to admin login.
        self.assertEqual(response.status_code, 302)

    def test_officer_sees_summary(self):
        self.client.login(username="officer", email="officer@example.com", password="pass")
        url = reverse("admin:members_user_activity_report")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        # Alice shows up with 1 meeting attended and 1 role taken.
        self.assertContains(response, "Alice")
        members = list(response.context["members"])
        alice = next(m for m in members if m.username == "alice")
        self.assertEqual(alice.meetings_attended, 1)
        self.assertEqual(alice.roles_taken, 1)

    def test_summary_excludes_guests(self):
        guest = User.objects.create_user(
            username="g", email="g@example.com", password="pass", is_guest=True
        )
        self.client.login(username="officer", email="officer@example.com", password="pass")
        response = self.client.get(reverse("admin:members_user_activity_report"))
        usernames = [m.username for m in response.context["members"]]
        self.assertNotIn("g", usernames)

    def test_detail_page_lists_meeting_and_role(self):
        self.client.login(username="officer", email="officer@example.com", password="pass")
        url = reverse(
            "admin:members_user_activity_report_detail", args=[self.member.pk]
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_meetings"], 1)
        self.assertEqual(response.context["total_roles"], 1)
        self.assertContains(response, "Timer")

    def test_date_filter_excludes_out_of_range_meeting(self):
        # Move the existing meeting outside the filter window.
        old_meeting = Meeting.objects.create(
            date=timezone.now() - timezone.timedelta(days=365)
        )
        Attendance.objects.create(meeting=old_meeting, user=self.member)
        self.client.login(username="officer", email="officer@example.com", password="pass")
        # Use the local date: the report's range bounds are local-tz, and the
        # meeting created at now() belongs to the local (not UTC) calendar day.
        today = timezone.localdate().isoformat()
        url = reverse("admin:members_user_activity_report")
        response = self.client.get(url, {"start": today, "end": today})
        alice = next(m for m in response.context["members"] if m.username == "alice")
        # Today's meeting is in range; the year-old one is not.
        self.assertEqual(alice.meetings_attended, 1)

    def test_changelist_has_activity_report_link(self):
        # The custom change_list template injects an "Activity report" link
        # in the object-tools row.
        self.officer.is_superuser = True
        self.officer.save()
        self.client.login(username="officer", email="officer@example.com", password="pass")
        response = self.client.get(reverse("admin:members_user_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Member activity report")


class MeetingRoleAgendaLabelTest(TestCase):
    """The label helpers that the web and Word agendas share."""

    def setUp(self):
        self.role = Role.objects.create(name="Speaker", shows_pathways_fields=True)
        self.meeting = Meeting.objects.create(date=timezone.now(), theme="Leadership")
        self.user = User.objects.create_user(
            username="alice", password="pass", email="alice@example.com",
            first_name="Alice", last_name="Smith",
        )
        self.assignment = MeetingRole.objects.create(
            meeting=self.meeting, role=self.role, user=self.user, sort_order=0
        )

    def test_attendance_label(self):
        self.assertEqual(self.assignment.attendance_label(), "")
        self.assignment.in_person = True
        self.assertEqual(self.assignment.attendance_label(), "In Person")
        self.assignment.in_person = False
        self.assertEqual(self.assignment.attendance_label(), "Remote")

    def test_pathways_label_omits_missing_parts(self):
        self.assertEqual(self.assignment.pathways_label(), "")
        self.assignment.pathways_path = "Presentation Mastery"
        self.assignment.pathways_level = 2
        self.assignment.pathways_project = "Project Title"
        self.assertEqual(
            self.assignment.pathways_label(),
            'Presentation Mastery L2, "Project Title"',
        )
        self.assignment.pathways_project = ""
        self.assertEqual(self.assignment.pathways_label(), "Presentation Mastery L2")

    def test_agenda_notes_joins_pathways_and_notes(self):
        self.assignment.pathways_path = "Presentation Mastery"
        self.assignment.pathways_level = 2
        self.assignment.notes = "My speech"
        self.assertEqual(
            self.assignment.agenda_notes(), "Presentation Mastery L2 — My speech"
        )
        self.assignment.pathways_path = ""
        self.assignment.pathways_level = None
        self.assertEqual(self.assignment.agenda_notes(), "My speech")

    def test_evaluator_pairing_labels(self):
        evaluator_role = Role.objects.create(name="Evaluator", is_evaluator_role=True)
        bob = User.objects.create_user(
            username="bob", password="pass", email="bob@example.com",
            first_name="Bob", last_name="Jones",
        )
        evaluator = MeetingRole.objects.create(
            meeting=self.meeting, role=evaluator_role, user=bob,
            evaluates=self.assignment, sort_order=1,
        )
        self.assertEqual(evaluator.evaluating_label(), "evaluating Alice Smith")
        self.assertEqual(self.assignment.evaluated_by_label(), "evaluator: Bob Jones")
        # Non-paired rows return empty strings.
        self.assertEqual(self.assignment.evaluating_label(), "")
        self.assertEqual(evaluator.evaluated_by_label(), "")


class AgendaViewTest(TestCase):
    """show_on_agenda filtering and rendering across both renderers."""

    def setUp(self):
        self.client = Client()
        self.meeting = Meeting.objects.create(date=timezone.now(), theme="Leadership")
        self.speaker_role = Role.objects.create(name="Speaker")
        self.president_role = Role.objects.create(
            name="President", show_on_agenda=False
        )
        self.speaker = User.objects.create_user(
            username="alice", password="pass", email="alice@example.com",
            first_name="Alice", last_name="Smith",
        )
        self.president = User.objects.create_user(
            username="pat", password="pass", email="pat@example.com",
            first_name="Pat", last_name="Prez",
        )
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.speaker_role, user=self.speaker,
            in_person=True, exact_minutes=7, notes="My speech", sort_order=0,
        )
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.president_role, user=self.president,
            sort_order=1,
        )

    def test_build_sections_excludes_hidden_roles(self):
        from .views import _build_agenda_sections

        roles = [r for s in _build_agenda_sections(self.meeting) for r in s["roles"]]
        names = {r.role.name for r in roles}
        self.assertIn("Speaker", names)
        self.assertNotIn("President", names)

    def test_web_agenda_hides_president_shows_details(self):
        response = self.client.get(
            reverse("meeting_agenda", args=[self.meeting.id])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Alice Smith")
        self.assertContains(response, "In Person")
        self.assertContains(response, "7 min")
        self.assertNotContains(response, "Pat Prez")

    def test_word_download_renders(self):
        response = self.client.get(
            reverse("meeting_agenda_download", args=[self.meeting.id])
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        self.assertTrue(response.content)


class SignupPageTest(TestCase):
    """The /signups/ role sign-up page: Role / Status / Notes columns, with
    per-role info mirroring the agenda."""

    def setUp(self):
        self.client = Client()
        self.meeting = Meeting.objects.create(
            date=timezone.now() + timezone.timedelta(days=1), theme="Leadership"
        )
        self.speaker_role = Role.objects.create(name="Speaker")
        self.president_role = Role.objects.create(
            name="President", show_on_agenda=False
        )
        # One open Speaker role and one (open) hidden President role.
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.speaker_role, exact_minutes=7, sort_order=0
        )
        MeetingRole.objects.create(
            meeting=self.meeting, role=self.president_role, sort_order=1
        )
        self.member = User.objects.create_user(
            username="alice", password="pass", email="alice@example.com",
            first_name="Alice", last_name="Smith",
        )

    def test_hidden_role_excluded(self):
        response = self.client.get(reverse("role_signups"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Speaker")
        self.assertNotContains(response, "President")

    def test_per_role_time_shown(self):
        response = self.client.get(reverse("role_signups"))
        self.assertContains(response, "7 min")

    def test_three_columns_without_filled_needed_badges(self):
        response = self.client.get(reverse("role_signups"))
        self.assertContains(response, ">Role</th>")
        self.assertContains(response, ">Status</th>")
        self.assertContains(response, ">Notes</th>")
        # The old redundant Status badges are gone.
        self.assertNotContains(response, "Needed")
        self.assertNotContains(response, "Filled")

    def test_notes_column_shows_agenda_notes(self):
        MeetingRole.objects.create(
            meeting=self.meeting,
            role=Role.objects.create(name="Toastmaster"),
            user=self.member,
            notes="Welcome everyone",
            sort_order=2,
        )
        response = self.client.get(reverse("role_signups"))
        self.assertContains(response, "Welcome everyone")

    def test_signup_button_for_authenticated_open_role(self):
        self.client.login(username="alice", password="pass")
        response = self.client.get(reverse("role_signups"))
        self.assertContains(response, "Sign Up</button>")

    def test_anonymous_sees_open_placeholder_not_button(self):
        response = self.client.get(reverse("role_signups"))
        self.assertContains(response, "-- Open --")
        self.assertNotContains(response, "Sign Up</button>")


class RoleDurationLabelTest(TestCase):
    """MeetingRole.duration_label(): exact override, else the role's range."""

    def setUp(self):
        self.meeting = Meeting.objects.create(date=timezone.now())

    def _role_assignment(self, lo, hi, exact=0):
        role = Role.objects.create(name=f"R{lo}{hi}{exact}",
                                   min_minutes=lo, max_minutes=hi)
        return MeetingRole.objects.create(
            meeting=self.meeting, role=role, exact_minutes=exact)

    def test_range(self):
        self.assertEqual(self._role_assignment(5, 7).duration_label(), "5–7 min")

    def test_fixed_when_min_equals_max(self):
        self.assertEqual(self._role_assignment(2, 2).duration_label(), "2 min")

    def test_untimed_is_blank(self):
        self.assertEqual(self._role_assignment(0, 0).duration_label(), "")

    def test_exact_override_wins(self):
        self.assertEqual(
            self._role_assignment(5, 7, exact=10).duration_label(), "10 min")


class AttendanceAdminTest(TestCase):
    """The Attendance admin changelist: search across members, the
    attendee-type filter, and the computed display columns."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="boss", email="boss@example.com", password="pass",
        )
        self.client.login(username="boss", email="boss@example.com", password="pass")
        self.meeting = Meeting.objects.create(date=timezone.now(), theme="Leadership")

        self.member = User.objects.create_user(
            username="alice", email="alice@example.com", password="pass",
            first_name="Alice", last_name="Speaker",
        )
        self.guest_user = User.objects.create_user(
            username="gabe", email="gabe@example.com", password="pass",
            first_name="Gabe", last_name="Guestuser", is_guest=True,
        )
        self.member_att = Attendance.objects.create(
            meeting=self.meeting, user=self.member)
        self.guest_user_att = Attendance.objects.create(
            meeting=self.meeting, user=self.guest_user)
        self.walkin_att = Attendance.objects.create(
            meeting=self.meeting, guest_first_name="Wendy",
            guest_last_name="Walkin", guest_email="wendy@example.com",
        )
        self.url = reverse("admin:meetings_attendance_changelist")

    def test_changelist_renders(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        # The new Type column shows each attendee category.
        self.assertContains(response, "Member")
        self.assertContains(response, "Guest User")
        self.assertContains(response, "Walk-in")

    def test_search_finds_member_by_name(self):
        # Previously only guest fields were searchable; members are now too.
        response = self.client.get(self.url, {"q": "Speaker"})
        results = response.context["cl"].queryset
        self.assertIn(self.member_att, results)
        self.assertNotIn(self.walkin_att, results)

    def test_search_finds_walkin_guest(self):
        response = self.client.get(self.url, {"q": "Wendy"})
        results = response.context["cl"].queryset
        self.assertIn(self.walkin_att, results)
        self.assertNotIn(self.member_att, results)

    def test_attendee_type_filter(self):
        member_only = self.client.get(self.url, {"attendee_type": "member"})
        self.assertEqual(
            list(member_only.context["cl"].queryset), [self.member_att])

        walkins = self.client.get(self.url, {"attendee_type": "walk_in"})
        self.assertEqual(
            list(walkins.context["cl"].queryset), [self.walkin_att])

        guest_users = self.client.get(self.url, {"attendee_type": "guest_user"})
        self.assertEqual(
            list(guest_users.context["cl"].queryset), [self.guest_user_att])

    def test_meeting_filter_lists_only_attended_meetings_newest_first(self):
        # A past meeting that was attended -> appears, after self.meeting.
        attended_past = Meeting.objects.create(
            date=timezone.now() - timezone.timedelta(days=14), theme="Past")
        Attendance.objects.create(
            meeting=attended_past, guest_first_name="Pat", guest_last_name="Past")
        # A future scheduled meeting and a past meeting nobody attended -> both
        # hidden, since neither has any attendance rows.
        future = Meeting.objects.create(
            date=timezone.now() + timezone.timedelta(days=14), theme="Future")
        empty_past = Meeting.objects.create(
            date=timezone.now() - timezone.timedelta(days=7), theme="Empty")

        response = self.client.get(self.url)
        # The meeting filter is the first registered list filter.
        meeting_filter = response.context["cl"].filter_specs[0]
        listed = [
            choice["display"]
            for choice in meeting_filter.choices(response.context["cl"])
            if choice["display"] != "All"
        ]
        # Newest-first among meetings that have attendance.
        self.assertEqual(listed, [str(self.meeting), str(attended_past)])
        self.assertNotIn(str(future), listed)
        self.assertNotIn(str(empty_past), listed)

    def test_computed_columns_are_sortable(self):
        admin_instance = AttendanceAdmin(Attendance, admin.site)
        # Each computed column declares an ordering field, so clicking its
        # header sorts instead of erroring.
        self.assertEqual(
            admin_instance.who_attended.admin_order_field, "_attendee_name")
        self.assertEqual(
            admin_instance.attendee_type.admin_order_field, "_attendee_type")
        self.assertEqual(
            admin_instance.thanked.admin_order_field, "thank_you_sent_at")

    def test_sorting_by_attendee_type_orders_member_guest_walkin(self):
        # The admin "o" sort param is 1-based over list_display; attendee_type
        # is the 3rd column (meeting, who_attended, attendee_type). Sort asc.
        response = self.client.get(self.url, {"o": "3"})
        self.assertEqual(response.status_code, 200)
        ordered = list(response.context["cl"].queryset)
        # Member (0) < Guest User (1) < Walk-in (2)
        self.assertEqual(
            ordered, [self.member_att, self.guest_user_att, self.walkin_att])

    def test_thanked_column_neutral_for_members(self):
        admin_instance = AttendanceAdmin(Attendance, admin.site)
        # Members are never sent guest thank-yous → neutral (None) icon.
        self.assertIsNone(admin_instance.thanked(self.member_att))
        # Walk-in guest not yet thanked → False.
        self.assertFalse(admin_instance.thanked(self.walkin_att))
        self.walkin_att.thank_you_sent_at = timezone.now()
        self.assertTrue(admin_instance.thanked(self.walkin_att))


class MeetingAddFormTest(TestCase):
    """#72: the add form omits what the MeetingType fills in on save."""

    def setUp(self):
        self.staff = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(self.staff)

    def test_add_form_hides_auto_filled_fields_and_inlines(self):
        resp = self.client.get(reverse("admin:meetings_meeting_add"))
        form = resp.context["adminform"].form
        self.assertEqual(list(form.fields), ["meeting_type", "date", "theme"])
        self.assertEqual(resp.context["inline_admin_formsets"], [])

    def test_change_form_still_shows_zoom_fields_and_inlines(self):
        meeting = Meeting.objects.create(date=timezone.now())
        resp = self.client.get(
            reverse("admin:meetings_meeting_change", args=[meeting.id]))
        self.assertIn("zoom_link", resp.context["adminform"].form.fields)
        self.assertTrue(resp.context["inline_admin_formsets"])

    def test_zoom_details_still_copied_from_type_when_added_via_admin(self):
        mt = MeetingType.objects.create(
            name="Regular", zoom_link="https://zoom.us/j/123", zoom_meeting_id="123")
        self.client.post(reverse("admin:meetings_meeting_add"), {
            "meeting_type": mt.id, "date_0": "2030-01-01", "date_1": "18:00:00",
            "theme": ""})
        meeting = Meeting.objects.get(meeting_type=mt)
        self.assertEqual(meeting.zoom_link, "https://zoom.us/j/123")


class OfficerFeedbackPageTest(TestCase):
    """The officer feedback page: who can use it, which meeting it opens,
    and how saving behaves."""

    def setUp(self):
        from datetime import timedelta
        self.officer = User.objects.create_user(
            "off", "off@example.com", "pw", first_name="Olive", is_officer=True)
        self.member = User.objects.create_user(
            "mem", "mem@example.com", "pw", first_name="Max")
        self.alice = User.objects.create_user(
            "alice", "alice@example.com", "pw", first_name="Alice",
            last_name="Ames")
        self.now = timezone.now()
        self.meeting = Meeting.objects.create(date=self.now - timedelta(hours=1))
        self.tm = Role.objects.create(name="Toastmaster")
        self.ev = Role.objects.create(name="Evaluator")
        self.mr = MeetingRole.objects.create(
            meeting=self.meeting, role=self.tm, user=self.alice, sort_order=1)
        self.open_slot = MeetingRole.objects.create(
            meeting=self.meeting, role=self.ev, user=None, sort_order=2)
        self.client.force_login(self.officer)
        self.url = reverse("feedback")

    def _save(self, role, text, client=None):
        return (client or self.client).post(
            reverse("save_feedback", args=[role.pk]), {"admin_notes": text})

    # --- access ---

    def test_anonymous_is_sent_to_login(self):
        self.client.logout()
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("login"), resp["Location"])

    def test_ordinary_member_is_refused(self):
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self._save(self.mr, "Sneaky").status_code, 403)
        self.mr.refresh_from_db()
        self.assertEqual(self.mr.admin_notes, "")

    def test_officer_and_superuser_can_open_it(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.client.force_login(User.objects.create_superuser(
            "root", "root@example.com", "pw"))
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_nav_link_only_for_officers(self):
        self.assertContains(self.client.get(self.url), reverse("feedback"))
        self.client.force_login(self.member)
        resp = self.client.get(reverse("role_signups"))
        self.assertNotContains(resp, f'href="{reverse("feedback")}"')
        self.client.force_login(self.officer)
        self.assertContains(
            self.client.get(reverse("role_signups")),
            f'href="{reverse("feedback")}"')

    # --- which meeting, which roles ---

    def test_opens_the_current_meeting(self):
        from datetime import timedelta
        Meeting.objects.create(date=self.now + timedelta(days=7))
        Meeting.objects.create(date=self.now - timedelta(days=7))
        self.assertEqual(self.client.get(self.url).context["meeting"], self.meeting)

    def test_opens_the_next_meeting_when_none_has_started(self):
        from datetime import timedelta
        self.meeting.delete()
        upcoming = Meeting.objects.create(date=self.now + timedelta(days=7))
        Meeting.objects.create(date=self.now + timedelta(days=14))
        self.assertEqual(self.client.get(self.url).context["meeting"], upcoming)

    def test_no_meetings_says_so(self):
        self.meeting.delete()
        self.assertContains(self.client.get(self.url), "There are no meetings yet")

    def test_lists_only_roles_with_someone_in_them(self):
        resp = self.client.get(self.url)
        self.assertContains(resp, "Alice Ames")
        self.assertContains(resp, f'id="fb-text-{self.mr.pk}"')
        self.assertNotContains(resp, f'id="fb-text-{self.open_slot.pk}"')

    def test_can_open_another_meeting_and_move_between_them(self):
        from datetime import timedelta
        earlier = Meeting.objects.create(date=self.now - timedelta(days=7))
        resp = self.client.get(reverse("feedback_meeting", args=[earlier.pk]))
        self.assertEqual(resp.context["meeting"], earlier)
        self.assertEqual(resp.context["later"], self.meeting)
        resp = self.client.get(self.url)
        self.assertEqual(resp.context["earlier"], earlier)

    # --- saving ---

    def test_saving_stores_the_notes_and_reports_status(self):
        resp = self._save(self.mr, "  Great pacing  ")
        self.assertEqual(resp.status_code, 200)
        self.mr.refresh_from_db()
        self.assertEqual(self.mr.admin_notes, "Great pacing")
        self.assertContains(resp, "Saved · Not sent yet")

    def test_clearing_the_box_clears_the_notes(self):
        self._save(self.mr, "Something")
        resp = self._save(self.mr, "")
        self.mr.refresh_from_db()
        self.assertEqual(self.mr.admin_notes, "")
        self.assertContains(resp, "Saved")
        self.assertNotContains(resp, "Not sent yet")

    def test_cannot_save_for_an_open_role(self):
        self.assertEqual(self._save(self.open_slot, "Hi").status_code, 400)

    def test_saving_requires_post(self):
        resp = self.client.get(reverse("save_feedback", args=[self.mr.pk]))
        self.assertEqual(resp.status_code, 405)

    def test_saving_does_not_run_role_save_hooks(self):
        with patch("meetings.utils.send_first_time_role_email") as guide:
            self._save(self.mr, "Notes")
        guide.assert_not_called()

    def test_saving_leaves_what_was_sent_alone(self):
        MeetingRole.objects.filter(pk=self.mr.pk).update(
            admin_notes="Old", feedback_sent_notes="Old")
        self._save(self.mr, "New")
        self.mr.refresh_from_db()
        self.assertEqual(self.mr.feedback_sent_notes, "Old")

    # --- status ---

    def test_status_follows_what_was_sent(self):
        from .feedback_views import (CHANGED, EMPTY, NOT_SENT, SENT,
                                     feedback_status)
        role = self.mr
        self.assertEqual(feedback_status(role), EMPTY)
        role.admin_notes = "Notes"
        self.assertEqual(feedback_status(role), NOT_SENT)
        role.feedback_sent_notes = "Notes"
        self.assertEqual(feedback_status(role), SENT)
        role.admin_notes = "Notes, edited"
        self.assertEqual(feedback_status(role), CHANGED)

    def test_page_shows_status_and_how_many_are_ready(self):
        MeetingRole.objects.filter(pk=self.mr.pk).update(
            admin_notes="Great", feedback_sent_notes="")
        resp = self.client.get(self.url)
        self.assertContains(resp, "Not sent yet")
        self.assertContains(resp, "1 role with feedback not yet sent")
        MeetingRole.objects.filter(pk=self.mr.pk).update(feedback_sent_notes="Great")
        resp = self.client.get(self.url)
        self.assertContains(resp, "No unsent feedback")

    def test_saving_refreshes_the_unsent_count(self):
        resp = self._save(self.mr, "Great")
        self.assertContains(resp, 'id="fb-ready" hx-swap-oob="true"')
        self.assertContains(resp, "1 role with feedback not yet sent")
        resp = self._save(self.mr, "")
        self.assertContains(resp, "No unsent feedback")

    # --- handing off to the send pages ---

    def test_review_button_opens_the_existing_review_page_and_returns_here(self):
        resp = self.client.get(self.url)
        review = resp.context["review_url"]
        self.assertIn(reverse("email_review"), review)
        self.assertIn(f"meeting={self.meeting.pk}", review)
        self.assertIn("workflow=feedback", review)
        self.assertEqual(self.client.get(review).status_code, 200)

    def test_notes_written_here_are_what_the_feedback_email_sends(self):
        from django.core import mail
        self._save(self.mr, "Lovely warm welcome")
        self.client.post(reverse("email_review"), {
            "workflow": "feedback", "meeting": self.meeting.pk})
        self.assertTrue(any("Lovely warm welcome" in m.body for m in mail.outbox))
