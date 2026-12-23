"""Internal operational endpoints (e.g., cron-triggered reminder cycles)."""

from os import environ
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.services.mailer import smtp_configured
from app.services.reminders import run_reminder_cycle

router = APIRouter(prefix="/internal", tags=["Internal"])


class ReminderRunResponse(BaseModel):
    processed: int
    smtp_configured: bool


@router.post("/reminders/run", response_model=ReminderRunResponse)
def trigger_reminder_cycle(
    x_cron_secret: str | None = Header(default=None, alias="X-Cron-Secret"),
    db: Session = Depends(get_db),
) -> ReminderRunResponse:
    expected = environ.get("REMINDER_CRON_SECRET", "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Reminder cron trigger is not configured",
        )
    if not x_cron_secret or not secrets.compare_digest(x_cron_secret.strip(), expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid cron secret",
        )

    processed = run_reminder_cycle(db)
    return ReminderRunResponse(
        processed=len(processed),
        smtp_configured=smtp_configured(),
    )
