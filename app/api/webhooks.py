from collections import OrderedDict
import hashlib
import hmac
import logging
import os
import time
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from app.agent.graph import review_graph
from app.agent.schemas import CodeReviewReport
from app.mcp_server.github_mcp import post_pr_comment

logger = logging.getLogger("uvicorn.error")
router = APIRouter(prefix="/api/v1/webhooks", tags=["Webhooks"])

_DELIVERY_TTL_SECONDS = 3600
_MAX_DELIVERY_CACHE_SIZE = 1000
_seen_deliveries: OrderedDict[str, float] = OrderedDict()


def clear_delivery_cache() -> None:
    """Clear the in-memory webhook delivery deduplication cache."""
    _seen_deliveries.clear()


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


def format_review_comment(report: CodeReviewReport) -> str:
    """Format a validated CodeReviewReport into GitHub-flavored Markdown."""
    lines = [
        "## Autonomous Code Review",
        "",
        f"**Risk Level:** `{report.risk_level.upper()}`",
        "",
        "### Summary",
        report.summary,
        "",
        "### Findings",
    ]

    if not report.findings:
        lines.extend(["", "No actionable issues found."])
        return "\n".join(lines)

    for index, finding in enumerate(report.findings, start=1):
        lines.extend(
            [
                "",
                f"#### {index}. [{finding.severity.upper()}] {finding.title}",
                f"- **Category:** `{finding.category}`",
                f"- **File:** `{finding.file_path}`",
                f"- **Explanation:** {finding.explanation}",
                f"- **Suggested Fix:** {finding.suggested_fix}",
            ]
        )

    return "\n".join(lines)


def verify_github_signature(payload_body: bytes, signature_header: str | None, secret: str) -> bool:
    """Verify GitHub HMAC-SHA256 webhook signature in constant time."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        payload_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)


async def _run_background_review(owner: str, repo: str, pr_number: int) -> None:
    logger.info(f"[Webhook] Starting review for {owner}/{repo} PR #{pr_number}")
    result = await review_graph.ainvoke(
        {
            "owner": owner,
            "repo": repo,
            "pr_number": pr_number,
            "raw_diff": "",
            "review_report": None,
            "error": None,
        }
    )
    if result.get("error") or not result.get("review_report"):
        logger.error(
            f"[Webhook] Review failed for {owner}/{repo}#{pr_number}: "
            f"{result.get('error') or 'Empty review report'}"
        )
        return

    report = result["review_report"]
    logger.info(
        f"[Webhook] Completed {owner}/{repo}#{pr_number} | "
        f"risk={report.risk_level} | findings={len(report.findings)}"
    )
    comment_body = format_review_comment(report)
    comment_result = await post_pr_comment(owner, repo, pr_number, comment_body)
    logger.info(f"[Webhook] Comment write-back for {owner}/{repo}#{pr_number}: {comment_result}")


@router.post("/github")
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: str | None = Header(default=None),
    x_github_delivery: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
) -> dict[str, str]:
    """Receive signed GitHub Pull Request webhooks and queue reviews."""
    body = await request.body()
    secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")

    if not secret or secret == "your_webhook_secret_here":
        raise HTTPException(status_code=500, detail="GITHUB_WEBHOOK_SECRET is not configured.")

    if not verify_github_signature(body, x_hub_signature_256, secret):
        raise HTTPException(status_code=401, detail="Invalid GitHub webhook signature.")

    if x_github_event != "pull_request":
        return {"status": "ignored", "reason": f"Unsupported event: {x_github_event}"}

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object.")

    action = payload.get("action")
    if action not in {"opened", "synchronize", "reopened"}:
        return {"status": "ignored", "reason": f"Ignored PR action: {action}"}

    try:
        repo_info = payload["repository"]
        owner = repo_info["owner"]["login"]
        repo = repo_info["name"]
        pr_number = int(payload["pull_request"]["number"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Missing required pull_request metadata.") from exc

    if not register_delivery_if_new(x_github_delivery):
        logger.info(f"[Webhook] Ignoring duplicate delivery {x_github_delivery}")
        return {"status": "duplicate", "delivery_id": x_github_delivery or ""}

    background_tasks.add_task(_run_background_review, owner, repo, pr_number)
    return {"status": "queued", "pr": f"{owner}/{repo}#{pr_number}"}
