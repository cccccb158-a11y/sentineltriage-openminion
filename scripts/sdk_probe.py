"""Live 12-surface diagnostic probe suite for OpenMinion 0.1.26 building blocks.

Tests 12 distinct runtime surfaces against the installed openminion==0.1.26 package
and records PASS / ROUGH_EDGE / BUG / FAIL findings with exact reproduction evidence.
Writes results to both `artifacts/sdk_probe_results.json` and `reports/sdk_probe_results.json`.
"""

from __future__ import annotations

import json
import logging
import tempfile
import time
from pathlib import Path
from typing import Any

import openminion
from openminion import (
    APIRuntime,
    Agent,
    AgentOutputValidationError,
    Handoff,
    MemoryBundle,
    OpenMinionConfig,
    ProviderError,
    subagent,
)
from openminion.modules.skill.diagnostics.harness import validate_skill
from openminion.modules.skill.runtime.skill import Skill

from sentineltriage.config import (
    DEFAULT_CORTENSOR_PORTAL_BASE_URL,
    RuntimeSettings,
    bypass_proxy_for_loopback,
    create_runtime,
)
from sentineltriage.models import TriageReport
from sentineltriage.replay_server import LocalReplayModelServer
from sentineltriage.tools import scan_repo_health
from sentineltriage.workflow import run_triage_workflow


def _quiet_openminion_logs() -> None:
    for name in ("openminion", "alembic", "httpx", "httpcore", "sophiagraph"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.WARNING)
        lg.propagate = False


