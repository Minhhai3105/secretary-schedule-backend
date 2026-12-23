"""PostgreSQL-backed authentication, session rotation, profile, and password-change tests."""

import asyncio
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
import json
from unittest.mock import patch

from sqlalchemy import select

from app.core.rate_limit import reset_rate_limits
from app.core.security import verify_password
from app.db.session import get_db
from app.main import app
from app.models.auth_session import AuthSession
from app.models.refresh_token import RefreshToken
from app.models.reminder_setting import ReminderSetting
from app.models.user import User
from tests._db_case import DatabaseCase


def _asgi_request(
    method: str,
    path: str,
    *,
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
):
    async def invoke():
        body_bytes = json.dumps(payload).encode() if payload is not None else b""
        raw_headers = []
        if payload is not None:
            raw_headers.append((b"content-type", b"application/json"))
        for k, v in (headers or {}).items():
            raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
        if cookies:
            cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
            raw_headers.append((b"cookie", cookie_str.encode("latin-1")))

        events = []

        async def receive():
            return {"type": "http.request", "body": body_bytes, "more_body": False}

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
                "client": ("127.0.0.1", 12345),
                "root_path": "",
            },
            receive,
            send,
        )
        start = next(e for e in events if e["type"] == "http.response.start")
        body = b"".join(
            e.get("body", b"") for e in events if e["type"] == "http.response.body"
        )
        resp_headers = [
            (k.decode("latin-1").lower(), v.decode("latin-1"))
            for k, v in start.get("headers", [])
        ]
        parsed_cookies = {}
        for k, v in resp_headers:
            if k == "set-cookie":
                jar = SimpleCookie()
                jar.load(v)
                for name, morsel in jar.items():
                    parsed_cookies[name] = morsel.value
        data = json.loads(body) if body else None
        return start["status"], resp_headers, parsed_cookies, data

    return asyncio.run(invoke())


