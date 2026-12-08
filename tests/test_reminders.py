"""PostgreSQL-backed tests for sending and retrying email reminders."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from sqlalchemy import select

from app.api.email_deliveries import get_email_delivery, list_email_deliveries
from app.api.schedules import create_schedule
from app.models.email_attempt import EmailAttempt
from app.models.email_delivery import EmailDelivery
from app.schemas.schedule import ScheduleCreate
from app.services.mailer import (
    password_reset_mail_configured,
    send_email_message,
    smtp_configured,
)
from app.services.reminders import (
    MAX_ATTEMPTS,
    enqueue_due_reminders,
    process_due_deliveries,
    run_reminder_cycle,
)
from tests._reminder_case import (
    ReminderDatabaseCase,
    VIETNAM_TZ,
    relative_morning_utc,
)


class ReminderWorkerTests(ReminderDatabaseCase):
    def test_daily_and_near_reminders_enqueued_and_sent_once(self) -> None:
        now = relative_morning_utc()
        schedule = create_schedule(
            ScheduleCreate(
                title="Morning briefing",
                starts_at_utc=now + timedelta(minutes=20),
                meeting_mode="online",
                meeting_url="https://meet.example.com/briefing",
            ),
            self.user,
            self.db,
        )

        sent_messages: list[dict[str, str]] = []

        def fake_send(
            *, to_email: str, subject: str, body: str, html_body: str | None = None
        ) -> None:
            sent_messages.append(
                {"to": to_email, "subject": subject, "body": body}
            )

        created = enqueue_due_reminders(self.db, now_utc=now)
        self.assertEqual(len(created), 2)
        self.assertEqual(len(enqueue_due_reminders(self.db, now_utc=now)), 0)

        processed = process_due_deliveries(
            self.db,
            now_utc=now,
            retry_delay=timedelta(0),
            send_fn=fake_send,
        )
        self.assertEqual(len(processed), 2)
        self.assertEqual(len(sent_messages), 2)

        page = list_email_deliveries(
            from_date=None,
            to_date=None,
            delivery_status="sent",
            kind=None,
            page=1,
            user=self.user,
            db=self.db,
        )
        self.assertEqual(page.paging.total, 2)
        kinds = {item.kind for item in page.deliveries}
        self.assertEqual(kinds, {"daily", "near"})
        near_item = next(item for item in page.deliveries if item.kind == "near")
        self.assertEqual(near_item.schedule_id, schedule.id)

    def test_failed_delivery_retries_up_to_four_attempts_and_records_reason(self) -> None:
        now = relative_morning_utc()
        self.settings.near_enabled = False
        self.db.flush()

        enqueue_due_reminders(self.db, now_utc=now)

        def failing_send(
            *, to_email: str, subject: str, body: str, html_body: str | None = None
        ) -> None:
            raise ConnectionError("SMTP connection refused")

        for step in range(MAX_ATTEMPTS + 2):
            process_due_deliveries(
                self.db,
                now_utc=now + timedelta(minutes=step * 5),
                retry_delay=timedelta(minutes=5),
                send_fn=failing_send,
            )

        delivery = self.db.scalar(
            select(EmailDelivery).where(EmailDelivery.user_id == self.user.id)
        )
        self.assertIsNotNone(delivery)
        detail = get_email_delivery(delivery.id, self.user, self.db)
        self.assertEqual(detail.status, "failed")
        self.assertEqual(len(detail.attempts), MAX_ATTEMPTS)
        self.assertEqual(
            [item.attempt_number for item in detail.attempts], [1, 2, 3, 4]
        )
        self.assertIn(
            "ConnectionError: SMTP connection refused",
            detail.attempts[-1].error_message or "",
        )

    def test_deliveries_send_both_plain_text_and_html_body(self) -> None:
        now = relative_morning_utc()
        schedule = create_schedule(
            ScheduleCreate(
                title="Sprint Planning & Review",
                starts_at_utc=now + timedelta(minutes=20),
                meeting_mode="online",
                meeting_url="https://meet.google.com/abc-xyz",
                preparation="Review backlog tickets",
                notes="Bring story point estimates",
            ),
            self.user,
            self.db,
        )

        sent_deliveries: list[dict[str, str]] = []

        def capture_send(*, to_email: str, subject: str, body: str, html_body: str | None = None) -> None:
            sent_deliveries.append({
                "to": to_email,
                "subject": subject,
                "body": body,
                "html": html_body or "",
            })

        enqueue_due_reminders(self.db, now_utc=now)
        processed = process_due_deliveries(
            self.db,
            now_utc=now,
            retry_delay=timedelta(0),
            send_fn=capture_send,
        )

        near_item = next(item for item in sent_deliveries if "Upcoming" in item["subject"])
        self.assertIn("Sprint Planning & Review", near_item["subject"])
        # Plain text assertions
        self.assertIn("https://meet.google.com/abc-xyz", near_item["body"])
        self.assertIn("Review backlog tickets", near_item["body"])
        # HTML assertions
        self.assertIn("Tham gia cuộc họp", near_item["html"])
        self.assertIn("https://meet.google.com/abc-xyz", near_item["html"])
        self.assertIn("Review backlog tickets", near_item["html"])
        self.assertIn("Bring story point estimates", near_item["html"])

    def test_send_fn_type_error_fails_attempt_without_duplicate_call(self) -> None:
        now = relative_morning_utc()
        self.settings.near_enabled = False
        self.db.flush()
        enqueue_due_reminders(self.db, now_utc=now)

        call_count = 0

        def buggy_send(
            *, to_email: str, subject: str, body: str, html_body: str | None = None
        ) -> None:
            nonlocal call_count
            call_count += 1
            raise TypeError("internal sender error after dispatch")

        processed = process_due_deliveries(
            self.db,
            now_utc=now,
            retry_delay=timedelta(0),
            send_fn=buggy_send,
        )
        self.assertEqual(len(processed), 1)
        self.assertEqual(call_count, 1)
        self.assertEqual(processed[0].status, "failed")

        attempt = self.db.scalar(
            select(EmailAttempt).where(EmailAttempt.delivery_id == processed[0].id)
        )
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt.status, "failed")
        self.assertIn("TypeError", attempt.error_message or "")

    def test_batch_size_limits_cycle_and_skips_exhausted_failed_deliveries(self) -> None:
        now = relative_morning_utc()
        # Create an earlier failed delivery that already reached MAX_ATTEMPTS
        exhausted = EmailDelivery(
            user_id=self.user.id,
            schedule_id=None,
            event_key=f"daily:{self.user.id}:exhausted",
            kind="daily",
            applicable_date_vietnam=now.astimezone(VIETNAM_TZ).date(),
            due_at_utc=now - timedelta(hours=2),
            status="failed",
        )
        self.db.add(exhausted)
        self.db.flush()
        for num in range(1, MAX_ATTEMPTS + 1):
            self.db.add(
                EmailAttempt(
                    delivery_id=exhausted.id,
                    attempt_number=num,
                    status="failed",
                    started_at_utc=now - timedelta(hours=1),
                    finished_at_utc=now - timedelta(hours=1),
                    error_message="ConnectionError: failed",
                )
            )

        create_schedule(
            ScheduleCreate(
                title="Batch meeting",
                starts_at_utc=now + timedelta(minutes=20),
                meeting_mode="online",
                meeting_url="https://meet.example.com/batch",
            ),
            self.user,
            self.db,
        )
        created = enqueue_due_reminders(self.db, now_utc=now)
        self.assertEqual(len(created), 2)

        sent_subjects: list[str] = []

        def record_send(
            *, to_email: str, subject: str, body: str, html_body: str | None = None
        ) -> None:
            sent_subjects.append(subject)

        # batch_size=1 must skip the exhausted delivery and send 1 fresh eligible email
        first_batch = process_due_deliveries(
            self.db,
            now_utc=now,
            retry_delay=timedelta(0),
            send_fn=record_send,
            batch_size=1,
        )
        self.assertEqual(len(first_batch), 1)
        self.assertEqual(len(sent_subjects), 1)

        second_batch = process_due_deliveries(
            self.db,
            now_utc=now,
            retry_delay=timedelta(0),
            send_fn=record_send,
            batch_size=1,
        )
        self.assertEqual(len(second_batch), 1)
        self.assertEqual(len(sent_subjects), 2)

    def test_mailer_supports_ssl_465_and_starttls_587_configuration(self) -> None:
        ssl_env = {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "465",
            "SMTP_USERNAME": "bot@example.com",
            "SMTP_PASSWORD": "secret-password",
            "APP_FRONTEND_URL": "http://localhost:5173",
        }
        with patch.dict("os.environ", ssl_env, clear=False), patch(
            "app.services.mailer.smtplib.SMTP_SSL"
        ) as mock_smtp_ssl_cls:
            ssl_instance = MagicMock()
            mock_smtp_ssl_cls.return_value.__enter__.return_value = ssl_instance
            self.assertTrue(smtp_configured())
            self.assertTrue(password_reset_mail_configured())
            send_email_message(
                to_email="recipient@example.com",
                subject="Test SSL Reminder",
                body="SSL Reminder body",
            )
            mock_smtp_ssl_cls.assert_called_once()
            ssl_instance.login.assert_called_once_with(
                "bot@example.com", "secret-password"
            )
            ssl_instance.send_message.assert_called_once()

        starttls_env = {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "bot@example.com",
            "SMTP_PASSWORD": "secret-password",
            "APP_FRONTEND_URL": "http://localhost:5173",
        }
        with patch.dict("os.environ", starttls_env, clear=False), patch(
            "app.services.mailer.smtplib.SMTP"
        ) as mock_smtp_cls:
            smtp_instance = MagicMock()
            mock_smtp_cls.return_value.__enter__.return_value = smtp_instance
            self.assertTrue(smtp_configured())
            self.assertTrue(password_reset_mail_configured())
            send_email_message(
                to_email="recipient@example.com",
                subject="Test STARTTLS Reminder",
                body="STARTTLS Reminder body",
            )
            smtp_instance.starttls.assert_called_once()
            smtp_instance.login.assert_called_once_with(
                "bot@example.com", "secret-password"
            )
            smtp_instance.send_message.assert_called_once()

    def test_unconfigured_smtp_keeps_due_deliveries_pending_without_consuming_retries(
        self,
    ) -> None:
        now = relative_morning_utc()
        self.settings.near_enabled = False
        self.db.flush()

        unconfigured_env = {
            "SMTP_HOST": "",
            "SMTP_USERNAME": "",
            "SMTP_PASSWORD": "",
            "SMTP_FROM": "",
        }
        with patch.dict("os.environ", unconfigured_env, clear=False):
            self.assertFalse(smtp_configured())
            enqueue_due_reminders(self.db, now_utc=now)
            for step in range(MAX_ATTEMPTS + 1):
                processed = process_due_deliveries(
                    self.db,
                    now_utc=now + timedelta(minutes=step * 5),
                    retry_delay=timedelta(0),
                )
                self.assertEqual(processed, [])

        delivery = self.db.scalar(
            select(EmailDelivery).where(EmailDelivery.user_id == self.user.id)
        )
        self.assertIsNotNone(delivery)
        self.assertEqual(delivery.status, "pending")
        attempts = self.db.scalars(
            select(EmailAttempt).where(EmailAttempt.delivery_id == delivery.id)
        ).all()
        self.assertEqual(attempts, [])

    def test_past_near_reminder_is_cancelled_when_smtp_recovers_later(self) -> None:
        now = relative_morning_utc()
        self.settings.daily_enabled = False
        self.settings.near_enabled = True
        self.db.flush()

        past_schedule = create_schedule(
            ScheduleCreate(
                title="Yesterday Meeting",
                starts_at_utc=now + timedelta(minutes=15),
                meeting_mode="online",
                meeting_url="https://meet.example.com/past",
            ),
            self.user,
            self.db,
        )

        # 1) SMTP unconfigured: delivery stays pending with 0 attempts
        unconfigured_env = {
            "SMTP_HOST": "",
            "SMTP_USERNAME": "",
            "SMTP_PASSWORD": "",
            "SMTP_FROM": "",
        }
        with patch.dict("os.environ", unconfigured_env, clear=False):
            enqueue_due_reminders(self.db, now_utc=now)
            self.assertEqual(
                process_due_deliveries(self.db, now_utc=now, retry_delay=timedelta(0)),
                [],
            )

        past_delivery = self.db.scalar(
            select(EmailDelivery).where(
                EmailDelivery.schedule_id == past_schedule.id,
                EmailDelivery.kind == "near",
            )
        )
        self.assertIsNotNone(past_delivery)
        self.assertEqual(past_delivery.status, "pending")

        # 2) 24 hours later, SMTP is configured and a new future schedule is due
        later = now + timedelta(hours=24)
        future_schedule = create_schedule(
            ScheduleCreate(
                title="Future Meeting",
                starts_at_utc=later + timedelta(minutes=15),
                meeting_mode="online",
                meeting_url="https://meet.example.com/future",
            ),
            self.user,
            self.db,
        )

        configured_env = {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "465",
            "SMTP_USERNAME": "bot@example.com",
            "SMTP_PASSWORD": "secret-password",
            "SMTP_FROM": "bot@example.com",
        }
        with patch.dict("os.environ", configured_env, clear=False), patch(
            "app.services.mailer.smtplib.SMTP_SSL"
        ) as mock_ssl_cls:
            smtp_instance = MagicMock()
            mock_ssl_cls.return_value.__enter__.return_value = smtp_instance

            enqueue_due_reminders(self.db, now_utc=later)
            process_due_deliveries(self.db, now_utc=later, retry_delay=timedelta(0))

            self.assertEqual(smtp_instance.send_message.call_count, 1)
            sent_msg = smtp_instance.send_message.call_args.args[0]
            self.assertIn("Future Meeting", sent_msg["Subject"])
            self.assertNotIn("Yesterday Meeting", sent_msg["Subject"])

        self.db.refresh(past_delivery)
        self.assertEqual(past_delivery.status, "cancelled")
        past_attempts = self.db.scalars(
            select(EmailAttempt).where(EmailAttempt.delivery_id == past_delivery.id)
        ).all()
        self.assertEqual(past_attempts, [])

        future_delivery = self.db.scalar(
            select(EmailDelivery).where(
                EmailDelivery.schedule_id == future_schedule.id,
                EmailDelivery.kind == "near",
            )
        )
        self.assertIsNotNone(future_delivery)
        self.assertEqual(future_delivery.status, "sent")

    def test_process_due_deliveries_cancels_past_near_without_calling_sender(self) -> None:
        now = relative_morning_utc()
        self.settings.daily_enabled = False
        self.settings.near_enabled = True
        self.db.flush()

        schedule = create_schedule(
            ScheduleCreate(
                title="Already Started Meeting",
                starts_at_utc=now + timedelta(minutes=10),
                meeting_mode="offline",
                location="Room 1",
            ),
            self.user,
            self.db,
        )
        enqueue_due_reminders(self.db, now_utc=now)

        sent: list[str] = []

        def fake_send(
            *, to_email: str, subject: str, body: str, html_body: str | None = None
        ) -> None:
            sent.append(subject)

        # Call process_due_deliveries directly right at starts_at_utc (<= now)
        processed = process_due_deliveries(
            self.db,
            now_utc=schedule.starts_at_utc,
            retry_delay=timedelta(0),
            send_fn=fake_send,
        )
        self.assertEqual(sent, [])
        self.assertEqual(len(processed), 1)
        self.assertEqual(processed[0].status, "cancelled")

    def test_slow_first_email_cancels_second_near_reminder_that_started_mid_batch(
        self,
    ) -> None:
        t0 = relative_morning_utc()
        self.settings.daily_enabled = True
        self.settings.near_enabled = True
        self.db.flush()

        # Schedule starts 20 seconds after t0; daily reminder is due at 07:00 VN (t0 - 1h)
        # so daily sorts BEFORE the near reminder (due at t0 - 29m40s).
        schedule = create_schedule(
            ScheduleCreate(
                title="Imminent Sync",
                starts_at_utc=t0 + timedelta(seconds=20),
                meeting_mode="online",
                meeting_url="https://meet.example.com/imminent",
            ),
            self.user,
            self.db,
        )
        created = enqueue_due_reminders(self.db, now_utc=t0)
        self.assertEqual(len(created), 2)

        current_clock = [t0]

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return current_clock[0].astimezone(tz) if tz else current_clock[0]

        sent: list[str] = []

        def slow_send(
            *, to_email: str, subject: str, body: str, html_body: str | None = None
        ) -> None:
            sent.append(subject)
            # First email takes 25s over SMTP -> second meeting started 5s ago
            current_clock[0] = t0 + timedelta(seconds=25)

        with patch("app.services.reminders.datetime", FakeDateTime):
            processed = process_due_deliveries(
                self.db,
                now_utc=None,
                retry_delay=timedelta(0),
                send_fn=slow_send,
            )

        self.assertEqual(len(processed), 2)
        self.assertEqual(len(sent), 1)
        self.assertIn("Daily schedule summary", sent[0])

        near_delivery = self.db.scalar(
            select(EmailDelivery).where(
                EmailDelivery.schedule_id == schedule.id,
                EmailDelivery.kind == "near",
            )
        )
        self.assertIsNotNone(near_delivery)
        self.assertEqual(near_delivery.status, "cancelled")
        near_attempts = self.db.scalars(
            select(EmailAttempt).where(EmailAttempt.delivery_id == near_delivery.id)
        ).all()
        self.assertEqual(near_attempts, [])
