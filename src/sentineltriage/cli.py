"""Command-line interface for SentinelTriage on OpenMinion 0.1.26."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

import openminion
from openminion.modules.skill.diagnostics.harness import validate_skill

from sentineltriage.config import RuntimeSettings
from sentineltriage.workflow import _default_skill_dir, run_triage_workflow


def _configure_logging(*, verbose: bool) -> None:
    if verbose:
        return
    # Suppress noisy OpenMinion/Alembic/httpx boot logs by default so terminal runs and demos stay readable.
    for logger_name in ("openminion", "alembic", "httpx", "httpcore", "sophiagraph"):
        logger = logging.getLogger(logger_name)
        logger.setLevel(logging.WARNING)
        logger.propagate = False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sentineltriage",
        description="SentinelTriage — Repeatable Repo Health & Issue Triage Agent on OpenMinion 0.1.26",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run a repeatable triage pass over a repo and issue backlog")
    run_p.add_argument("--repo", type=Path, default=Path("examples/sample_repo"))
    run_p.add_argument("--backlog", type=Path, default=Path("examples/sample_issues.json"))
    run_p.add_argument("--out", type=Path, default=Path("artifacts"))
    run_p.add_argument(
        "--provider",
        choices=["local-demo", "cortensor", "cortensor-portal", "openai", "ollama"],
        default="local-demo",
    )
    run_p.add_argument("--model", default=None)
    run_p.add_argument("--base-url", default=None)
    run_p.add_argument("--api-key", default=None)
    run_p.add_argument("--session-id", default="sentineltriage-main")
    run_p.add_argument("--state-dir", type=Path, default=Path(".sentineltriage_state"))
    run_p.add_argument("--timeout", type=int, default=None, help="Per-turn timeout in seconds")
    run_p.add_argument("--deny-writes", action="store_true", help="Deny the dangerous write_triage_artifact tool")
    run_p.add_argument("--no-subagent", action="store_true", help="Disable security_reviewer subagent handoff")
    run_p.add_argument(
        "--follow-up",
        default=None,
        help="Optional second-turn question to verify OpenMinion session/thread resume continuity",
    )
    run_p.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON output")
    run_p.add_argument("--verbose", action="store_true", help="Show full OpenMinion runtime INFO logs")

    doc_p = sub.add_parser("doctor", help="Inspect OpenMinion SDK version, skill harness, and provider config")
    doc_p.add_argument(
        "--provider",
        choices=["local-demo", "cortensor", "cortensor-portal", "openai", "ollama"],
        default="cortensor-portal",
    )
    doc_p.add_argument("--json", action="store_true", dest="as_json")

    return parser


def _validate_provider_credentials(settings: RuntimeSettings) -> str | None:
    if settings.provider_mode == "openai" and not settings.resolved_api_key():
        return (
            "Missing API key for --provider openai. "
            "Set OPENAI_API_KEY (or pass --api-key) before running."
        )
    if settings.provider_mode == "cortensor-portal" and not settings.resolved_api_key():
        return (
            "Missing API key for --provider cortensor-portal. "
            "Set CORTENSOR_API_KEY or CORTENSOR_PORTAL_API_KEY (or pass --api-key) before running."
        )
    return None


def _run_doctor(provider_mode: str, as_json: bool) -> int:
    settings = RuntimeSettings(provider_mode=provider_mode)  # type: ignore[arg-type]
    skill_dir = _default_skill_dir()
    skill_res = validate_skill(skill_dir)
    payload: dict[str, Any] = {
        "openminion_version": openminion.__version__,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "provider_mode": provider_mode,
        "resolved_base_url": settings.resolved_base_url(),
        "effective_timeout_seconds": settings.effective_timeout_seconds(),
        "api_key_configured": bool(settings.resolved_api_key()),
        "skill_dir": str(skill_dir),
        "skill_harness_ok": skill_res.ok,
        "skill_errors": list(skill_res.errors),
        "skill_warnings": list(skill_res.warnings),
        "skill_parse_warnings": list(skill_res.parse_warnings),
    }
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(f"=== SentinelTriage Doctor (OpenMinion {payload['openminion_version']}) ===")
        print(f"Python: {payload['python_version']}")
        print(
            f"Provider ({provider_mode}): base_url={payload['resolved_base_url']} "
            f"| timeout={payload['effective_timeout_seconds']}s "
            f"| api_key={'set' if payload['api_key_configured'] else 'not set'}"
        )
        print(
            f"Skill Harness ({skill_dir.name}): ok={skill_res.ok} "
            f"| errors={len(skill_res.errors)} | warnings={len(skill_res.warnings)}"
        )
    return 0 if skill_res.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "doctor":
        return _run_doctor(args.provider, args.as_json)

    if args.command == "run":
        _configure_logging(verbose=args.verbose)
        settings = RuntimeSettings(
            provider_mode=args.provider,  # type: ignore[arg-type]
            model=args.model,
            base_url=args.base_url,
            api_key=args.api_key,
            workspace_dir=args.repo,
            state_dir=args.state_dir,
            timeout_seconds=args.timeout,
        )
        cred_err = _validate_provider_credentials(settings)
        if cred_err:
            print(f"Error: {cred_err}", file=sys.stderr)
            return 2

        artifact = run_triage_workflow(
            repo_path=args.repo,
            backlog_path=args.backlog,
            output_dir=args.out,
            settings=settings,
            session_id=args.session_id,
            auto_approve_writes=not args.deny_writes,
            run_security_subagent=not args.no_subagent,
            follow_up_question=args.follow_up,
        )
        if args.as_json:
            payload = {
                "run_id": artifact.run_id,
                "session_id": artifact.session_id,
                "thread_id": artifact.thread_id,
                "run_state": artifact.run_state,
                "write_denied": artifact.write_denied,
                "denial_message": artifact.denial_message,
                "elapsed_ms": artifact.elapsed_ms,
                "deltas_received": artifact.deltas_received,
                "provider_requests": artifact.provider_requests,
                "llm_call_breakdown": artifact.llm_call_breakdown,
                "run_stats": artifact.run_stats,
                "approvals_requested": artifact.approvals_requested,
                "handoff_mode": artifact.handoff_mode,
                "handoff_child_run_id": artifact.handoff_child_run_id,
                "security_subagent_brief": artifact.security_subagent_brief,
                "memory_bundle_path": artifact.memory_bundle_path,
                "memory_delta": artifact.memory_delta,
                "followup_thread_id": artifact.followup_thread_id,
                "followup_reply": artifact.followup_reply,
                "diagnostics": artifact.diagnostics_summary,
                "report": artifact.report.model_dump() if artifact.report is not None else None,
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0

        provider_label = (
            f"{artifact.diagnostics_summary.get('llm_provider')}/"
            f"{artifact.diagnostics_summary.get('llm_model')}"
        )
        print(f"=== SentinelTriage ({provider_label} | OpenMinion {openminion.__version__}) ===")
        if artifact.write_denied:
            denied_tools = [a["tool_name"] for a in artifact.approvals_requested if not a["approved"]]
            print(f"Status: WRITE_DENIED (blocked tools: {', '.join(denied_tools)})")
            print(f"Policy Message: {artifact.denial_message}")
            print(f"Approvals Recorded: {len(artifact.approvals_requested)} | Elapsed: {artifact.elapsed_ms} ms")
            if artifact.security_subagent_brief:
                print(f"Security Subagent ({artifact.handoff_mode}): {artifact.security_subagent_brief}")
            return 0

        assert artifact.report is not None
        r = artifact.report
        print(
            f"Repo: {r.repo_health.repo_name} | Readiness: {r.repo_health.readiness_score}/100 "
            f"| Recommendation: {r.release_recommendation}"
        )
        print(
            f"Blockers: {r.release_blocker_count} | Triaged Issues: {len(r.triaged_issues)} "
            f"| LLM Calls: {artifact.provider_requests} | Elapsed: {artifact.elapsed_ms} ms"
        )
        print(
            f"Run ID: {artifact.run_id} | Session: {artifact.session_id} "
            f"| Thread: {artifact.thread_id} | Deltas: {artifact.deltas_received}"
        )
        if artifact.llm_call_breakdown:
            bd = ", ".join(f"{k}={v}" for k, v in sorted(artifact.llm_call_breakdown.items()))
            print(f"LLM Call Breakdown: {bd}")
        if r.report_artifact_path:
            print(f"Artifact: {r.report_artifact_path}")
        if artifact.memory_bundle_path:
            hist_len = artifact.memory_delta.get("history_length", 1)
            delta_str = ""
            if artifact.memory_delta.get("previous_run_found"):
                delta_str = (
                    f" (score delta={artifact.memory_delta.get('readiness_score_delta', 0):+d}, "
                    f"blocker delta={artifact.memory_delta.get('blocker_count_delta', 0):+d})"
                )
            print(f"MemoryBundle: {artifact.memory_bundle_path} [runs={hist_len}]{delta_str}")
        if artifact.security_subagent_brief:
            print(f"Security Subagent ({artifact.handoff_mode}): {artifact.security_subagent_brief}")
        if artifact.followup_reply:
            print(f"Follow-up (thread={artifact.followup_thread_id}): {artifact.followup_reply}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
