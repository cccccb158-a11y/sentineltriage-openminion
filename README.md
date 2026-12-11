# SentinelTriage — Repeatable Repo Health & Issue Triage Agent on OpenMinion 0.1.26

Built for **Cortensor Hackathon #5** (OpenMinion 0.1 Python SDK Builder Round on DoraHacks).

**SentinelTriage** is a repeatable, local-first repository release-readiness and issue backlog triage agent built directly on the `openminion==0.1.26` public Python SDK. It exercises custom `@tool` families, `approval_callback` write gating, live `Handoff` + `subagent` delegation, strict Pydantic `output_type` outputs, multi-turn SQLite session/thread `resume=True`, cross-run `MemoryBundle` history/diffing, `Skill` harness validation + ingestion, Cortensor Native & Portal provider profiles, `APIRuntime.submit_turn()`, and runtime diagnostics.

---

## Architecture & Workflow

```mermaid
flowchart LR
    CLI["sentineltriage CLI"] --> CFG["OpenMinionConfig + APIRuntime<br/>(SQLite sessions / memory / skills)"]
    CFG --> SKILL["SkillHarness + Skill.ingest_file<br/>(skills/repo-triage/SKILL.md)"]
    CFG --> AGENT["Agent (sentinel_triage)<br/>output_type=TriageReport"]
    AGENT -->|"@tool readonly"| SCAN["scan_repo_health"]
    AGENT -->|"@tool readonly"| BACKLOG["load_issue_backlog"]
    AGENT -->|"Live Handoff tool"| SUB["subagent: security_reviewer<br/>(memory_posture=none)"]
    AGENT -->|"approval_callback gate"| WRITE["write_triage_artifact<br/>(dangerous=True)"]
    WRITE --> ART["triage_report.md + triage_report.json"]
    AGENT --> MEM["MemoryBundle cross-run diff<br/>(memory_bundle.json)"]
    AGENT -->|"resume=True / thread_id"| FOLLOW["Session Follow-up Turn"]
```

### Why This Workflow
Maintainers repeatedly run the same pre-release release-gating checklist:
1. **Static Repo Health (`scan_repo_health`)**: Detect ecosystems (`python`, `node`, `rust`, `go`), missing hygiene files (`README.md`, `LICENSE`, `SECURITY.md`, `.gitignore`, `.github/workflows`), TODO/FIXME debt, and security hotspots (`hardcoded_secret`, `shell=True`, `eval/exec`, unsafe `yaml.load`, SQL string concatenation).
2. **Issue Backlog Triage (`load_issue_backlog`)**: Normalize issues into `P0-critical`..`P3-low`, assign component owners, and flag duplicate titles.
3. **Isolated Security Delegation (`handoff_security_reviewer`)**: Delegate prioritized remediation synthesis via OpenMinion's `Handoff` tool to an isolated read-only `security_reviewer` `subagent` (`memory_posture="none"`).
4. **Approval-Gated Disk Persistence (`write_triage_artifact`, `dangerous=True`)**: Gate file writes behind OpenMinion's `approval_callback` (testable safely with `--deny-writes`, guaranteeing zero files written when denied).
5. **Typed Output, Cross-Run Memory & Thread Continuity**: Emit a strict Pydantic-validated `TriageReport` (`GO` / `CONDITIONAL_GO` / `NO_GO`), append to `MemoryBundle` with cross-run readiness/blocker deltas, and optionally resume the exact SQLite `thread_id` via `--follow-up`.

---

## OpenMinion 0.1.26 Building Blocks Exercised

| Building Block | Public API / Module Used | Where |
|---|---|---|
| Runtime Bootstrap & SQLite Sessions | `OpenMinionConfig.from_dict`, `APIRuntime.from_config` | `src/sentineltriage/config.py` |
| Cortensor Portal & Native Router Profiles | `https://api.cortensor.app/v1` + `provider_identity={"service_vendor": "cortensor"}` (`480s` timeout), `providers.cortensor` | `src/sentineltriage/config.py` |
| Custom Structured Tools | `@tool(..., idempotent=True)` & `@tool(..., dangerous=True)` | `src/sentineltriage/tools.py` |
| Agent Loop, Schema Injection & Streaming | `Agent(..., output_type=TriageReport).run_stream(...)` | `src/sentineltriage/workflow.py` |
| Approval Gating & Denial Handling | `approval_callback(tool_name, tool_args, approval_id)` + `--deny-writes` | `src/sentineltriage/workflow.py` |
| Live `Handoff` + Isolated `subagent` | `subagent(..., memory_posture="none")` wired via `Agent(..., handoffs=[Handoff(...)])` | `src/sentineltriage/workflow.py` |
| Durable Cross-Run Memory | `MemoryBundle.to_json()` / `MemoryBundle.from_json()` with score & blocker deltas | `src/sentineltriage/workflow.py` |
| Session / Thread Resume | `Agent.run(..., thread_id=..., resume=True)` via `--follow-up` | `src/sentineltriage/workflow.py` |
| Skill Harness & Ingestion | `validate_skill(...)` (0 errors, 0 warnings) + `Skill.ingest_file(...)` | `skills/repo-triage/` & `workflow.py` |
| Turn Streaming Handle | `APIRuntime.submit_turn()` (`handle.stream()`, `handle.result().final_text`) | `scripts/sdk_probe.py` |
| Runtime Diagnostics & Call Accounting | `runtime_posture()`, `capability_runtime_diagnostics()`, `runtime_self_model()`, `llm_call_counts_by_purpose` | `src/sentineltriage/workflow.py` |

