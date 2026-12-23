"""Tests for health/readiness endpoints, X-Request-ID header, and internal cron trigger."""

import asyncio
import json
from unittest.mock import patch

from app.db.session import get_db
from app.main import app
from tests._db_case import DatabaseCase


def _asgi_call(method: str, path: str, headers: dict[str, str] | None = None):
    async def invoke():
        events = []
        raw_headers = [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in (headers or {}).items()
        ]

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            events.append(message)

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": raw_headers,
                "server": ("test", 80),
                "client": ("127.0.0.1", 1234),
                "root_path": "",
            },
            receive,
            send,
        )
        start = next(e for e in events if e["type"] == "http.response.start")
        resp_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in start.get("headers", [])
        }
        body = b"".join(
            e.get("body", b"") for e in events if e["type"] == "http.response.body"
        )
        return start["status"], resp_headers, json.loads(body) if body else None

    return asyncio.run(invoke())


class HealthAndInternalTriggerTests(DatabaseCase):
    def setUp(self) -> None:
        super().setUp()
        app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)

    def test_health_and_readiness_include_request_id(self) -> None:
        status, headers, body = _asgi_call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok"})
        self.assertTrue(headers.get("x-request-id"))

        r_status, r_headers, r_body = _asgi_call(
            "GET", "/health/ready", headers={"X-Request-ID": "trace-123"}
        )
        self.assertEqual(r_status, 200)
        self.assertEqual(r_body, {"status": "ready", "database": "ok"})
        self.assertEqual(r_headers["x-request-id"], "trace-123")

    def test_readiness_returns_503_when_database_query_fails(self) -> None:
        class BrokenSession:
            def execute(self, *_args, **_kwargs):
                raise RuntimeError("DB offline")

        app.dependency_overrides[get_db] = lambda: BrokenSession()
        status, _, body = _asgi_call("GET", "/health/ready")
        self.assertEqual(status, 503)
        self.assertEqual(body, {"status": "unavailable", "database": "error"})

    def test_internal_reminder_trigger_auth_and_execution(self) -> None:
        with patch.dict("os.environ", {"REMINDER_CRON_SECRET": ""}):
            status_unconf, _, _ = _asgi_call("POST", "/internal/reminders/run")
        self.assertEqual(status_unconf, 503)

        with patch.dict("os.environ", {"REMINDER_CRON_SECRET": "super-secret-cron-token"}):
            status_missing, _, _ = _asgi_call("POST", "/internal/reminders/run")
            status_wrong, _, _ = _asgi_call(
                "POST", "/internal/reminders/run", headers={"X-Cron-Secret": "wrong"}
            )
            with patch(
                "app.api.internal.run_reminder_cycle", return_value=["d1", "d2"]
            ) as run_cycle:
                status_ok, _, body_ok = _asgi_call(
                    "POST",
                    "/internal/reminders/run",
                    headers={"X-Cron-Secret": "super-secret-cron-token"},
                )

        self.assertEqual(status_missing, 401)
        self.assertEqual(status_wrong, 401)
        self.assertEqual(status_ok, 200)
        self.assertEqual(body_ok["processed"], 2)
        run_cycle.assert_called_once()
