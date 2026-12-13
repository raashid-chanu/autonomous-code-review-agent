from collections import OrderedDict, deque
from datetime import datetime, timezone
import json
import math
import os
import time
from typing import Any
import httpx

from app.agent.diff_utils import derive_rule_id

_DELIVERY_TTL_SECONDS = 3600
_MAX_DELIVERY_CACHE_SIZE = 1000
_MAX_HISTORY_ITEMS = 25
_MAX_FEEDBACK_ITEMS = 500
_HISTORY_REDIS_KEY = "code_review:history"
_FEEDBACK_REDIS_KEY = "code_review:feedback"

_seen_deliveries: OrderedDict[str, float] = OrderedDict()
_rate_buckets: dict[str, deque[float]] = {}
_review_history: deque[dict[str, Any]] = deque(maxlen=_MAX_HISTORY_ITEMS)
_finding_feedback: deque[dict[str, Any]] = deque(maxlen=_MAX_FEEDBACK_ITEMS)


def clear_delivery_cache() -> None:
    """Clear the in-memory webhook delivery deduplication cache."""
    _seen_deliveries.clear()


def clear_rate_limits() -> None:
    """Clear the in-memory sliding-window rate-limit buckets."""
    _rate_buckets.clear()


def clear_review_history() -> None:
    """Clear the in-memory review history feed."""
    _review_history.clear()


def clear_finding_feedback() -> None:
    """Clear the in-memory finding feedback store."""
    _finding_feedback.clear()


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


async def record_finding_feedback(entry: dict[str, Any]) -> dict[str, Any]:
    """Store developer feedback (accepted/dismissed) for a specific finding/rule."""
    record = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        **entry,
        "rule_id": derive_rule_id(
            str(entry.get("category", "bug")),
            str(entry.get("title", "finding")),
            entry.get("rule_id"),
        ),
    }
    _finding_feedback.appendleft(record)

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
                        ["LPUSH", _FEEDBACK_REDIS_KEY, serialized],
                        ["LTRIM", _FEEDBACK_REDIS_KEY, 0, _MAX_FEEDBACK_ITEMS - 1],
                    ],
                )
        except Exception:
            pass

    return record


async def _load_feedback_items() -> list[dict[str, Any]]:
    upstash = _upstash_config()
    if upstash:
        url, token = upstash
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    f"{url}/lrange/{_FEEDBACK_REDIS_KEY}/0/{_MAX_FEEDBACK_ITEMS - 1}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if resp.status_code == 200:
                    raw_items = resp.json().get("result") or []
                    return [json.loads(item) for item in raw_items]
        except Exception:
            pass

    return list(_finding_feedback)


async def get_calibration_metrics() -> dict[str, Any]:
    """Compute dismissal rates by severity and clustered by rule_id for calibration."""
    items = await _load_feedback_items()
    severities = ("critical", "high", "medium", "low")
    by_severity: dict[str, dict[str, Any]] = {
        sev: {"total": 0, "accepted": 0, "dismissed": 0, "dismissal_rate": 0.0}
        for sev in severities
    }
    rule_clusters: dict[str, dict[str, Any]] = {}

    accepted_total = 0
    dismissed_total = 0

    for item in items:
        sev = str(item.get("severity", "medium")).lower()
        if sev not in by_severity:
            sev = "medium"
        status = str(item.get("status", "accepted")).lower()
        is_dismissed = status == "dismissed"

        by_severity[sev]["total"] += 1
        if is_dismissed:
            by_severity[sev]["dismissed"] += 1
            dismissed_total += 1
        else:
            by_severity[sev]["accepted"] += 1
            accepted_total += 1

        rule_id = derive_rule_id(
            str(item.get("category", "bug")),
            str(item.get("title", "finding")),
            item.get("rule_id"),
        )
        cluster = rule_clusters.setdefault(
            rule_id,
            {
                "rule_id": rule_id,
                "category": str(item.get("category", "bug")),
                "total": 0,
                "accepted": 0,
                "dismissed": 0,
                "dismissal_rate": 0.0,
                "top_reasons": {},
                "needs_context_flag": False,
            },
        )
        cluster["total"] += 1
        if is_dismissed:
            cluster["dismissed"] += 1
            reason = str(item.get("reason") or "unspecified")
            cluster["top_reasons"][reason] = cluster["top_reasons"].get(reason, 0) + 1
        else:
            cluster["accepted"] += 1

    for stats in by_severity.values():
        if stats["total"] > 0:
            stats["dismissal_rate"] = round(stats["dismissed"] / stats["total"], 4)

    clustered_list: list[dict[str, Any]] = []
    for cluster in rule_clusters.values():
        total_r = cluster["total"]
        dismissed_r = cluster["dismissed"]
        rate = round(dismissed_r / total_r, 4) if total_r else 0.0
        cluster["dismissal_rate"] = rate
        cluster["needs_context_flag"] = dismissed_r >= 2 and rate >= 0.5
        clustered_list.append(cluster)

    clustered_list.sort(
        key=lambda c: (c["dismissed"], c["dismissal_rate"], c["total"]),
        reverse=True,
    )

    med_low_total = by_severity["medium"]["total"] + by_severity["low"]["total"]
    med_low_dismissed = by_severity["medium"]["dismissed"] + by_severity["low"]["dismissed"]
    med_low_rate = round(med_low_dismissed / med_low_total, 4) if med_low_total else 0.0

    total_feedback = accepted_total + dismissed_total
    overall_rate = round(dismissed_total / total_feedback, 4) if total_feedback else 0.0

    return {
        "total_feedback": total_feedback,
        "accepted_count": accepted_total,
        "dismissed_count": dismissed_total,
        "overall_dismissal_rate": overall_rate,
        "medium_low_total": med_low_total,
        "medium_low_dismissed": med_low_dismissed,
        "medium_low_dismissal_rate": med_low_rate,
        "by_severity": by_severity,
        "clustered_rules": clustered_list[:15],
    }
