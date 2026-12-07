from typing import Literal
from pydantic import BaseModel, Field


class CodeFinding(BaseModel):
    file_path: str = Field(description="Path of the file containing the issue.")
    severity: Literal["critical", "high", "medium", "low"] = Field(
        description="Severity level of the finding."
    )
    category: Literal["bug", "security", "ml_data_leakage", "performance", "style"] = Field(
        description="Category of the issue."
    )
    title: str = Field(description="Short, clear title of the issue.")
    explanation: str = Field(description="Why this is a problem in production.")
    suggested_fix: str = Field(description="Concrete code or design fix.")


class CodeReviewReport(BaseModel):
    summary: str = Field(description="2-3 sentence overall assessment of the PR.")
    risk_level: Literal["low", "medium", "high"] = Field(
        description="Overall merge risk level."
    )
    findings: list[CodeFinding] = Field(
        default_factory=list,
        description="List of specific actionable findings. Empty if code is clean.",
    )
