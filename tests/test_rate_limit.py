"""Unit and HTTP tests for sliding-window rate limiting."""

import asyncio
import json
from unittest import TestCase
from unittest.mock import patch

from app.core.auth import get_current_user
from app.core.rate_limit import SlidingWindowRateLimiter, reset_rate_limits
from app.db.session import get_db
from app.main import app
from tests._db_case import DatabaseCase


class SlidingWindowUnitTests(TestCase):
    def test_enforces_limit_isolates_keys_and_recovers_after_window(self) -> None:
        now = [100.0]
        limiter = SlidingWindowRateLimiter(clock=lambda: now[0])

        self.assertEqual(limiter.check("login", "1.1.1.1", 2, 60), (True, 0))
        self.assertEqual(limiter.check("login", "1.1.1.1", 2, 60), (True, 0))
        allowed, retry_after = limiter.check("login", "1.1.1.1", 2, 60)
        self.assertFalse(allowed)
        self.assertEqual(retry_after, 60)

        # Separate IP is unaffected
        self.assertEqual(limiter.check("login", "2.2.2.2", 2, 60), (True, 0))

        # Advance past window
        now[0] += 61.0
        self.assertEqual(limiter.check("login", "1.1.1.1", 2, 60), (True, 0))


class HttpRateLimitTests(DatabaseCase):
    def setUp(self) -> None:
        super().setUp()
        reset_rate_limits()
        app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        self.addCleanup(reset_rate_limits)

    def _post(self, path: str, payload: dict, *, ip: str = "10.0.0.1"):
        async def invoke():
            events = []
            body_bytes = json.dumps(payload).encode()

            async def receive():
                return {"type": "http.request", "body": body_bytes, "more_body": False}

            async def send(message):
                events.append(message)

            await app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.4"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": b"",
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"x-forwarded-for", ip.encode()),
                    ],
                    "server": ("test", 80),
                    "client": ("127.0.0.1", 1234),
                    "root_path": "",
                },
                receive,
                send,
            )
            start = next(e for e in events if e["type"] == "http.response.start")
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in start.get("headers", [])
            }
            body = b"".join(
                e.get("body", b"") for e in events if e["type"] == "http.response.body"
            )
            return start["status"], headers, json.loads(body) if body else None

        return asyncio.run(invoke())

    def test_login_rate_limit_returns_429_with_retry_after(self) -> None:
        with patch.dict(
            "os.environ",
            {"RATE_LIMIT_ENABLED": "1", "RATE_LIMIT_AUTH_PER_MINUTE": "2"},
        ):
            payload = {"email": "nobody@example.com", "password": "wrong-password"}
            s1, _, _ = self._post("/api/auth/login", payload, ip="203.0.113.10")
            s2, _, _ = self._post("/api/auth/login", payload, ip="203.0.113.10")
            s3, headers3, _ = self._post("/api/auth/login", payload, ip="203.0.113.10")
            s_other, _, _ = self._post("/api/auth/login", payload, ip="203.0.113.11")

        self.assertEqual(s1, 401)
        self.assertEqual(s2, 401)
        self.assertEqual(s3, 429)
        self.assertIn("retry-after", headers3)
        self.assertEqual(s_other, 401)

    def test_chat_completions_rate_limit_uses_openai_rate_limit_envelope(self) -> None:
        app.dependency_overrides[get_current_user] = lambda: self.user
        payload = {
            "model": "secretary-schedule",
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": False,
        }
        with patch.dict(
            "os.environ",
            {"RATE_LIMIT_ENABLED": "1", "RATE_LIMIT_CHAT_PER_MINUTE": "1"},
        ), patch(
            "app.api.chat.ask_schedule_ai",
            return_value={"intent": "answer", "answer": "Hi"},
        ):
            s1, _, _ = self._post("/v1/chat/completions", payload)
            s2, headers2, body2 = self._post("/v1/chat/completions", payload)

        self.assertEqual(s1, 200)
        self.assertEqual(s2, 429)
        self.assertIn("retry-after", headers2)
        self.assertEqual(body2["error"]["type"], "rate_limit_error")
        self.assertEqual(body2["error"]["code"], "429")
