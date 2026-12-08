import time
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from app.agent.graph import review_graph
from app.agent.schemas import CodeReviewReport

router = APIRouter(prefix="/api/v1/reviews", tags=["Reviews"])


class ReviewRequest(BaseModel):
    owner: str = Field(..., examples=["fastapi"])
    repo: str = Field(..., examples=["fastapi"])
    pr_number: int = Field(..., ge=1, examples=[1])


class ReviewResponse(BaseModel):
    owner: str
    repo: str
    pr_number: int
    latency_ms: int
    report: CodeReviewReport


@router.post("/analyze", response_model=ReviewResponse)
async def analyze_pull_request(payload: ReviewRequest) -> ReviewResponse:
    """Trigger an on-demand AI code review for a GitHub Pull Request."""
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

    return ReviewResponse(
        owner=payload.owner,
        repo=payload.repo,
        pr_number=payload.pr_number,
        latency_ms=latency_ms,
        report=result["review_report"],
    )
