"""End-to-end and unit tests for SentinelTriage built on OpenMinion 0.1.26."""

from __future__ import annotations

import json
from pathlib import Path

from openminion import MemoryBundle
from openminion.modules.skill.diagnostics.harness import validate_skill

from sentineltriage.cli import main as cli_main
from sentineltriage.config import (
    DEFAULT_CORTENSOR_PORTAL_BASE_URL,
    RuntimeSettings,
    build_openminion_config,
    create_runtime,
)
from sentineltriage.models import TriageReport
from sentineltriage.tools import (
    _load_issue_backlog_impl,
    _scan_repo_health_impl,
    _write_triage_artifact_impl,
)
from sentineltriage.workflow import (
    build_triage_instructions,
    build_triage_prompt,
    run_triage_workflow,
)


REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_REPO = REPO_ROOT / "examples" / "sample_repo"
SAMPLE_BACKLOG = REPO_ROOT / "examples" / "sample_issues.json"
SKILL_DIR = REPO_ROOT / "skills" / "repo-triage"


def test_scan_repo_health_detects_hotspots_and_hygiene() -> None:
    res = _scan_repo_health_impl(str(SAMPLE_REPO))
    assert res["ok"] is True
    assert res["repo_name"] == "sample_repo"
    assert "python" in res["ecosystems"]
    assert res["total_files_scanned"] >= 2
    assert any("hardcoded_secret" in h for h in res["security_hotspots"])
    assert any("shell_true" in h for h in res["security_hotspots"])
    assert any("unsafe_yaml_load" in h for h in res["security_hotspots"])
    assert "LICENSE" in res["missing_hygiene_files"]
    assert 0 <= res["readiness_score"] < 70


def test_load_issue_backlog_classifies_and_deduplicates() -> None:
    res = _load_issue_backlog_impl(str(SAMPLE_BACKLOG))
    assert res["ok"] is True
    assert res["issue_count"] == 5
    by_id = {x["issue_id"]: x for x in res["issues"]}
    assert by_id["#101"]["suggested_severity"] == "P0-critical"
    assert by_id["#101"]["suggested_category"] == "security"
    assert by_id["#102"]["suggested_severity"] == "P1-high"
    assert by_id["#103"]["suggested_category"] == "performance"
    assert by_id["#104"]["possible_duplicate_of"] == "#101"
    assert by_id["#105"]["suggested_category"] == "docs"


def test_write_triage_artifact_creates_md_and_json_with_artifact_path(tmp_path: Path) -> None:
    bad = _write_triage_artifact_impl(
        str(tmp_path / "out_bad"),
        "# Bad",
        json.dumps({"status": "incomplete"}),
    )
    assert bad["ok"] is False
    assert "TriageReport" in bad["error"]

    sample_report = {
        "workflow_version": "sentineltriage.v1",
        "repo_health": {
            "repo_name": "sample_repo",
            "ecosystems": ["python"],
            "total_files_scanned": 2,
            "security_hotspots": ["app.py:6 [hardcoded_secret]"],
            "missing_hygiene_files": ["LICENSE"],
            "readiness_score": 65,
        },
        "triaged_issues": [],
        "release_blocker_count": 1,
        "release_recommendation": "NO_GO",
        "executive_summary": "One blocker found.",
        "report_artifact_path": None,
    }
    res = _write_triage_artifact_impl(
        str(tmp_path / "out"),
        "# Report\nOK",
        json.dumps(sample_report),
    )
    assert res["ok"] is True
    md_path = Path(res["markdown_path"])
    json_path = Path(res["json_path"])
    assert md_path.exists()
    assert json_path.exists()
    saved = json.loads(json_path.read_text(encoding="utf-8"))
    assert saved["report_artifact_path"] == str(md_path)


def test_instructions_embed_triage_report_json_schema() -> None:
    instructions = build_triage_instructions(skill_dir=SKILL_DIR, include_handoff_step=True)
    prompt = build_triage_prompt(
        repo_path=SAMPLE_REPO,
        backlog_path=SAMPLE_BACKLOG,
        output_dir=REPO_ROOT / "artifacts",
    )
    assert "handoff_security_reviewer" in instructions
    assert "final_answer" in instructions
    assert "repo_path=" in prompt
    assert "TriageReport" in prompt
    for required_key in (
        "workflow_version",
        "repo_health",
        "triaged_issues",
        "release_blocker_count",
        "release_recommendation",
        "P0-critical",
        "CONDITIONAL_GO",
    ):
        assert required_key in instructions


def test_skill_passes_openminion_harness_cleanly() -> None:
    res = validate_skill(SKILL_DIR)
    assert res.ok is True
    assert res.errors == ()
    assert res.warnings == ()
    assert res.parse_ok is True
    assert res.parse_warnings == ()
    assert res.portable_conformance.get("ok") is True


