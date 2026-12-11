"""Structured Pydantic schemas and domain models for SentinelTriage."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


Severity = Literal["P0-critical", "P1-high", "P2-medium", "P3-low"]
Category = Literal["security", "bug", "performance", "feature", "docs", "maintenance"]


class TriagedIssue(BaseModel):
    """One classified issue with deterministic rationale and next action."""

    issue_id: str = Field(..., description="Issue identifier such as #101")
    title: str = Field(..., description="Short issue title")
    severity: Severity = Field(..., description="Assigned priority level")
    category: Category = Field(..., description="Primary engineering category")
    owner_hint: str = Field(..., description="Recommended team or component owner")
    duplicate_of: str | None = Field(
        default=None, description="Existing issue_id if detected as a duplicate"
    )
    rationale: str = Field(..., description="Evidence-based explanation")
    recommended_action: str = Field(..., description="Concrete next step")


class RepoHealthSummary(BaseModel):
    """Snapshot of repository release readiness signals."""

    repo_name: str
    ecosystems: list[str] = Field(default_factory=list)
    total_files_scanned: int = 0
    security_hotspots: list[str] = Field(default_factory=list)
    missing_hygiene_files: list[str] = Field(default_factory=list)
    readiness_score: int = Field(ge=0, le=100)


class TriageReport(BaseModel):
    """Canonical structured output returned by the SentinelTriage OpenMinion Agent."""

    workflow_version: str = "sentineltriage.v1"
    repo_health: RepoHealthSummary
    triaged_issues: list[TriagedIssue] = Field(default_factory=list)
    release_blocker_count: int = Field(ge=0)
    release_recommendation: Literal["GO", "CONDITIONAL_GO", "NO_GO"]
    executive_summary: str
    report_artifact_path: str | None = None
