from contextlib import asynccontextmanager
import logging
from os import environ
import re
import threading
import time
from uuid import uuid4

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.chat_completions import router as chat_completions_router
from app.api.email_deliveries import router as email_deliveries_router
from app.api.internal import router as internal_router
from app.api.login import router as login_router
from app.api.logout import router as logout_router
from app.api.me import router as me_router
from app.api.password_reset import router as password_reset_router
from app.api.refresh import router as refresh_router
from app.api.reminder_settings import router as reminder_settings_router
from app.api.schedules import router as schedules_router
from app.db.session import engine, get_db
from app.services.reminders import run_reminder_cycle

logger = logging.getLogger(__name__)
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _embedded_worker_enabled() -> bool:
    return environ.get("EMBEDDED_REMINDER_WORKER", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _embedded_worker_interval() -> int:
    raw = environ.get("REMINDER_WORKER_INTERVAL_SECONDS", "60").strip()
    try:
        return max(15, int(raw))
    except ValueError:
        return 60


def _embedded_worker_loop(stop_event: threading.Event, interval_seconds: int) -> None:
    logger.info(
        "Starting embedded email reminder worker (interval=%ds)...",
        interval_seconds,
    )
    while not stop_event.is_set():
        try:
            with Session(engine) as db:
                processed = run_reminder_cycle(db)
            if processed:
                logger.info(
                    "Embedded reminder worker processed %d deliveries.",
                    len(processed),
                )
        except Exception:
            logger.exception("Embedded reminder worker cycle failed")
        stop_event.wait(interval_seconds)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    stop_event: threading.Event | None = None
    worker_thread: threading.Thread | None = None
    if _embedded_worker_enabled():
        stop_event = threading.Event()
        worker_thread = threading.Thread(
            target=_embedded_worker_loop,
            args=(stop_event, _embedded_worker_interval()),
            name="embedded-reminder-worker",
            daemon=True,
        )
        worker_thread.start()
    try:
        yield
    finally:
        if stop_event is not None:
            stop_event.set()
        if worker_thread is not None:
            worker_thread.join(timeout=5)


class RequestIdMiddleware:
    """Zero-buffering ASGI middleware that attaches X-Request-ID and logs requests."""

    def __init__(self, asgi_app) -> None:
        self.app = asgi_app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = ""
        for key, value in scope.get("headers", ()):
            if key.lower() == b"x-request-id":
                incoming = value.decode("latin-1").strip()
                break
        request_id = (
            incoming if REQUEST_ID_PATTERN.match(incoming) else uuid4().hex[:16]
        )
        started = time.perf_counter()
        status_code = 500

        async def send_with_request_id(message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = list(message.get("headers", ()))
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration_ms = (time.perf_counter() - started) * 1000.0
            logger.info(
                "%s %s -> %d (%.1fms) rid=%s",
                scope.get("method", ""),
                scope.get("path", ""),
                status_code,
                duration_ms,
                request_id,
            )


app = FastAPI(title="Secretary Schedule API", lifespan=lifespan)
app.add_middleware(RequestIdMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in environ.get(
            "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
        ).split(",")
        if origin.strip()
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "PUT", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    expose_headers=["X-Request-ID", "Retry-After", "Content-Disposition"],
)


app.include_router(auth_router)
app.include_router(login_router)
app.include_router(logout_router)
app.include_router(me_router)
app.include_router(refresh_router)
app.include_router(schedules_router)
app.include_router(reminder_settings_router)
app.include_router(email_deliveries_router)
app.include_router(password_reset_router)
app.include_router(chat_router)
app.include_router(chat_completions_router)
app.include_router(internal_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready")
def health_ready(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        logger.warning("Readiness database check failed")
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "database": "error"},
        )
    return {"status": "ready", "database": "ok"}
