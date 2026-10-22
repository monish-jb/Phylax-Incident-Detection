"""
backend/app/core/rate_limit.py
In-memory sliding window rate limiter for FastAPI endpoints.
Protects sensitive authentication, registration, and OTP endpoints from brute-force attacks.
"""

import time
from collections import defaultdict
from typing import Dict, List, Optional
from fastapi import Request, HTTPException, status


class RateLimiter:
    _storage: Dict[str, List[float]] = defaultdict(list)
    _enabled: bool = True

    def __init__(self, times: int = 5, seconds: int = 60, name: str = "default"):
        self.times = times
        self.seconds = seconds
        self.name = name

    def __call__(self, request: Request):
        if not RateLimiter._enabled:
            return

        # Derive client key using IP address
        forwarded = request.headers.get("X-Forwarded-For")
        client_ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "127.0.0.1")
        key = f"{self.name}:{client_ip}"

        now = time.time()
        # Clean timestamps older than the window
        timestamps = [t for t in RateLimiter._storage[key] if now - t < self.seconds]

        if len(timestamps) >= self.times:
            retry_after = int(self.seconds - (now - timestamps[0]))
            retry_after = max(1, retry_after)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Rate limit exceeded. Too many requests on {self.name}. Please wait {retry_after}s before retrying.",
                headers={"Retry-After": str(retry_after)}
            )

        timestamps.append(now)
        RateLimiter._storage[key] = timestamps

    @classmethod
    def clear_all(cls):
        """Clear rate limit buckets (useful for test isolation)."""
        cls._storage.clear()

    @classmethod
    def set_enabled(cls, enabled: bool):
        cls._enabled = enabled
