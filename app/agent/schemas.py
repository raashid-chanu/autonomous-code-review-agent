from typing import Literal
from pydantic import BaseModel, Field


class CodeFinding(BaseModel):
    file_path: str = Field(description="Path of the file containing the issue.")
    line_number: int | None = Field(
        default=None,
        description="1-based line number in the new file where the issue occurs, if identifiable from the diff.",
    )
    rule_id: str | None = Field(
        default=None,
        description="Short canonical rule slug (e.g., security.sql_injection).",
    )
    severity: Literal["critical", "high", "medium", "low"] = Field(
        description="Severity level of the finding."
    )
    category: Literal["bug", "security", "ml_data_leakage", "performance", "style"] = Field(
        description="Category of the issue."
    )
    title: str = Field(description="Short, clear title of the issue.")
    explanation: str = Field(description="Why this is a problem in production.")
    suggested_fix: str = Field(description="Concrete code or design fix.")
    code_snippet: str | None = Field(
        default=None,
        description="Relevant diff snippet around the finding.",
    )


class CodeReviewReport(BaseModel):
    summary: str = Field(description="2-3 sentence overall assessment of the PR.")
    risk_level: Literal["low", "medium", "high"] = Field(
        description="Overall merge risk level."
    )
    findings: list[CodeFinding] = Field(
        default_factory=list,
        description="List of specific actionable findings. Empty if code is clean.",
    )
