import time
from typing import Literal
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from app.agent.diff_utils import (
    compute_pipeline_action,
    derive_rule_id,
    prepare_diff_for_review,
)
from app.agent.graph import review_graph
from app.agent.schemas import CodeReviewReport
from app.api.store import (
    check_rate_limit,
    get_calibration_metrics,
    get_review_history,
    record_finding_feedback,
    record_review_history,
)

router = APIRouter(prefix="/api/v1/reviews", tags=["Reviews"])


class ReviewRequest(BaseModel):
    owner: str = Field(..., examples=["fastapi"])
    repo: str = Field(..., examples=["fastapi"])
    pr_number: int = Field(..., ge=1, examples=[1])


class DiffStats(BaseModel):
    files_changed: int = 0
    additions: int = 0
    deletions: int = 0
    renamed_files: int = 0
    skipped_generated_files: int = 0
    truncated: bool = False


class ReviewResponse(BaseModel):
    owner: str
    repo: str
    pr_number: int
    latency_ms: int
    pipeline_action: Literal["block", "warn", "pass"] = "pass"
    report: CodeReviewReport
    diff_stats: DiffStats | None = None


class FindingFeedbackRequest(BaseModel):
    owner: str = Field(..., min_length=1)
    repo: str = Field(..., min_length=1)
    pr_number: int = Field(..., ge=1)
    severity: Literal["critical", "high", "medium", "low"]
    category: Literal["bug", "security", "ml_data_leakage", "performance", "style"]
    title: str = Field(..., min_length=1)
    rule_id: str | None = None
    status: Literal["accepted", "dismissed"]
    reason: Literal["needs_context", "false_positive", "intentional", "other"] | None = None


def _extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


@router.get("/history")
async def list_review_history(limit: int = Query(default=10, ge=1, le=25)) -> dict[str, list[dict]]:
    """Return recent PR code review summaries."""
    items = await get_review_history(limit=limit)
    return {"items": items}


@router.get("/metrics")
async def get_review_metrics() -> dict:
    """Return calibration and dismissal telemetry by severity and clustered by rule."""
    return await get_calibration_metrics()


@router.post("/feedback")
async def submit_finding_feedback(payload: FindingFeedbackRequest) -> dict:
    """Record whether a finding was accepted or dismissed for threshold calibration."""
    record = await record_finding_feedback(payload.model_dump())
    metrics = await get_calibration_metrics()
    return {"status": "recorded", "feedback": record, "metrics": metrics}


@router.post("/analyze", response_model=ReviewResponse)
async def analyze_pull_request(payload: ReviewRequest, request: Request) -> ReviewResponse:
    """Trigger an on-demand AI code review for a GitHub Pull Request."""
    client_ip = _extract_client_ip(request)
    allowed, retry_after = check_rate_limit(client_ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded. Try again in {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )

    start = time.perf_counter()
    result = await review_graph.ainvoke(
        {
            "owner": payload.owner,
            "repo": payload.repo,
            "pr_number": payload.pr_number,
            "raw_diff": "",
            "review_report": None,
            "error": None,
        }
    )
    latency_ms = int((time.perf_counter() - start) * 1000)

    if result.get("error") or not result.get("review_report"):
        raise HTTPException(
            status_code=502,
            detail=result.get("error") or "Agent failed to generate a review report.",
        )

    report: CodeReviewReport = result["review_report"]
    for finding in report.findings:
        finding.rule_id = derive_rule_id(finding.category, finding.title, finding.rule_id)
    pipeline_action = compute_pipeline_action(report)
    _, parsed_diff = prepare_diff_for_review(result.get("raw_diff", ""))
    diff_stats = DiffStats(
        files_changed=len(parsed_diff.files_changed),
        additions=parsed_diff.additions,
        deletions=parsed_diff.deletions,
        renamed_files=len(parsed_diff.renamed_files),
        skipped_generated_files=len(parsed_diff.skipped_generated_files),
        truncated=parsed_diff.truncated,
    )

    await record_review_history(
        {
            "owner": payload.owner,
            "repo": payload.repo,
            "pr_number": payload.pr_number,
            "latency_ms": latency_ms,
            "source": "api",
            "pipeline_action": pipeline_action,
            "risk_level": report.risk_level,
            "findings_count": len(report.findings),
            "summary": report.summary,
            "diff_stats": diff_stats.model_dump(),
            "report": report.model_dump(),
        }
    )

    return ReviewResponse(
        owner=payload.owner,
        repo=payload.repo,
        pr_number=payload.pr_number,
        latency_ms=latency_ms,
        pipeline_action=pipeline_action,
        report=report,
        diff_stats=diff_stats,
    )