def run_probes() -> dict[str, Any]:
    _quiet_openminion_logs()
    findings: list[dict[str, Any]] = []

    # Probe 1: Public import contract vs api.__all__
    p1: dict[str, Any] = {"building_block": "public_imports", "status": "PASS", "notes": []}
    try:
        from openminion.api import subagent as api_subagent  # noqa: F401
        p1["notes"].append("openminion.api.subagent symbol importable via `from openminion.api import subagent`.")
    except Exception as exc:  # noqa: BLE001
        p1["status"] = "FAIL"
        p1["notes"].append(f"Failed importing subagent from openminion.api: {exc}")
    try:
        __import__("openminion.api.subagent")
    except ModuleNotFoundError as exc:
        p1["status"] = "ROUGH_EDGE"
        p1["notes"].append(
            f"dir(openminion.api) lists 'subagent', but `import openminion.api.subagent` raises {exc} "
            "(it is a lazy re-export from openminion.api.handoff, not a submodule)."
        )
    findings.append(p1)

    # Probe 2: Zero-arg OpenMinionConfig() vs APIRuntime.from_config()
    p2: dict[str, Any] = {"building_block": "config_bootstrap_default_empty_agents", "status": "PASS", "notes": []}
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        try:
            rt = APIRuntime.from_config(
                config=OpenMinionConfig(),
                home_root=tmp_path / "home",
                data_root=tmp_path / "data",
            )
            rt.close()
            p2["notes"].append("Empty OpenMinionConfig() booted cleanly.")
        except Exception as exc:  # noqa: BLE001
            p2["status"] = "ROUGH_EDGE"
            p2["notes"].append(
                f"OpenMinionConfig() raises {type(exc).__name__}: {exc}. "
                "Meanwhile openminion.modules.llm.providers.factory._resolve_default_provider_name "
                "explicitly comments that an empty agents dict is supported first-run shape (echo fallback), "
                "creating an internal inconsistency with infrastructure.py:172."
            )
    findings.append(p2)

    # Probe 3: Display name vs agent_id mismatch (BUG #1)
    p3: dict[str, Any] = {"building_block": "agent_profile_name_vs_id", "status": "PASS", "notes": []}
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg = OpenMinionConfig.from_dict(
            {
                "default_agent": "my_agent",
                "agents": {
                    "my_agent": {
                        "name": "My Display Agent",
                        "provider": "echo",
                    }
                },
            }
        )
        rt = APIRuntime.from_config(config=cfg, home_root=tmp_path / "h", data_root=tmp_path / "d")
        try:
            a = Agent(name="my_agent", runtime=rt)
            a.run("ping")
            p3["notes"].append("Agent resolved cleanly when profile.name differs from agent dict key.")
        except Exception as exc:  # noqa: BLE001
            p3["status"] = "BUG"
            p3["notes"].append(
                f"Setting agents['my_agent']['name'] = 'My Display Agent' causes `Agent(name='my_agent', runtime=rt).run()` "
                f"to fail with {type(exc).__name__}: {exc}. Root cause: openminion/services/runtime/ingress/requests.py:103 "
                "passes `agent_profile.name` instead of `agent_resolution.public_agent_id` to resolve_timeout_seconds()."
            )
        finally:
            rt.close()
    findings.append(p3)

    # Probe 4: Cortensor Portal retry-override behavior profile
    p4: dict[str, Any] = {"building_block": "cortensor_portal_behavior_profile", "status": "PASS", "notes": []}
    with tempfile.TemporaryDirectory() as tmp:
        settings = RuntimeSettings(
            provider_mode="cortensor-portal",
            base_url=DEFAULT_CORTENSOR_PORTAL_BASE_URL,
            model="oss-20b",
            api_key="sk-probe-placeholder",
            state_dir=Path(tmp) / "state",
        )
        rt = create_runtime(settings)
        try:
            reason = getattr(rt.llm_runtime.retry_override_policy, "disabled_reason", "")
            attempts = rt.llm_runtime.provider_retry_max_attempts
            p4["notes"].append(
                f"Resolved provider={rt.llm_runtime.name}, model={rt.llm_runtime.model}, "
                f"base_url={DEFAULT_CORTENSOR_PORTAL_BASE_URL}, "
                f"retry_disabled_reason={reason!r}, provider_retry_max_attempts={attempts}."
            )
            if attempts != 1 or reason != "cortensor_portal_no_idempotency":
                p4["status"] = "ROUGH_EDGE"
                p4["notes"].append("Expected Cortensor Portal retry_max_attempts == 1 and cortensor_portal_no_idempotency.")
        finally:
            rt.close()
    findings.append(p4)

    # Probe 5: Native Cortensor provider config bootstrap
    p5: dict[str, Any] = {"building_block": "cortensor_native_provider_bootstrap", "status": "PASS", "notes": []}
    with tempfile.TemporaryDirectory() as tmp:
        settings = RuntimeSettings(
            provider_mode="cortensor",
            base_url="http://127.0.0.1:8080/api/v2/completions",
            model="gpt-oss-20b",
            api_key="sk-probe-placeholder",
            state_dir=Path(tmp) / "state",
        )
        rt = create_runtime(settings)
        try:
            p5["notes"].append(
                f"Native cortensor provider initialized: name={rt.llm_runtime.name}, "
                f"model={rt.llm_runtime.model}, max_attempts={rt.llm_runtime.provider_retry_max_attempts}."
            )
        finally:
            rt.close()
    findings.append(p5)

    # Probe 6: Full end-to-end tool loop + live Handoff delegation + structured Pydantic output + MemoryBundle + Skill
    p6: dict[str, Any] = {
        "building_block": "end_to_end_tools_handoff_structured_output_memory",
        "status": "PASS",
        "notes": [],
    }
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        repo_dir = Path("examples/sample_repo").resolve()
        backlog_file = Path("examples/sample_issues.json").resolve()
        out_dir = tmp_path / "artifacts"
        try:
            art = run_triage_workflow(
                repo_path=repo_dir,
                backlog_path=backlog_file,
                output_dir=out_dir,
                settings=RuntimeSettings(
                    provider_mode="local-demo",
                    workspace_dir=repo_dir,
                    state_dir=tmp_path / "state",
                ),
                auto_approve_writes=True,
                run_security_subagent=True,
            )
            assert art.report is not None
            p6["notes"].append(
                f"Completed in {art.elapsed_ms} ms; provider_requests={art.provider_requests}, "
                f"llm_call_breakdown={art.llm_call_breakdown}, deltas={art.deltas_received}, "
                f"blockers={art.report.release_blocker_count}, recommendation={art.report.release_recommendation}, "
                f"handoff_mode={art.handoff_mode}, approvals_requested={len(art.approvals_requested)}, "
                f"memory_bundle_exists={Path(art.memory_bundle_path or '').exists()}."
            )
            if art.handoff_mode != "handoff_tool":
                p6["status"] = "ROUGH_EDGE"
                p6["notes"].append(f"Expected live Handoff tool execution, observed handoff_mode={art.handoff_mode!r}.")
        except Exception as exc:  # noqa: BLE001
            p6["status"] = "FAIL"
            p6["notes"].append(f"End-to-end workflow raised {type(exc).__name__}: {exc}")
    findings.append(p6)

    # Probe 7: Shared-runtime Handoff to subagent carrying decorated @tool (BUG / DESIGN CATCH #2)
    p7: dict[str, Any] = {
        "building_block": "shared_runtime_handoff_child_decorated_tool",
        "status": "PASS",
        "notes": [],
    }

    class _HandoffCollisionServer(LocalReplayModelServer):
        def _decide_response(self, body: dict[str, Any]) -> dict[str, Any]:
            messages = body.get("messages", [])
            model = body.get("model", "local-replay-v1")
            avail = {
                t.get("function", {}).get("name")
                for t in (body.get("tools") or [])
                if isinstance(t, dict)
            }
            sys_txt = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
            user_txt = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
            if "freshness-routing classifier" in sys_txt:
                return self._chat_completion(
                    model,
                    content=json.dumps(
                        {
                            "intent": "local",
                            "domain": "se",
                            "time_sensitive": False,
                            "needs_live_data": False,
                            "needs_sources": False,
                            "needs_exact_date": False,
                            "answer_mode": "local_only",
                            "reason": "local",
                            "confidence": 0.99,
                        }
                    ),
                )
            if "next_action" in (sys_txt + user_txt) and "satisfied" in (sys_txt + user_txt):
                return self._chat_completion(
                    model,
                    content=json.dumps(
                        {
                            "satisfied": True,
                            "reason": "done",
                            "next_action": "close",
                            "final_answer": "DONE",
                            "mutation_claimed": False,
                        }
                    ),
                )
            if "handoff_tool_child" in avail:
                tool_msgs = [m for m in messages if m.get("role") == "tool"]
                if not tool_msgs:
                    return self._chat_completion(
                        model,
                        tool_calls=[
                            {
                                "id": "call_hf_collision",
                                "type": "function",
                                "function": {
                                    "name": "handoff_tool_child",
                                    "arguments": json.dumps({"message": "Inspect repo"}),
                                },
                            }
                        ],
                    )
                return self._chat_completion(model, content=str(tool_msgs[-1].get("content", "")))
            return self._chat_completion(model, content="CHILD_OK")

    with tempfile.TemporaryDirectory() as tmp, _HandoffCollisionServer() as srv:
        rt = create_runtime(
            RuntimeSettings(
                provider_mode="local-demo",
                base_url=srv.base_url,
                model="local-replay-v1",
                state_dir=Path(tmp) / "state",
            )
        )
        try:
            proto = Agent(name="sentinel_triage", agent_id="sentinel_triage", runtime=rt)
            child = subagent(
                proto,
                name="tool_child",
                instructions="Inspect repo.",
                tools=[scan_repo_health],
                timeout_seconds=20,
                memory_posture="none",
            )
            hf = Handoff(target=child, name="handoff_tool_child", description="Delegate to child with @tool.")
            parent = Agent(
                name="sentinel_triage",
                agent_id="sentinel_triage",
                runtime=rt,
                tools=[scan_repo_health],
                handoffs=[hf],
            )
            res = parent.run("Delegate now", timeout_seconds=20, approval_callback=lambda *_: True)
            if "Tool execution failed" in res.text:
                p7["status"] = "BUG"
                p7["notes"].append(
                    f"Live Handoff to subagent(parent, tools=[@tool]) fails with {res.text!r}. "
                    "Root cause: subagent() hard-inherits parent._ensure_runtime() (no runtime= override), "
                    "while ToolRegistry.temporary_registration_scope() rejects cross-thread shared-runtime "
                    "re-entry to avoid deadlock. Workaround: keep Handoff child tools=[] or pass pre-registered names."
                )
            else:
                p7["notes"].append(f"Shared-runtime Handoff with child @tool succeeded: {res.text[:120]!r}.")
        finally:
            rt.close()
    findings.append(p7)

    # Probe 8: Approval denial interaction with Pydantic output_type
    p8: dict[str, Any] = {
        "building_block": "approval_denial_with_structured_output",
        "status": "PASS",
        "notes": [],
    }
    with tempfile.TemporaryDirectory() as tmp, LocalReplayModelServer() as srv:
        tmp_path = Path(tmp)
        out_dir = tmp_path / "denied_out"
        rt = create_runtime(
            RuntimeSettings(
                provider_mode="local-demo",
                base_url=srv.base_url,
                model="local-replay-v1",
                state_dir=tmp_path / "state",
            )
        )
        try:
            agent = Agent(
                name="sentinel_triage",
                agent_id="sentinel_triage",
                runtime=rt,
                output_type=TriageReport,
                tools=[scan_repo_health],
            )
            try:
                agent.run(
                    f"repo_path={Path('examples/sample_repo').resolve()} backlog_path={Path('examples/sample_issues.json').resolve()} output_dir={out_dir}",
                    timeout_seconds=20.0,
                    approval_callback=lambda tool_name, _args, _aid: False,
                )
                p8["notes"].append("Denied tool call returned without validation crash.")
            except AgentOutputValidationError as exc:
                p8["status"] = "ROUGH_EDGE"
                p8["notes"].append(
                    f"When approval_callback returns False on an Agent(output_type=BaseModel), "
                    f"OpenMinion returns plain refusal prose ({exc.raw_text[:90]!r}) that crashes "
                    "Agent._coerce_output() with AgentOutputValidationError instead of raising a dedicated "
                    "ApprovalDeniedError or feeding denial back to the model."
                )
        finally:
            rt.close()
    findings.append(p8)

    # Probe 9: APIRuntime.submit_turn streaming handle (stream() + TurnResponse.final_text)
    p9: dict[str, Any] = {"building_block": "submit_turn_streaming_handle", "status": "PASS", "notes": []}
    with tempfile.TemporaryDirectory() as tmp, LocalReplayModelServer() as srv:
        tmp_path = Path(tmp)
        rt = create_runtime(
            RuntimeSettings(
                provider_mode="local-demo",
                base_url=srv.base_url,
                model="local-replay-v1",
                state_dir=tmp_path / "state",
            )
        )
        try:
            handle = rt.submit_turn(
                payload={
                    "agent_id": "sentinel_triage",
                    "session_id": "probe-stream-session",
                    "message": "Summarize release gating best practices.",
                }
            )
            chunks = list(handle.stream())
            resp = handle.result()
            final_text = getattr(resp, "final_text", "") or ""
            p9["notes"].append(
                f"submit_turn succeeded via handle.stream(): chunks={len(chunks)}, "
                f"response_type={type(resp).__name__}, final_text_len={len(final_text)}."
            )
            if len(final_text) == 0:
                p9["status"] = "ROUGH_EDGE"
                p9["notes"].append("TurnResponse.final_text was unexpectedly empty.")
        except Exception as exc:  # noqa: BLE001
            p9["status"] = "ROUGH_EDGE"
            p9["notes"].append(f"submit_turn raised {type(exc).__name__}: {exc}")
        finally:
            rt.close()
    findings.append(p9)

    # Probe 10: ProviderError propagation on unreachable loopback endpoint (with NO_PROXY bypass)
    p10: dict[str, Any] = {"building_block": "provider_error_propagation", "status": "PASS", "notes": []}
    dead_url = "http://127.0.0.1:1/v1"
    with tempfile.TemporaryDirectory() as tmp, bypass_proxy_for_loopback(dead_url):
        rt = create_runtime(
            RuntimeSettings(
                provider_mode="openai",
                base_url=dead_url,
                model="gpt-4.1-mini",
                api_key="sk-dead",
                state_dir=Path(tmp) / "state",
            )
        )
        try:
            a = Agent(name="sentinel_triage", agent_id="sentinel_triage", runtime=rt)
            a.run("ping", timeout_seconds=10.0)
            p10["status"] = "FAIL"
            p10["notes"].append("Expected ProviderError on dead port 1, but call returned normally.")
        except ProviderError as exc:
            p10["notes"].append(
                f"Properly raised public ProviderError(code={getattr(exc, 'code', None)!r}): {str(exc)[:160]}"
            )
        except Exception as exc:  # noqa: BLE001
            p10["status"] = "ROUGH_EDGE"
            p10["notes"].append(f"Raised {type(exc).__name__} instead of public ProviderError: {str(exc)[:160]}")
        finally:
            rt.close()
    findings.append(p10)

    # Probe 11: Multi-turn SQLite session & thread resume continuity
    p11: dict[str, Any] = {"building_block": "session_thread_continuity", "status": "PASS", "notes": []}
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        repo_dir = Path("examples/sample_repo").resolve()
        backlog_file = Path("examples/sample_issues.json").resolve()
        try:
            art = run_triage_workflow(
                repo_path=repo_dir,
                backlog_path=backlog_file,
                output_dir=tmp_path / "artifacts",
                settings=RuntimeSettings(
                    provider_mode="local-demo",
                    workspace_dir=repo_dir,
                    state_dir=tmp_path / "state",
                ),
                session_id="probe-continuity",
                follow_up_question="What is the top release blocker next step?",
            )
            same_thread = bool(art.thread_id and art.followup_thread_id == art.thread_id)
            p11["notes"].append(
                f"Turn 1 thread_id={art.thread_id}, Turn 2 resume thread_id={art.followup_thread_id} "
                f"(same_thread={same_thread}), reply_len={len(art.followup_reply or '')}."
            )
            if not same_thread or not art.followup_reply:
                p11["status"] = "ROUGH_EDGE"
                p11["notes"].append("Expected resumed follow-up turn to keep identical thread_id and non-empty reply.")
        except Exception as exc:  # noqa: BLE001
            p11["status"] = "FAIL"
            p11["notes"].append(f"Session resume check raised {type(exc).__name__}: {exc}")
    findings.append(p11)

    # Probe 12: SkillHarness validation + Skill ingestion + MemoryBundle + Runtime introspection
    p12: dict[str, Any] = {
        "building_block": "skill_harness_memory_and_diagnostics",
        "status": "PASS",
        "notes": [],
    }
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        skill_dir = Path("skills/repo-triage").resolve()
        harness_res = validate_skill(skill_dir)
        mb = MemoryBundle(items=[{"k": "v", "score": 88}], metadata={"source": "probe"})
        restored = MemoryBundle.from_json(mb.to_json())
        skill_rt = Skill(
            config={},
            home_root=tmp_path / "skill_home",
            known_tools=["scan_repo_health", "load_issue_backlog", "write_triage_artifact"],
        )
        rt = create_runtime(RuntimeSettings(provider_mode="local-demo", state_dir=tmp_path / "state"))
        try:
            skill_id, content_hash, _ingest_warn = skill_rt.ingest_file(skill_dir / "SKILL.md")
            posture = rt.runtime_posture()
            cap_diag = rt.capability_runtime_diagnostics()
            self_model = rt.runtime_self_model()
            p12["notes"].append(
                f"validate_skill(ok={harness_res.ok}, errors={len(harness_res.errors)}, "
                f"warnings={len(harness_res.warnings)}, parse_warnings={len(harness_res.parse_warnings)}); "
                f"ingested skill_id={skill_id!r} ({content_hash[:12]}); "
                f"MemoryBundle={restored.version} lossless; "
                f"posture={type(posture).__name__}, cap_diag={type(cap_diag).__name__}, self_model={type(self_model).__name__}."
            )
            if not harness_res.ok or harness_res.warnings or harness_res.parse_warnings:
                p12["status"] = "ROUGH_EDGE"
                p12["notes"].append(f"Skill warnings/errors: {harness_res.errors} {harness_res.warnings} {harness_res.parse_warnings}")
            if restored.items != mb.items or restored.metadata != mb.metadata:
                p12["status"] = "FAIL"
                p12["notes"].append("MemoryBundle roundtrip mismatch.")
        finally:
            skill_rt.close()
            rt.close()
    findings.append(p12)

    return {
        "openminion_version": openminion.__version__,
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "total_probes": len(findings),
        "summary_counts": {
            status: sum(1 for f in findings if f["status"] == status)
            for status in ("PASS", "ROUGH_EDGE", "BUG", "FAIL")
        },
        "findings": findings,
    }


def main() -> None:
    results = run_probes()
    serialized = json.dumps(results, indent=2, ensure_ascii=False)
    for out_dir in (Path("artifacts"), Path("reports")):
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "sdk_probe_results.json").write_text(serialized + "\n", encoding="utf-8")
    print(serialized)


if __name__ == "__main__":
    main()
