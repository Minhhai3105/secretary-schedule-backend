"""Concurrent multi-user load test against a running Secretary Schedule API.

Simulates N concurrent users (default: 10) registering, signing in, creating
schedules, checking conflicts, listing schedules, exporting .ics, updating
schedules with optimistic locking, and signing out.

Usage:
    ./.venv/bin/python -m scripts.load_test --base-url http://127.0.0.1:8000 --users 10
    ./.venv/bin/python -m scripts.load_test --embedded --users 10
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
import json
import os
import secrets
import socket
import statistics
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from uuid import uuid4


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[index]


def _request_json(
    opener,
    method: str,
    url: str,
    *,
    token: str | None = None,
    payload: dict | None = None,
    expect_json: bool = True,
    timeout: float = 15.0,
):
    headers = {}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = Request(url, data=data, headers=headers, method=method)
    started = time.perf_counter()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            body = json.loads(raw) if (expect_json and raw) else raw
            return resp.status, elapsed_ms, body
    except HTTPError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        exc.read()
        exc.close()
        return exc.code, elapsed_ms, None
    except URLError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return 0, elapsed_ms, str(exc.reason)


def _simulate_user(user_index: int, base_url: str, iterations: int) -> dict:
    jar = CookieJar()
    opener = build_opener(HTTPCookieProcessor(jar))
    latencies: list[float] = []
    errors: list[str] = []

    def record(step: str, expected: tuple[int, ...], status: int, ms: float):
        latencies.append(ms)
        if status not in expected:
            errors.append(f"user#{user_index} {step}: HTTP {status}")

    suffix = uuid4().hex[:12]
    email = f"loadtest-{user_index}-{suffix}@example.com"
    password = f"LoadTest!{suffix}"

    status, ms, _ = _request_json(
        opener,
        "POST",
        f"{base_url}/api/auth/register",
        payload={"name": f"Load User {user_index}", "email": email, "password": password},
    )
    record("register", (201,), status, ms)
    if status != 201:
        return {"latencies": latencies, "errors": errors}

    status, ms, login_body = _request_json(
        opener,
        "POST",
        f"{base_url}/api/auth/login",
        payload={"email": email, "password": password},
    )
    record("login", (200,), status, ms)
    if status != 200 or not isinstance(login_body, dict):
        return {"latencies": latencies, "errors": errors}

    token = login_body["access_token"]
    base_start = datetime.now(timezone.utc) + timedelta(days=2, hours=user_index)

    for idx in range(iterations):
        start_dt = base_start + timedelta(hours=idx * 2)
        end_dt = start_dt + timedelta(hours=1)

        status, ms, _ = _request_json(
            opener,
            "GET",
            f"{base_url}/api/schedules/conflicts?starts_at_utc={start_dt.isoformat().replace('+00:00', 'Z')}&ends_at_utc={end_dt.isoformat().replace('+00:00', 'Z')}",
            token=token,
        )
        record("conflicts", (200,), status, ms)

        status, ms, created = _request_json(
            opener,
            "POST",
            f"{base_url}/api/schedules",
            token=token,
            payload={
                "title": f"Load Meeting {user_index}-{idx}",
                "starts_at_utc": start_dt.isoformat(),
                "ends_at_utc": end_dt.isoformat(),
                "meeting_mode": "online",
                "related_person": "Me",
            },
        )
        record("create_schedule", (201,), status, ms)
        if status == 201 and isinstance(created, dict):
            sched_id = created["id"]
            status, ms, _ = _request_json(
                opener,
                "PATCH",
                f"{base_url}/api/schedules/{sched_id}",
                token=token,
                payload={"version": created["version"], "title": f"Updated Meeting {user_index}-{idx}"},
            )
            record("update_schedule", (200,), status, ms)

            status, ms, _ = _request_json(
                opener,
                "GET",
                f"{base_url}/api/schedules/{sched_id}/ics",
                token=token,
                expect_json=False,
            )
            record("export_ics", (200,), status, ms)

        day_str = start_dt.date().isoformat()
        status, ms, _ = _request_json(
            opener,
            "GET",
            f"{base_url}/api/schedules?from={day_str}&to={day_str}",
            token=token,
        )
        record("list_schedules", (200,), status, ms)

    status, ms, _ = _request_json(
        opener,
        "POST",
        f"{base_url}/api/auth/logout",
        expect_json=False,
    )
    record("logout", (204,), status, ms)
    return {"latencies": latencies, "errors": errors}


def _run_load(base_url: str, users: int, iterations: int) -> int:
    started = time.perf_counter()
    all_latencies: list[float] = []
    all_errors: list[str] = []

    with ThreadPoolExecutor(max_workers=users) as pool:
        futures = [
            pool.submit(_simulate_user, i + 1, base_url.rstrip("/"), iterations)
            for i in range(users)
        ]
        for future in as_completed(futures):
            result = future.result()
            all_latencies.extend(result["latencies"])
            all_errors.extend(result["errors"])

    total_seconds = time.perf_counter() - started
    total_requests = len(all_latencies)
    rps = total_requests / total_seconds if total_seconds > 0 else 0.0

    summary = {
        "concurrent_users": users,
        "iterations_per_user": iterations,
        "total_requests": total_requests,
        "failed_requests": len(all_errors),
        "success_rate_pct": round(
            ((total_requests - len(all_errors)) / total_requests) * 100.0, 2
        )
        if total_requests
        else 0.0,
        "elapsed_seconds": round(total_seconds, 2),
        "requests_per_second": round(rps, 2),
        "latency_ms": {
            "min": round(min(all_latencies), 1) if all_latencies else 0.0,
            "p50": round(statistics.median(all_latencies), 1) if all_latencies else 0.0,
            "p95": round(_percentile(all_latencies, 95), 1),
            "max": round(max(all_latencies), 1) if all_latencies else 0.0,
        },
    }
    print(json.dumps(summary, indent=2))
    if all_errors:
        print("Errors (up to 10):", all_errors[:10])
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--users", type=int, default=10)
    parser.add_argument("--iterations", type=int, default=2)
    parser.add_argument(
        "--embedded",
        action="store_true",
        help="Boot a disposable PostgreSQL schema + local Uvicorn server automatically.",
    )
    args = parser.parse_args()

    if not args.embedded:
        return _run_load(args.base_url, args.users, args.iterations)

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    import uvicorn

    from app.db.session import normalize_database_url

    base_db_url = normalize_database_url(os.environ["DATABASE_URL"])
    admin = create_engine(base_db_url)
    schema = "load_test_" + uuid4().hex[:12]
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))

    os.environ["DATABASE_URL"] = (
        make_url(base_db_url)
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False)
    )
    os.environ["JWT_SECRET"] = secrets.token_hex(32)
    os.environ["AUTH_COOKIE_SECURE"] = "0"
    os.environ["RATE_LIMIT_ENABLED"] = "0"

    server = None
    thread = None
    try:
        command.upgrade(Config("alembic.ini"), "head")
        from app.db.session import engine
        from app.main import app

        port = _free_port()
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Embedded Uvicorn server failed to start")
            time.sleep(0.05)

        return _run_load(f"http://127.0.0.1:{port}", args.users, args.iterations)
    finally:
        if server is not None:
            server.should_exit = True
            if thread is not None:
                thread.join(timeout=10)
        if "engine" in locals():
            engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
