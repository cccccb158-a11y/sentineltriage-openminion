"""In-process OpenAI-compatible HTTP server for deterministic end-to-end OpenMinion runs.

Handles the full OpenMinion 0.1.26 internal brain loop:
- Internal freshness-routing classifier calls (returns valid local_only JSON)
- Multi-step tool-calling turns:
  `scan_repo_health` -> `load_issue_backlog` -> `handoff_security_reviewer` -> `write_triage_artifact`
- Unwrapping OpenMinion's `{"status": "success", "outputs": {"data": "..."}}` tool envelopes
- Isolated `security_reviewer` subagent synthesis derived dynamically from passed findings
- Internal `ClosureJudgment` verification calls (`satisfied: true, next_action: "close"`)
- Final Pydantic-validated `TriageReport` JSON reply and session-resume follow-up turns
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def _extract_paths(text: str) -> tuple[str, str, str]:
    repo_m = re.search(r"repo_path=([^\s\n\"'\\]+)", text)
    backlog_m = re.search(r"backlog_path=([^\s\n\"'\\]+)", text)
    out_m = re.search(r"output_dir=([^\s\n\"'\\]+)", text)
    return (
        repo_m.group(1) if repo_m else ".",
        backlog_m.group(1) if backlog_m else "examples/sample_issues.json",
        out_m.group(1) if out_m else "artifacts",
    )


def _extract_tool_results(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Parse tool results from OpenMinion's wrapped tool-envelope messages."""
    results: dict[str, dict[str, Any]] = {}
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        raw = msg.get("content", "")
        if not isinstance(raw, str):
            continue
        try:
            outer = json.loads(raw)
        except json.JSONDecodeError:
            continue
        inner: Any = outer
        if isinstance(outer, dict) and isinstance(outer.get("outputs"), dict):
            outputs = outer["outputs"]
            if "content" in outputs and isinstance(outputs.get("data"), dict) and "output" in outputs["data"]:
                results["handoff_security_reviewer"] = outputs
                continue
            data_val = outputs.get("data")
            if isinstance(data_val, str):
                try:
                    inner = json.loads(data_val)
                except json.JSONDecodeError:
                    inner = {"raw": data_val}
            elif isinstance(data_val, dict):
                inner = data_val
        if not isinstance(inner, dict):
            continue
        if "repo_name" in inner and "readiness_score" in inner:
            results["scan_repo_health"] = inner
        elif "backlog_path" in inner and "issues" in inner:
            results["load_issue_backlog"] = inner
        elif "markdown_path" in inner and "json_path" in inner:
            results["write_triage_artifact"] = inner
    return results


def _build_triage_payload(
    health: dict[str, Any],
    backlog: dict[str, Any],
    artifact_path: str | None,
) -> dict[str, Any]:
    triaged = []
    blockers = 0
    for issue in backlog.get("issues", []):
        sev = issue.get("suggested_severity", "P2-medium")
        cat = issue.get("suggested_category", "feature")
        if sev == "P0-critical":
            blockers += 1
        owner_map = {
            "security": "security-eng",
            "bug": "core-runtime",
            "performance": "perf-infra",
            "docs": "devrel-docs",
            "feature": "product-eng",
            "maintenance": "release-eng",
        }
        dup = issue.get("possible_duplicate_of")
        rationale = (
            f"Duplicate of {dup}; consolidate tracking."
            if dup
            else f"Classified as {sev} ({cat}) from issue signal and repository context."
        )
        action = (
            f"Close as duplicate of {dup} and link reporter."
            if dup
            else (
                "Block release until patched and regression test added."
                if sev == "P0-critical"
                else "Schedule into current milestone and assign owner."
            )
        )
        triaged.append(
            {
                "issue_id": issue["issue_id"],
                "title": issue["title"],
                "severity": sev,
                "category": cat,
                "owner_hint": owner_map.get(cat, "core-runtime"),
                "duplicate_of": dup,
                "rationale": rationale,
                "recommended_action": action,
            }
        )

    hotspots = health.get("security_hotspots", [])
    blockers += len(hotspots)
    if blockers > 0:
        rec = "NO_GO"
    elif health.get("readiness_score", 100) < 80:
        rec = "CONDITIONAL_GO"
    else:
        rec = "GO"

    return {
        "workflow_version": "sentineltriage.v1",
        "repo_health": {
            "repo_name": health.get("repo_name", "unknown"),
            "ecosystems": health.get("ecosystems", []),
            "total_files_scanned": health.get("total_files_scanned", 0),
            "security_hotspots": hotspots,
            "missing_hygiene_files": health.get("missing_hygiene_files", []),
            "readiness_score": health.get("readiness_score", 0),
        },
        "triaged_issues": triaged,
        "release_blocker_count": blockers,
        "release_recommendation": rec,
        "executive_summary": (
            f"Scanned {health.get('total_files_scanned', 0)} files in {health.get('repo_name', 'repo')} "
            f"(readiness {health.get('readiness_score', 0)}/100) and triaged {len(triaged)} issues; "
            f"identified {blockers} release blocker(s). Recommendation: {rec}."
        ),
        "report_artifact_path": artifact_path,
    }