---

## Quick Start

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# 0. Inspect SDK version, provider defaults, and SkillHarness status
.venv/bin/sentineltriage doctor

# 1. Real model-backed run via Cortensor Portal (OpenAI-compatible, 480s timeout, retry_max_attempts=1)
export CORTENSOR_API_KEY="your-cortensor-portal-key"
.venv/bin/sentineltriage run --provider cortensor-portal --model oss-20b

# 2. Real model-backed run via Native Cortensor Router (/api/v2/completions)
export CORTENSOR_API_KEY="your-cortensor-router-key"
export CORTENSOR_BASE_URL="http://127.0.0.1:8080/api/v2/completions"
.venv/bin/sentineltriage run --provider cortensor --model gpt-oss-20b

# 3. Real model-backed run via OpenAI (or any OpenAI-compatible endpoint via --base-url) or local Ollama
export OPENAI_API_KEY="sk-..."
.venv/bin/sentineltriage run --provider openai --model gpt-4.1-mini --follow-up "What should we fix first?"
# or local Ollama:
.venv/bin/sentineltriage run --provider ollama --model llama3.1

# 4. Offline deterministic end-to-end verification (real OpenMinion 0.1.26 HTTP loop + SQLite + Handoff + Pydantic)
.venv/bin/sentineltriage run --follow-up "What is the top release blocker next step?"
.venv/bin/sentineltriage run --deny-writes

# 5. Run automated tests (9/9) & 12-surface OpenMinion 0.1.26 SDK diagnostic probe
.venv/bin/pytest -v
.venv/bin/python scripts/sdk_probe.py
```

---

## Sample Verified Output

```text
=== SentinelTriage (openai/local-replay-v1 | OpenMinion 0.1.26) ===
Repo: sample_repo | Readiness: 39/100 | Recommendation: NO_GO
Blockers: 5 | Triaged Issues: 5 | LLM Calls: 23 | Elapsed: 2847 ms
Run ID: d8b5169a1c5c409da516de2e725935fd | Session: sentineltriage-main | Thread: sentineltriage-main:8214f2b4f53c429bbf7b97602b06b840 | Deltas: 66
LLM Call Breakdown: act=7, entry=3, freshness_classify=2, judge=2, reflect=1
Artifact: .../artifacts/triage_report.md
MemoryBundle: .../artifacts/memory_bundle.json [runs=2] (score delta=+0, blocker delta=+0)
Security Subagent (handoff_tool): Security review complete: 1) Remediate static hotspots (app.py:6 [hardcoded_secret], app.py:11 [shell_true], app.py:16 [unsafe_yaml_load]) before tagging release; 2) Patch critical issues (#101, #104) and consolidate duplicates; 3) Re-run SentinelTriage until release_blocker_count == 0.
Follow-up (thread=sentineltriage-main:8214f2b4f53c429bbf7b97602b06b840): Session follow-up for sample_repo: release status remains NO_GO with 5 blocker(s). Prioritize rotating hardcoded secrets, removing shell=True / unsafe yaml.load, and patching P0-critical security issues first.
```

---

## OpenMinion 0.1.26 SDK Field Report

See [`OPENMINION_0_1_FIELD_REPORT.md`](./OPENMINION_0_1_FIELD_REPORT.md) and [`reports/sdk_probe_results.json`](./reports/sdk_probe_results.json) for the full 12-surface test matrix, **2 verified OpenMinion 0.1.26 source bugs** (with exact line numbers and minimal reproductions), **6 DX rough edges**, and concrete improvement recommendations for Cortensor & OpenMinion.
