"""PostgreSQL-backed email delivery audit list and detail tests."""

from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException

from app.api.email_deliveries import get_email_delivery, list_email_deliveries
from app.models.email_attempt import EmailAttempt
from app.models.email_delivery import EmailDelivery
from app.models.schedule import Schedule
from tests._db_case import DatabaseCase


class EmailDeliveryAuditTests(DatabaseCase):
    def _seed_delivery(
        self,
        *,
        user,
        kind: str = "near",
        status: str = "sent",
        due_at: datetime,
        schedule_id=None,
    ) -> EmailDelivery:
        delivery = EmailDelivery(
            id=uuid4(),
            user_id=user.id,
            schedule_id=schedule_id,
            event_key=f"{kind}:{uuid4().hex}",
            kind=kind,
            applicable_date_vietnam=due_at.date(),
            due_at_utc=due_at,
            status=status,
            sent_at_utc=due_at if status == "sent" else None,
        )
        self.db.add(delivery)
        self.db.flush()
        return delivery

    def test_list_filters_by_status_kind_date_and_isolates_users(self) -> None:
        base = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)  # 2026-12-10 09:00 VN
        schedule = Schedule(
            user_id=self.user.id,
            title="Board sync",
            starts_at_utc=base + timedelta(hours=1),
            meeting_mode="online",
            related_person="Me",
        )
        self.db.add(schedule)
        self.db.flush()

        d_sent = self._seed_delivery(
            user=self.user, kind="near", status="sent", due_at=base, schedule_id=schedule.id
        )
        d_failed = self._seed_delivery(
            user=self.user, kind="daily", status="failed", due_at=base + timedelta(days=1)
        )
        self.db.add(
            EmailAttempt(
                delivery_id=d_failed.id,
                attempt_number=1,
                status="failed",
                started_at_utc=base + timedelta(days=1),
                finished_at_utc=base + timedelta(days=1, seconds=5),
                error_message="SMTPAuthenticationError",
            )
        )
        # Other user's delivery must never leak
        self._seed_delivery(user=self.other_user, kind="near", status="sent", due_at=base)
        self.db.flush()

        all_page = list_email_deliveries(
            from_date=None, to_date=None, delivery_status=None, kind=None, page=1,
            user=self.user, db=self.db,
        )
        self.assertEqual(all_page.paging.total, 2)
        self.assertEqual([item.id for item in all_page.deliveries], [d_failed.id, d_sent.id])

        failed_page = list_email_deliveries(
            from_date=date(2026, 12, 11),
            to_date=date(2026, 12, 11),
            delivery_status="failed",
            kind="daily",
            page=1,
            user=self.user,
            db=self.db,
        )
        self.assertEqual([item.id for item in failed_page.deliveries], [d_failed.id])

        with self.assertRaises(HTTPException) as bad_range:
            list_email_deliveries(
                from_date=date(2026, 12, 12),
                to_date=date(2026, 12, 10),
                delivery_status=None,
                kind=None,
                page=1,
                user=self.user,
                db=self.db,
            )
        self.assertEqual(bad_range.exception.status_code, 422)

    def test_delivery_detail_returns_ordered_attempts_and_blocks_other_user(self) -> None:
        base = datetime(2026, 12, 15, 5, 0, tzinfo=timezone.utc)
        delivery = self._seed_delivery(user=self.user, kind="update", status="sent", due_at=base)
        self.db.add_all(
            [
                EmailAttempt(
                    delivery_id=delivery.id,
                    attempt_number=2,
                    status="success",
                    started_at_utc=base + timedelta(minutes=5),
                    finished_at_utc=base + timedelta(minutes=5, seconds=2),
                ),
                EmailAttempt(
                    delivery_id=delivery.id,
                    attempt_number=1,
                    status="failed",
                    started_at_utc=base,
                    finished_at_utc=base + timedelta(seconds=3),
                    error_message="TimeoutError",
                ),
            ]
        )
        self.db.flush()

        detail = get_email_delivery(delivery.id, self.user, self.db)
        self.assertEqual([a.attempt_number for a in detail.attempts], [1, 2])
        self.assertEqual(detail.attempts[0].error_message, "TimeoutError")
        self.assertEqual(detail.attempts[1].status, "success")

        with self.assertRaises(HTTPException) as denied:
            get_email_delivery(delivery.id, self.other_user, self.db)
        self.assertEqual(denied.exception.status_code, 404)