def _render_markdown(report: dict[str, Any], security_brief: str = "") -> str:
    health = report["repo_health"]
    lines = [
        f"# SentinelTriage Report: `{health['repo_name']}`",
        "",
        f"- **Release Recommendation**: `{report['release_recommendation']}`",
        f"- **Readiness Score**: `{health['readiness_score']}/100`",
        f"- **Release Blockers**: `{report['release_blocker_count']}`",
        f"- **Ecosystems**: `{', '.join(health['ecosystems']) or 'none'}`",
        "",
        "## Security Hotspots",
    ]
    if health["security_hotspots"]:
        lines.extend(f"- `{h}`" for h in health["security_hotspots"])
    else:
        lines.append("- None detected")

    if security_brief:
        lines.extend(["", "## Security Subagent Brief", "", security_brief])

    lines.extend(
        [
            "",
            "## Triaged Issues",
            "",
            "| ID | Severity | Category | Owner | Duplicate | Title |",
            "|---|---|---|---|---|---|",
        ]
    )
    for item in report["triaged_issues"]:
        lines.append(
            f"| {item['issue_id']} | {item['severity']} | {item['category']} | {item['owner_hint']} | {item['duplicate_of'] or '-'} | {item['title']} |"
        )
    lines.extend(["", "## Summary", "", report["executive_summary"], ""])
    return "\n".join(lines)


def _synthesize_security_review(prompt_text: str) -> str:
    """Produce a concise, deterministic remediation brief grounded in the caller's prompt."""
    hotspots = re.findall(r"[A-Za-z0-9_./-]+:\d+\s+\[[a-z_]+\]", prompt_text)
    issue_ids = re.findall(r"#\d+", prompt_text)
    hotspot_text = ", ".join(hotspots[:5]) if hotspots else "none detected"
    issue_text = ", ".join(dict.fromkeys(issue_ids)) if issue_ids else "none listed"
    return (
        f"Security review complete: "
        f"1) Remediate static hotspots ({hotspot_text}) before tagging release; "
        f"2) Patch critical issues ({issue_text}) and consolidate duplicates; "
        f"3) Re-run SentinelTriage until release_blocker_count == 0."
    )