def test_cortensor_and_portal_config_profiles(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CORTENSOR_API_KEY", "sk-cortensor-env")
    monkeypatch.delenv("CORTENSOR_PORTAL_API_KEY", raising=False)

    portal_settings = RuntimeSettings(
        provider_mode="cortensor-portal",
        state_dir=tmp_path / "portal_state",
    )
    assert portal_settings.resolved_base_url() == DEFAULT_CORTENSOR_PORTAL_BASE_URL
    assert portal_settings.resolved_api_key() == "sk-cortensor-env"
    assert portal_settings.effective_timeout_seconds() == 480

    portal_rt = create_runtime(portal_settings)
    try:
        assert portal_rt.llm_runtime.name == "openai"
        assert portal_rt.llm_runtime.provider_retry_max_attempts == 1
        assert (
            portal_rt.llm_runtime.retry_override_policy.disabled_reason
            == "cortensor_portal_no_idempotency"
        )
    finally:
        portal_rt.close()

    native_cfg = build_openminion_config(
        RuntimeSettings(
            provider_mode="cortensor",
            base_url="http://127.0.0.1:8080/api/v2/completions",
            model="gpt-oss-20b",
            api_key="sk-test",
            state_dir=tmp_path / "native_state",
        )
    )
    assert native_cfg.agents["sentinel_triage"].provider == "cortensor"
    assert native_cfg.providers.cortensor.model == "gpt-oss-20b"
    assert native_cfg.runtime.chat_turn_timeout_seconds == 480


def test_full_openminion_workflow_handoff_memory_and_resume(tmp_path: Path) -> None:
    out_dir = tmp_path / "artifacts"
    state_dir = tmp_path / "state"
    artifact = run_triage_workflow(
        repo_path=SAMPLE_REPO,
        backlog_path=SAMPLE_BACKLOG,
        output_dir=out_dir,
        settings=RuntimeSettings(
            provider_mode="local-demo",
            workspace_dir=SAMPLE_REPO,
            state_dir=state_dir,
        ),
        session_id="pytest-session-1",
        auto_approve_writes=True,
        run_security_subagent=True,
        follow_up_question="What is the top blocker next step?",
    )

    assert artifact.write_denied is False
    assert isinstance(artifact.report, TriageReport)
    assert artifact.report.release_recommendation == "NO_GO"
    assert artifact.report.release_blocker_count == 5
    assert len(artifact.report.triaged_issues) == 5
    assert artifact.provider_requests >= 4
    assert artifact.handoff_mode == "handoff_tool"
    assert artifact.handoff_child_run_id is not None
    assert artifact.security_subagent_brief != ""
    assert artifact.followup_reply is not None and "NO_GO" in artifact.followup_reply
    assert artifact.followup_thread_id == artifact.thread_id
    assert artifact.diagnostics_summary["skill_validation"]["harness_ok"] is True
    assert artifact.diagnostics_summary["skill_validation"]["skill_id"] == "repo_triage"

    md_file = out_dir / "triage_report.md"
    json_file = out_dir / "triage_report.json"
    assert md_file.exists()
    assert json_file.exists()
    saved_json = json.loads(json_file.read_text(encoding="utf-8"))
    assert saved_json["report_artifact_path"] == str(md_file.resolve())

    # Second run against same output_dir should append to MemoryBundle and compute cross-run delta
    artifact2 = run_triage_workflow(
        repo_path=SAMPLE_REPO,
        backlog_path=SAMPLE_BACKLOG,
        output_dir=out_dir,
        settings=RuntimeSettings(
            provider_mode="local-demo",
            workspace_dir=SAMPLE_REPO,
            state_dir=state_dir,
        ),
        session_id="pytest-session-1",
        auto_approve_writes=True,
        run_security_subagent=True,
    )
    assert artifact2.memory_delta["previous_run_found"] is True
    assert artifact2.memory_delta["history_length"] == 2
    assert artifact2.memory_delta["readiness_score_delta"] == 0
    assert artifact2.memory_delta["blocker_count_delta"] == 0
    assert artifact2.memory_bundle_path is not None

    bundle = MemoryBundle.from_json(Path(artifact2.memory_bundle_path).read_text(encoding="utf-8"))
    assert len(bundle.items) == 2
    assert bundle.items[-1]["repo"] == "sample_repo"
    assert bundle.items[-1]["release_recommendation"] == "NO_GO"


def test_deny_writes_blocks_disk_persistence_cleanly(tmp_path: Path) -> None:
    out_dir = tmp_path / "denied_artifacts"
    state_dir = tmp_path / "denied_state"
    artifact = run_triage_workflow(
        repo_path=SAMPLE_REPO,
        backlog_path=SAMPLE_BACKLOG,
        output_dir=out_dir,
        settings=RuntimeSettings(
            provider_mode="local-demo",
            workspace_dir=SAMPLE_REPO,
            state_dir=state_dir,
        ),
        session_id="pytest-deny-session",
        auto_approve_writes=False,
        run_security_subagent=True,
    )

    assert artifact.write_denied is True
    assert artifact.report is None
    assert artifact.run_state == "approval_denied"
    assert artifact.denial_message is not None and len(artifact.denial_message) > 0
    assert any(a["tool_name"] == "write_triage_artifact" and a["approved"] is False for a in artifact.approvals_requested)
    assert not (out_dir / "triage_report.md").exists()
    assert not (out_dir / "triage_report.json").exists()


def test_cli_doctor_and_deny_writes_exit_zero(tmp_path: Path, capsys) -> None:
    rc_doc = cli_main(["doctor", "--json"])
    assert rc_doc == 0
    doc_payload = json.loads(capsys.readouterr().out)
    assert doc_payload["skill_harness_ok"] is True

    rc_deny = cli_main(
        [
            "run",
            "--repo",
            str(SAMPLE_REPO),
            "--backlog",
            str(SAMPLE_BACKLOG),
            "--out",
            str(tmp_path / "cli_denied"),
            "--state-dir",
            str(tmp_path / "cli_state"),
            "--deny-writes",
            "--json",
        ]
    )
    assert rc_deny == 0
    deny_payload = json.loads(capsys.readouterr().out)
    assert deny_payload["write_denied"] is True
    assert deny_payload["run_state"] == "approval_denied"
    assert not (tmp_path / "cli_denied" / "triage_report.md").exists()
