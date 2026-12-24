# backend/app/core/rate_limiter.py
"""
PURPOSE: Simple sliding-window in-memory rate limiter for FastAPI endpoints.
Data flow: FastAPI Depends() injection -> checks request count per client IP within window.
Extension: Replace with Redis-backed sliding window for multi-instance deployments.
"""
import time
import asyncio
import logging
from collections import defaultdict, deque
from fastapi import HTTPException, Request, status

logger = logging.getLogger("eve.core.rate_limiter")



def rate_limit(requests: int = 60, window_seconds: int = 60):
    """
    FastAPI dependency that limits requests per IP using a sliding-window algorithm.
    Usage:
        @router.post("/chat")
        async def chat(request: Request, _: None = Depends(rate_limit(requests=20, window_seconds=60))):
    """
    # A separate bucket per dependency prevents a login or health request
    # from consuming the chat/billing quota. Bound stale IP state.
    buckets = defaultdict(deque)
    lock = asyncio.Lock()
    next_cleanup = 0.0

    async def check(request: Request):
        nonlocal next_cleanup
        from app.config import settings
        if not settings.is_production and (settings.ENV in ("testing", "test") or settings.ENVIRONMENT in ("testing", "test")):
            return

        client_ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        cutoff = now - window_seconds

        async with lock:
            if now >= next_cleanup:
                for ip in list(buckets):
                    if not buckets[ip] or buckets[ip][-1] <= cutoff:
                        del buckets[ip]
                next_cleanup = now + window_seconds
            bucket = buckets[client_ip]
            # Remove timestamps outside the sliding window
            while bucket and bucket[0] < cutoff:
                bucket.popleft()

            if len(bucket) >= requests:
                logger.warning(
                    f"Rate limit exceeded for {client_ip}: {len(bucket)} reqs in {window_seconds}s"
                )
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Rate limit exceeded. Max {requests} requests per {window_seconds} seconds.",
                    headers={"Retry-After": str(max(1, int(bucket[0] + window_seconds - now + 1)))}
                )

            bucket.append(now)

    return check
