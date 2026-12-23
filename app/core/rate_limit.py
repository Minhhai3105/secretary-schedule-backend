"""Lightweight thread-safe in-memory sliding-window rate limiter."""

from collections import deque
from collections.abc import Callable
import math
from os import environ
import threading
import time

from fastapi import Depends, HTTPException, Request, status

from app.core.auth import get_current_user
from app.models.user import User

MAX_TRACKED_KEYS = 10_000


class SlidingWindowRateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check(
        self, bucket: str, key: str, limit: int, window_seconds: int
    ) -> tuple[bool, int]:
        if limit <= 0 or window_seconds <= 0:
            return True, 0

        now = self._clock()
        cutoff = now - window_seconds
        composite = f"{bucket}:{key}"

        with self._lock:
            if len(self._buckets) > MAX_TRACKED_KEYS:
                self._prune_stale(cutoff)

            timestamps = self._buckets.get(composite)
            if timestamps is None:
                timestamps = deque()
                self._buckets[composite] = timestamps

            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()

            if len(timestamps) >= limit:
                retry_after = max(1, math.ceil(timestamps[0] + window_seconds - now))
                return False, retry_after

            timestamps.append(now)
            return True, 0

    def _prune_stale(self, cutoff: float) -> None:
        stale_keys = [
            key
            for key, timestamps in self._buckets.items()
            if not timestamps or timestamps[-1] <= cutoff
        ]
        for key in stale_keys:
            del self._buckets[key]
        if len(self._buckets) > MAX_TRACKED_KEYS:
            self._buckets.clear()

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


def reset_rate_limits() -> None:
    rate_limiter.reset()


def rate_limit_enabled() -> bool:
    return environ.get("RATE_LIMIT_ENABLED", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )


def _configured_limit(env_var: str, default_limit: int) -> int:
    raw = environ.get(env_var)
    if raw is None or not raw.strip():
        return default_limit
    try:
        return int(raw.strip())
    except ValueError:
        return default_limit


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _enforce(bucket: str, key: str, env_var: str, default_limit: int, window_seconds: int) -> None:
    if not rate_limit_enabled():
        return
    limit = _configured_limit(env_var, default_limit)
    allowed, retry_after = rate_limiter.check(bucket, key, limit, window_seconds)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )


def limit_by_ip(
    bucket: str, env_var: str, default_limit: int, window_seconds: int = 60
) -> Callable[[Request], None]:
    def dependency(request: Request) -> None:
        _enforce(bucket, client_ip(request), env_var, default_limit, window_seconds)

    return dependency


def limit_by_user(
    bucket: str, env_var: str, default_limit: int, window_seconds: int = 60
) -> Callable[[User], None]:
    def dependency(user: User = Depends(get_current_user)) -> None:
        _enforce(bucket, str(user.id), env_var, default_limit, window_seconds)

    return dependency
