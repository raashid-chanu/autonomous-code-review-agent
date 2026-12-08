from collections import OrderedDict, deque
from datetime import datetime, timezone
import json
import math
import os
import time
from typing import Any
import httpx

_DELIVERY_TTL_SECONDS = 3600
_MAX_DELIVERY_CACHE_SIZE = 1000
_MAX_HISTORY_ITEMS = 25
_HISTORY_REDIS_KEY = "code_review:history"

_seen_deliveries: OrderedDict[str, float] = OrderedDict()
_rate_buckets: dict[str, deque[float]] = {}
_review_history: deque[dict[str, Any]] = deque(maxlen=_MAX_HISTORY_ITEMS)


def clear_delivery_cache() -> None:
    """Clear the in-memory webhook delivery deduplication cache."""
    _seen_deliveries.clear()


def clear_rate_limits() -> None:
    """Clear the in-memory sliding-window rate-limit buckets."""
    _rate_buckets.clear()


def clear_review_history() -> None:
    """Clear the in-memory review history feed."""
    _review_history.clear()


def register_delivery_if_new(delivery_id: str | None) -> bool:
    """Return True if delivery_id has not been processed within TTL, else False."""
    if not delivery_id:
        return True

    now = time.monotonic()
    expired = [
        key for key, seen_at in _seen_deliveries.items()
        if now - seen_at > _DELIVERY_TTL_SECONDS
    ]
    for key in expired:
        _seen_deliveries.pop(key, None)

    if delivery_id in _seen_deliveries:
        return False

    _seen_deliveries[delivery_id] = now
    while len(_seen_deliveries) > _MAX_DELIVERY_CACHE_SIZE:
        _seen_deliveries.popitem(last=False)
    return True


def check_rate_limit(
    client_id: str,
    limit: int | None = None,
    window_seconds: int = 60,
) -> tuple[bool, int]:
    """Sliding-window rate limiter returning (allowed, retry_after_seconds)."""
    if limit is None:
        raw_limit = os.getenv("ANALYZE_RATE_LIMIT_PER_MIN", "15")
        try:
            limit = max(1, int(raw_limit))
        except ValueError:
            limit = 15

    now = time.monotonic()
    bucket = _rate_buckets.setdefault(client_id, deque())
    cutoff = now - window_seconds
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()

    if len(bucket) >= limit:
        retry_after = max(1, math.ceil(window_seconds - (now - bucket[0])))
        return False, retry_after

    bucket.append(now)
    return True, 0


def _upstash_config() -> tuple[str, str] | None:
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if url and token:
        return url, token
    return None


async def record_review_history(entry: dict[str, Any]) -> dict[str, Any]:
    """Store a completed PR review summary in memory and optional Upstash Redis."""
    record = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        **entry,
    }
    _review_history.appendleft(record)

    upstash = _upstash_config()
    if upstash:
        url, token = upstash
        serialized = json.dumps(record)
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(
                    f"{url}/pipeline",
                    headers={"Authorization": f"Bearer {token}"},
                    json=[
                        ["LPUSH", _HISTORY_REDIS_KEY, serialized],
                        ["LTRIM", _HISTORY_REDIS_KEY, 0, _MAX_HISTORY_ITEMS - 1],
                    ],
                )
        except Exception:
            pass

    return record


async def get_review_history(limit: int = 10) -> list[dict[str, Any]]:
    """Return recent PR review records from optional Upstash Redis or memory."""
    capped = max(1, min(limit, _MAX_HISTORY_ITEMS))
    upstash = _upstash_config()
    if upstash:
        url, token = upstash
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    f"{url}/lrange/{_HISTORY_REDIS_KEY}/0/{capped - 1}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if resp.status_code == 200:
                    raw_items = resp.json().get("result") or []
                    return [json.loads(item) for item in raw_items]
        except Exception:
            pass

    return list(_review_history)[:capped]