class AuthLifecycleTests(DatabaseCase):
    def setUp(self) -> None:
        super().setUp()
        reset_rate_limits()
        self.env = patch.dict(
            "os.environ",
            {
                "JWT_SECRET": "test-jwt-secret-key-at-least-32-characters",
                "AUTH_COOKIE_SECURE": "0",
                "AUTH_COOKIE_SAMESITE": "lax",
            },
        )
        self.env.start()
        app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        self.addCleanup(self.env.stop)
        self.addCleanup(reset_rate_limits)

    def _register_and_login(self, email: str, password: str, name: str = "Alice"):
        status, _, _, user_data = _asgi_request(
            "POST",
            "/api/auth/register",
            payload={"name": name, "email": email, "password": password},
        )
        self.assertEqual(status, 201)
        login_status, _, cookies, login_data = _asgi_request(
            "POST",
            "/api/auth/login",
            payload={"email": email, "password": password},
        )
        self.assertEqual(login_status, 200)
        return user_data, login_data, cookies

    def test_register_creates_reminder_settings_and_rejects_duplicate_email(self) -> None:
        email = f"reg-{self.user.id.hex}@example.com"
        status, _, _, body = _asgi_request(
            "POST",
            "/api/auth/register",
            payload={"name": "  New User  ", "email": email.upper(), "password": "Password!123"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(body["email"], email)
        self.assertEqual(body["name"], "New User")

        user = self.db.scalar(select(User).where(User.email == email))
        self.assertIsNotNone(user)
        self.assertIsNotNone(self.db.get(ReminderSetting, user.id))

        dup_status, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/register",
            payload={"name": "Another", "email": email, "password": "Password!123"},
        )
        self.assertEqual(dup_status, 409)

    def test_login_invalid_credentials_and_me_endpoint(self) -> None:
        email = f"login-{self.user.id.hex}@example.com"
        _, login_data, cookies = self._register_and_login(email, "Password!123")
        self.assertIn("refresh_token", cookies)

        bad_status, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/login",
            payload={"email": email, "password": "WrongPassword!1"},
        )
        self.assertEqual(bad_status, 401)

        me_status, _, _, me_body = _asgi_request(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {login_data['access_token']}"},
        )
        self.assertEqual(me_status, 200)
        self.assertEqual(me_body["email"], email)

        unauth_status, _, _, _ = _asgi_request("GET", "/api/auth/me")
        self.assertEqual(unauth_status, 401)

    def test_refresh_rotation_and_replay_attack_revokes_entire_session(self) -> None:
        email = f"rot-{self.user.id.hex}@example.com"
        _, login_data, cookies1 = self._register_and_login(email, "Password!123")
        old_refresh = cookies1["refresh_token"]

        ref_status, _, cookies2, ref_data = _asgi_request(
            "POST",
            "/api/auth/refresh",
            cookies={"refresh_token": old_refresh},
        )
        self.assertEqual(ref_status, 200)
        new_refresh = cookies2["refresh_token"]
        self.assertNotEqual(new_refresh, old_refresh)
        self.assertTrue(ref_data["access_token"])

        # Replay of already-used refresh token must fail AND revoke the session
        replay_status, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/refresh",
            cookies={"refresh_token": old_refresh},
        )
        self.assertEqual(replay_status, 401)

        # Even the previously valid rotated refresh token and access token are now revoked
        after_replay_refresh, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/refresh",
            cookies={"refresh_token": new_refresh},
        )
        self.assertEqual(after_replay_refresh, 401)

        me_after_replay, _, _, _ = _asgi_request(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {ref_data['access_token']}"},
        )
        self.assertEqual(me_after_replay, 401)

    def test_logout_revokes_session_and_rejects_access_and_refresh(self) -> None:
        email = f"logout-{self.user.id.hex}@example.com"
        _, login_data, cookies = self._register_and_login(email, "Password!123")

        out_status, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/logout",
            cookies={"refresh_token": cookies["refresh_token"]},
        )
        self.assertEqual(out_status, 204)

        me_status, _, _, _ = _asgi_request(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {login_data['access_token']}"},
        )
        self.assertEqual(me_status, 401)

        refresh_status, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/refresh",
            cookies={"refresh_token": cookies["refresh_token"]},
        )
        self.assertEqual(refresh_status, 401)

    def test_update_profile_and_change_password_revokes_other_sessions_only(self) -> None:
        email = f"profile-{self.user.id.hex}@example.com"
        _, session1_data, cookies1 = self._register_and_login(email, "InitialPass!1", name="Old Name")
        # Sign in on a second device
        s2_status, _, cookies2, session2_data = _asgi_request(
            "POST",
            "/api/auth/login",
            payload={"email": email, "password": "InitialPass!1"},
        )
        self.assertEqual(s2_status, 200)

        # Update display name
        patch_status, _, _, updated_user = _asgi_request(
            "PATCH",
            "/api/auth/me",
            payload={"name": "  Updated Name  "},
            headers={"Authorization": f"Bearer {session1_data['access_token']}"},
        )
        self.assertEqual(patch_status, 200)
        self.assertEqual(updated_user["name"], "Updated Name")

        # Reject wrong current password
        wrong_pw, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/change-password",
            payload={"current_password": "NotThePassword!", "new_password": "BrandNewPass!2"},
            headers={"Authorization": f"Bearer {session1_data['access_token']}"},
        )
        self.assertEqual(wrong_pw, 400)

        # Reject identical new password
        same_pw, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/change-password",
            payload={"current_password": "InitialPass!1", "new_password": "InitialPass!1"},
            headers={"Authorization": f"Bearer {session1_data['access_token']}"},
        )
        self.assertEqual(same_pw, 422)

        # Change password from session 1
        ok_pw, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/change-password",
            payload={"current_password": "InitialPass!1", "new_password": "BrandNewPass!2"},
            headers={"Authorization": f"Bearer {session1_data['access_token']}"},
        )
        self.assertEqual(ok_pw, 204)

        # Verify DB password updated
        user = self.db.scalar(select(User).where(User.email == email))
        self.db.refresh(user)
        self.assertTrue(verify_password("BrandNewPass!2", user.password_hash))

        # Session 1 (caller) stays valid; Session 2 (other device) is revoked
        s1_me, _, _, _ = _asgi_request(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {session1_data['access_token']}"},
        )
        self.assertEqual(s1_me, 200)

        s2_me, _, _, _ = _asgi_request(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {session2_data['access_token']}"},
        )
        self.assertEqual(s2_me, 401)

        s2_refresh, _, _, _ = _asgi_request(
            "POST",
            "/api/auth/refresh",
            cookies={"refresh_token": cookies2["refresh_token"]},
        )
        self.assertEqual(s2_refresh, 401)
