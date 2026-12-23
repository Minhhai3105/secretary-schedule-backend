"""Tests for RFC 5545 iCalendar (.ics) single-schedule and range exports."""

from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException

from app.api.schedules import (
    create_schedule,
    export_schedules_ics,
    export_single_schedule_ics,
)
from app.schemas.schedule import ScheduleCreate
from app.services.ics import safe_ics_filename
from tests._db_case import DatabaseCase


class ScheduleIcsExportTests(DatabaseCase):
    def test_single_schedule_ics_escapes_fields_and_checks_ownership(self) -> None:
        start = datetime(2026, 12, 24, 2, 30, tzinfo=timezone.utc)
        schedule = create_schedule(
            ScheduleCreate(
                title="Q4 Review, Planning; Sync",
                starts_at_utc=start,
                ends_at_utc=start + timedelta(hours=1, minutes=30),
                meeting_mode="online",
                meeting_url="https://meet.example.com/q4-review",
                related_person="Mentor",
                preparation="Bring slides\nCheck metrics",
                notes="Follow-up; notes",
            ),
            self.user,
            self.db,
        )

        response = export_single_schedule_ics(schedule.id, self.user, self.db)
        self.assertEqual(response.media_type, "text/calendar; charset=utf-8")
        self.assertIn('filename="q4-review-planning-sync.ics"', response.headers["Content-Disposition"])

        text = response.body.decode("utf-8")
        self.assertIn("\r\n", text)
        self.assertIn("BEGIN:VCALENDAR\r\n", text)
        self.assertIn(f"UID:{schedule.id}@secretary-schedule\r\n", text)
        self.assertIn("DTSTART:20261224T023000Z\r\n", text)
        self.assertIn("DTEND:20261224T040000Z\r\n", text)
        self.assertIn("SUMMARY:Q4 Review\\, Planning\\; Sync\r\n", text)
        self.assertIn("URL:https://meet.example.com/q4-review\r\n", text)
        self.assertIn("STATUS:CONFIRMED\r\n", text)
        self.assertIn("END:VCALENDAR\r\n", text)

        with self.assertRaises(HTTPException) as denied:
            export_single_schedule_ics(schedule.id, self.other_user, self.db)
        self.assertEqual(denied.exception.status_code, 404)

    def test_range_export_defaults_duration_filters_by_person_and_validates_dates(self) -> None:
        start = datetime(2026, 12, 25, 3, 0, tzinfo=timezone.utc)  # 10:00 VN
        s_me = create_schedule(
            ScheduleCreate(
                title="Personal wrap-up",
                starts_at_utc=start,
                meeting_mode="offline",
                location="Room B",
                related_person="Me",
            ),
            self.user,
            self.db,
        )
        s_team = create_schedule(
            ScheduleCreate(
                title="Team lunch",
                starts_at_utc=start + timedelta(hours=2),
                meeting_mode="offline",
                related_person="Team",
            ),
            self.user,
            self.db,
        )

        response = export_schedules_ics(
            from_date=date(2026, 12, 25),
            to_date=date(2026, 12, 25),
            related_person="Me",
            user=self.user,
            db=self.db,
        )
        body = response.body.decode("utf-8")
        self.assertIn(f"UID:{s_me.id}@secretary-schedule", body)
        self.assertNotIn(f"UID:{s_team.id}@secretary-schedule", body)
        # No ends_at_utc defaults to +1 hour
        self.assertIn("DTSTART:20261225T030000Z\r\n", body)
        self.assertIn("DTEND:20261225T040000Z\r\n", body)

        with self.assertRaises(HTTPException) as bad_dates:
            export_schedules_ics(
                from_date=date(2026, 12, 26),
                to_date=date(2026, 12, 25),
                related_person=None,
                user=self.user,
                db=self.db,
            )
        self.assertEqual(bad_dates.exception.status_code, 422)

    def test_safe_ics_filename_handles_vietnamese_and_symbols(self) -> None:
        self.assertEqual(safe_ics_filename("Họp tổng kết thực tập!"), "hop-tong-ket-thuc-tap.ics")
        self.assertEqual(safe_ics_filename("!!!"), "schedule.ics")
