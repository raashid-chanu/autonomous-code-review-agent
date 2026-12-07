from typing import Optional, TypedDict
from app.agent.schemas import CodeReviewReport


class ReviewState(TypedDict):
    owner: str
    repo: str
    pr_number: int
    raw_diff: str
    review_report: Optional[CodeReviewReport]
    error: Optional[str]
