"""OpenMinion @tool definitions for repeatable repository and issue triage.

Tools are intentionally separated into:
- Idempotent read-only inspection tools (`scan_repo_health`, `load_issue_backlog`)
- Side-effecting write tool (`write_triage_artifact`, marked `dangerous=True`)
  so OpenMinion's approval and security policy layer is exercised on real runs.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from openminion import tool
from pydantic import ValidationError

from sentineltriage.models import TriageReport


SECURITY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("hardcoded_secret", re.compile(r"(?i)(api[_-]?key|secret[_-]?key|password)\s*=\s*['\"][^'\"]{8,}['\"]")),
    ("shell_true", re.compile(r"subprocess\.(run|Popen|call)\([^)]*shell\s*=\s*True")),
    ("eval_exec", re.compile(r"\b(eval|exec)\s*\(")),
    ("unsafe_yaml_load", re.compile(r"yaml\.load\s*\([^)]*\)")),
    ("sql_string_concat", re.compile(r"(?i)(SELECT|DELETE|UPDATE)\s+.+\+\s*\w+")),
]

HYGIENE_FILES = ("README.md", "LICENSE", "SECURITY.md", ".gitignore")
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}
TEXT_SUFFIXES = {".py", ".js", ".ts", ".tsx", ".go", ".rs", ".yml", ".yaml", ".json", ".toml", ".sh"}


def _scan_repo_health_impl(repo_path: str) -> dict[str, Any]:
    root = Path(repo_path).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        return {"ok": False, "error": f"Repository path does not exist: {root}"}

    ecosystems: list[str] = []
    if (root / "pyproject.toml").exists() or (root / "requirements.txt").exists():
        ecosystems.append("python")
    if (root / "package.json").exists():
        ecosystems.append("node")
    if (root / "Cargo.toml").exists():
        ecosystems.append("rust")
    if (root / "go.mod").exists():
        ecosystems.append("go")

    missing_hygiene = [name for name in HYGIENE_FILES if not (root / name).exists()]
    has_ci = (root / ".github" / "workflows").exists()
    if not has_ci:
        missing_hygiene.append(".github/workflows")

    hotspots: list[str] = []
    todo_count = 0
    files_scanned = 0

    for path in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        if path.stat().st_size > 256_000:
            continue
        files_scanned += 1
        rel = path.relative_to(root).as_posix()
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        for line_no, line in enumerate(content.splitlines(), start=1):
            if "TODO" in line or "FIXME" in line:
                todo_count += 1
            for label, regex in SECURITY_PATTERNS:
                if regex.search(line):
                    if label == "unsafe_yaml_load" and "SafeLoader" in line:
                        continue
                    hotspots.append(f"{rel}:{line_no} [{label}]")
                    if len(hotspots) >= 25:
                        break

    score = 100
    score -= min(40, len(hotspots) * 12)
    score -= min(25, len(missing_hygiene) * 5)
    score -= min(10, todo_count // 5)
    score = max(0, score)

    return {
        "ok": True,
        "repo_name": root.name,
        "repo_path": str(root),
        "ecosystems": ecosystems,
        "total_files_scanned": files_scanned,
        "todo_fixme_count": todo_count,
        "security_hotspots": hotspots,
        "missing_hygiene_files": missing_hygiene,
        "readiness_score": score,
    }


def _load_issue_backlog_impl(backlog_path: str) -> dict[str, Any]:
    path = Path(backlog_path).expanduser().resolve()
    if not path.exists() or not path.is_file():
        return {"ok": False, "error": f"Issue backlog file not found: {path}"}

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"Invalid JSON in backlog: {exc}"}

    issues = raw.get("issues", raw) if isinstance(raw, dict) else raw
    if not isinstance(issues, list):
        return {"ok": False, "error": "Backlog JSON must be a list or contain an 'issues' list"}

    normalized: list[dict[str, Any]] = []
    seen_titles: dict[str, str] = {}
    for idx, item in enumerate(issues, start=1):
        if not isinstance(item, dict):
            continue
        issue_id = str(item.get("id") or f"#{idx}")
        title = str(item.get("title") or "").strip()
        body = str(item.get("body") or "").strip()
        labels = [str(x).lower() for x in item.get("labels", []) if isinstance(x, str)]
        combined = f"{title} {body} {' '.join(labels)}".lower()

        if any(k in combined for k in ("rce", "injection", "bypass", "cve", "token leak", "ssrf", "auth bypass")):
            suggested_severity = "P0-critical"
            suggested_category = "security"
        elif any(k in combined for k in ("crash", "data loss", "deadlock", "500", "regression", "panic")):
            suggested_severity = "P1-high"
            suggested_category = "bug"
        elif any(k in combined for k in ("slow", "latency", "memory leak", "timeout", "oom")):
            suggested_severity = "P1-high"
            suggested_category = "performance"
        elif any(k in combined for k in ("doc", "readme", "typo", "example")):
            suggested_severity = "P3-low"
            suggested_category = "docs"
        else:
            suggested_severity = "P2-medium"
            suggested_category = "feature"

        fingerprint = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
        dup_of = seen_titles.get(fingerprint)
        if not dup_of and fingerprint:
            seen_titles[fingerprint] = issue_id

        normalized.append(
            {
                "issue_id": issue_id,
                "title": title,
                "body_excerpt": body[:280],
                "labels": labels,
                "author": item.get("author", "unknown"),
                "suggested_severity": suggested_severity,
                "suggested_category": suggested_category,
                "possible_duplicate_of": dup_of,
            }
        )

    return {
        "ok": True,
        "backlog_path": str(path),
        "issue_count": len(normalized),
        "issues": normalized,
    }


def _write_triage_artifact_impl(
    output_dir: str,
    markdown_report: str,
    summary_json: str,
) -> dict[str, Any]:
    out = Path(output_dir).expanduser().resolve()
    md_path = out / "triage_report.md"
    json_path = out / "triage_report.json"

    try:
        parsed = json.loads(summary_json)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "error": f"summary_json is not valid JSON: {exc}. Retry with a valid TriageReport JSON string.",
        }
    if not isinstance(parsed, dict):
        return {
            "ok": False,
            "error": "summary_json must be a JSON object matching TriageReport.",
        }
    if not parsed.get("report_artifact_path"):
        parsed["report_artifact_path"] = str(md_path)
    try:
        validated = TriageReport.model_validate(parsed)
    except ValidationError as exc:
        return {
            "ok": False,
            "error": (
                "summary_json failed TriageReport Pydantic validation. Fix these fields and call "
                f"write_triage_artifact again: {exc}"
            ),
        }

    out.mkdir(parents=True, exist_ok=True)
    md_path.write_text(markdown_report, encoding="utf-8")
    json_path.write_text(
        json.dumps(validated.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    return {
        "ok": True,
        "markdown_path": str(md_path),
        "json_path": str(json_path),
        "bytes_written": md_path.stat().st_size + json_path.stat().st_size,
    }


@tool(
    name="scan_repo_health",
    description="Scan a local repository directory for ecosystems, hygiene files, TODO/FIXME count, and static security hotspots.",
    idempotent=True,
    tags=("triage", "readonly", "repo"),
)
def scan_repo_health(repo_path: str) -> str:
    """Return JSON summary of repository release-readiness signals."""
    return json.dumps(_scan_repo_health_impl(repo_path), ensure_ascii=False)


@tool(
    name="load_issue_backlog",
    description="Load and pre-classify a JSON issue backlog file, flagging severity hints, categories, and duplicate candidates.",
    idempotent=True,
    tags=("triage", "readonly", "issues"),
)
def load_issue_backlog(backlog_path: str) -> str:
    """Return normalized JSON issue queue with heuristic severity and duplicate hints."""
    return json.dumps(_load_issue_backlog_impl(backlog_path), ensure_ascii=False)


@tool(
    name="write_triage_artifact",
    description=(
        "Persist triage_report.md and Pydantic-validated TriageReport triage_report.json to output_dir. "
        "summary_json MUST be a JSON string matching TriageReport "
        "(workflow_version, repo_health, triaged_issues, release_blocker_count, release_recommendation, executive_summary, report_artifact_path)."
    ),
    dangerous=True,
    idempotent=False,
    tags=("triage", "write", "artifact"),
)
def write_triage_artifact(
    output_dir: str,
    markdown_report: str,
    summary_json: str,
) -> str:
    """Write triage_report.md and triage_report.json into output_dir."""
    return json.dumps(
        _write_triage_artifact_impl(output_dir, markdown_report, summary_json),
        ensure_ascii=False,
    )
