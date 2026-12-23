"""RFC 5545 iCalendar (.ics) export helpers for schedules."""

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
import re
import unicodedata

from app.models.schedule import Schedule

DEFAULT_EVENT_DURATION = timedelta(hours=1)
PRODID = "-//Secretary Schedule//Schedule Assistant//EN"


def _escape_ics_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _fold_line(line: str) -> str:
    """Fold content lines to at most 75 UTF-8 octets per RFC 5545 Section 3.1."""
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return line

    chunks: list[str] = []
    current = ""
    limit = 75
    for char in line:
        candidate = current + char
        if len(candidate.encode("utf-8")) > limit:
            chunks.append(current)
            current = " " + char
            limit = 75
        else:
            current = candidate
    if current:
        chunks.append(current)
    return "\r\n".join(chunks)


def safe_ics_filename(label: str, fallback: str = "schedule") -> str:
    normalized = unicodedata.normalize("NFKD", label)
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_only).strip("-")
    base = slug[:60] or fallback
    return f"{base}.ics"


def _event_lines(schedule: Schedule, dtstamp: str) -> list[str]:
    start = schedule.starts_at_utc.astimezone(timezone.utc)
    end = (
        schedule.ends_at_utc.astimezone(timezone.utc)
        if schedule.ends_at_utc is not None
        else start + DEFAULT_EVENT_DURATION
    )
    status = "CANCELLED" if schedule.cancelled_at_utc is not None else "CONFIRMED"

    description_parts = [
        f"Mode: {'Online' if schedule.meeting_mode == 'online' else 'In person'}",
        f"Related person: {schedule.related_person}",
    ]
    if schedule.meeting_url:
        description_parts.append(f"Meeting URL: {schedule.meeting_url}")
    if schedule.preparation:
        description_parts.append(f"Preparation: {schedule.preparation}")
    if schedule.notes:
        description_parts.append(f"Notes: {schedule.notes}")

    lines = [
        "BEGIN:VEVENT",
        f"UID:{schedule.id}@secretary-schedule",
        f"DTSTAMP:{dtstamp}",
        f"DTSTART:{_format_utc(start)}",
        f"DTEND:{_format_utc(end)}",
        f"SUMMARY:{_escape_ics_text(schedule.title)}",
        f"STATUS:{status}",
        f"SEQUENCE:{max(0, schedule.version - 1)}",
        f"DESCRIPTION:{_escape_ics_text(chr(10).join(description_parts))}",
    ]
    location = (
        schedule.meeting_url
        if schedule.meeting_mode == "online" and schedule.meeting_url
        else schedule.location
    )
    if location:
        lines.append(f"LOCATION:{_escape_ics_text(location)}")
    if schedule.meeting_url:
        lines.append(f"URL:{schedule.meeting_url}")
    lines.append("END:VEVENT")
    return lines


def render_schedules_ics(
    schedules: Iterable[Schedule],
    *,
    calendar_name: str = "Secretary Schedule",
    now_utc: datetime | None = None,
) -> str:
    dtstamp = _format_utc(now_utc or datetime.now(timezone.utc))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape_ics_text(calendar_name)}",
        "X-WR-TIMEZONE:Asia/Ho_Chi_Minh",
    ]
    for schedule in schedules:
        lines.extend(_event_lines(schedule, dtstamp))
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_line(line) for line in lines) + "\r\n"


def render_schedule_ics(
    schedule: Schedule, *, now_utc: datetime | None = None
) -> str:
    return render_schedules_ics(
        [schedule],
        calendar_name=schedule.title,
        now_utc=now_utc,
    )