class LocalReplayModelServer:
    """Thread-backed OpenAI-compatible server that drives authentic OpenMinion 0.1.26 runs."""

    def __init__(self) -> None:
        self.request_log: list[dict[str, Any]] = []
        self._last_final_json: str | None = None
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""
        self._prev_no_proxy: dict[str, str | None] = {}

    def __enter__(self) -> "LocalReplayModelServer":
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8", "ignore")
                body = json.loads(raw_body) if raw_body else {}
                parent.request_log.append(
                    {
                        "path": self.path,
                        "model": body.get("model"),
                        "message_count": len(body.get("messages", [])),
                        "tool_names": [
                            t.get("function", {}).get("name")
                            for t in (body.get("tools") or [])
                            if isinstance(t, dict)
                        ],
                    }
                )
                response = parent._decide_response(body)
                encoded = json.dumps(response).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        for key in ("NO_PROXY", "no_proxy"):
            self._prev_no_proxy[key] = os.environ.get(key)
            existing = [
                x.strip()
                for x in (self._prev_no_proxy[key] or "").split(",")
                if x.strip()
            ]
            for host in ("127.0.0.1", "localhost", "::1"):
                if host not in existing:
                    existing.append(host)
            os.environ[key] = ",".join(existing)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        for key, prev in self._prev_no_proxy.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev

    def _decide_response(self, body: dict[str, Any]) -> dict[str, Any]:
        messages = body.get("messages", [])
        model = body.get("model", "local-replay-v1")
        available_tools = {
            t.get("function", {}).get("name")
            for t in (body.get("tools") or [])
            if isinstance(t, dict)
        }
        system_text = "\n".join(
            str(m.get("content", "")) for m in messages if m.get("role") == "system"
        )
        user_text = "\n".join(
            str(m.get("content", "")) for m in messages if m.get("role") == "user"
        )
        all_text = system_text + "\n" + user_text

        # 1. Internal OpenMinion freshness-routing classifier
        if "freshness-routing classifier" in system_text:
            return self._chat_completion(
                model,
                content=json.dumps(
                    {
                        "intent": "local_repo_triage",
                        "domain": "software_engineering",
                        "time_sensitive": False,
                        "needs_live_data": False,
                        "needs_sources": False,
                        "needs_exact_date": False,
                        "answer_mode": "local_only",
                        "reason": "All target paths are local files.",
                        "confidence": 0.99,
                    }
                ),
            )

        # 2. Internal OpenMinion ClosureJudgment verification step
        if (
            "next_action" in all_text and "satisfied" in all_text
        ) or (
            not available_tools
            and "CURRENT TASK" in user_text
            and self._last_final_json is not None
        ):
            is_subagent_judge = "security reviewer subagent" in all_text.lower()
            final_answer = (
                _synthesize_security_review(user_text)
                if is_subagent_judge
                else self._last_final_json
            )
            return self._chat_completion(
                model,
                content=json.dumps(
                    {
                        "satisfied": True,
                        "reason": "Requested triage or review step completed.",
                        "next_action": "close",
                        "final_answer": final_answer,
                        "mutation_claimed": not is_subagent_judge,
                    }
                ),
            )

        # 3. Direct non-tool / subagent / session-resume follow-up turns
        if "scan_repo_health" not in available_tools or "repo_path=" not in user_text:
            if "security reviewer subagent" in system_text.lower():
                return self._chat_completion(
                    model,
                    content=_synthesize_security_review(user_text),
                )
            if self._last_final_json and "Continue the active task" in user_text:
                return self._chat_completion(model, content=self._last_final_json)
            if self._last_final_json and (
                "follow-up" in all_text.lower()
                or "blocker" in user_text.lower()
                or "next step" in user_text.lower()
            ):
                parsed = json.loads(self._last_final_json)
                rec = parsed.get("release_recommendation", "NO_GO")
                blockers = parsed.get("release_blocker_count", 0)
                repo_name = parsed.get("repo_health", {}).get("repo_name", "repo")
                return self._chat_completion(
                    model,
                    content=(
                        f"Session follow-up for {repo_name}: release status remains {rec} with "
                        f"{blockers} blocker(s). Prioritize rotating hardcoded secrets, removing "
                        f"shell=True / unsafe yaml.load, and patching P0-critical security issues first."
                    ),
                )
            return self._chat_completion(
                model,
                content=_synthesize_security_review(user_text),
            )

        # 4. Main SentinelTriage multi-step tool loop
        repo_path, backlog_path, output_dir = _extract_paths(user_text)
        tool_results = _extract_tool_results(messages)

        if "scan_repo_health" not in tool_results:
            return self._chat_completion(
                model,
                tool_calls=[
                    {
                        "id": "call_scan_repo_1",
                        "type": "function",
                        "function": {
                            "name": "scan_repo_health",
                            "arguments": json.dumps({"repo_path": repo_path}),
                        },
                    }
                ],
            )

        if "load_issue_backlog" not in tool_results and "load_issue_backlog" in available_tools:
            return self._chat_completion(
                model,
                tool_calls=[
                    {
                        "id": "call_load_backlog_2",
                        "type": "function",
                        "function": {
                            "name": "load_issue_backlog",
                            "arguments": json.dumps({"backlog_path": backlog_path}),
                        },
                    }
                ],
            )

        health = tool_results.get("scan_repo_health", {})
        backlog = tool_results.get("load_issue_backlog", {})
        draft_report = _build_triage_payload(health, backlog, artifact_path=None)

        # Step 3: Real OpenMinion Handoff tool delegation to isolated security_reviewer subagent
        if (
            "handoff_security_reviewer" in available_tools
            and "handoff_security_reviewer" not in tool_results
        ):
            p0_ids = [
                i["issue_id"]
                for i in draft_report["triaged_issues"]
                if i["severity"] == "P0-critical"
            ]
            handoff_msg = (
                f"Review findings for {health.get('repo_name', 'repo')}: "
                f"hotspots={health.get('security_hotspots', [])}, "
                f"p0_issues={p0_ids}, blockers={draft_report['release_blocker_count']}, "
                f"recommendation={draft_report['release_recommendation']}."
            )
            return self._chat_completion(
                model,
                tool_calls=[
                    {
                        "id": "call_handoff_security_3",
                        "type": "function",
                        "function": {
                            "name": "handoff_security_reviewer",
                            "arguments": json.dumps({"message": handoff_msg}),
                        },
                    }
                ],
            )

        handoff_out = tool_results.get("handoff_security_reviewer", {})
        security_brief = str(handoff_out.get("content") or "")

        if "write_triage_artifact" in available_tools and "write_triage_artifact" not in tool_results:
            md = _render_markdown(draft_report, security_brief=security_brief)
            return self._chat_completion(
                model,
                tool_calls=[
                    {
                        "id": "call_write_artifact_4",
                        "type": "function",
                        "function": {
                            "name": "write_triage_artifact",
                            "arguments": json.dumps(
                                {
                                    "output_dir": output_dir,
                                    "markdown_report": md,
                                    "summary_json": json.dumps(draft_report),
                                }
                            ),
                        },
                    }
                ],
            )

        write_res = tool_results.get("write_triage_artifact", {})
        artifact_path = write_res.get("markdown_path") if write_res.get("ok") else None
        final_payload = _build_triage_payload(health, backlog, artifact_path=artifact_path)
        self._last_final_json = json.dumps(final_payload)
        return self._chat_completion(model, content=self._last_final_json)

    @staticmethod
    def _chat_completion(
        model: str,
        *,
        content: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return {
            "id": f"chatcmpl-replay-{int(time.time() * 1000)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if tool_calls else "stop",
                }
            ],
            "usage": {"prompt_tokens": 180, "completion_tokens": 95, "total_tokens": 275},
        }
