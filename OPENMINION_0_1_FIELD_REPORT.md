# OpenMinion 0.1.26 SDK Field Report (Cortensor Hackathon #5)

- **Tested Package**: `openminion==0.1.26` (Python 3.12.13, macOS arm64, `uv` virtualenv)
- **Live Models Verified**: Real OpenAI `gpt-4.1` (full end-to-end PASS — see [`reports/live_openai_gpt41_run.json`](./reports/live_openai_gpt41_run.json)) and `gpt-4.1-mini` (reproduced ClosureJudge `memory_use_refs` bug), plus Cortensor Native & Portal config profiles and deterministic local replay tests.
- **Workload**: **SentinelTriage** — repeatable repository release-readiness and issue backlog triage agent exercising custom `@tool` families, `approval_callback` write gating, live `Handoff` + `subagent` delegation, Pydantic `output_type` structured outputs, durable SQLite sessions + `resume=True` thread continuity, cross-run `MemoryBundle` history/diffing, `Skill` harness validation + SQLite ingestion, Cortensor Native & Portal provider profiles, `APIRuntime.submit_turn()`, and runtime diagnostics.
- **Reproducible Probe Command**: `.venv/bin/python scripts/sdk_probe.py`
- **Verified Artifacts**:
  - [`reports/live_openai_gpt41_run.json`](./reports/live_openai_gpt41_run.json) — Real OpenAI `gpt-4.1` run (`run_id=b7a50e8e15644b5f959e6ab524249079`, `tool_calls=4`, `tool_errors=0`, `handoff_mode="handoff_tool"`, `handoff_child_run_id=40ed476a2a5349248f4ed2b3a236789c`, `followup_thread_id == thread_id`, 34,911 input / 4,186 output tokens, 72.5s total)
  - [`reports/sdk_probe_results.json`](./reports/sdk_probe_results.json) — 12-surface automated diagnostic probe (**7 PASS / 3 ROUGH_EDGE / 2 BUG / 0 FAIL**)

---

## 1. Building-Block Test Matrix (12 Surfaces + Live `gpt-4.1` Run)

| # | OpenMinion 0.1.26 Building Block | Status | Observed Result |
|---|---|---|---|
| 1 | `OpenMinionConfig.from_dict` + `APIRuntime.from_config` | **PASS** (with caveat) | Clean SQLite session/retrieve/memory bootstrap once `agents` catalog is populated; zero-arg `OpenMinionConfig()` raises `ConfigValidationError`. |
| 2 | Cortensor Portal OpenAI-compat profile (`https://api.cortensor.app/v1`, `provider_identity={'service_vendor':'cortensor'}`) | **PASS** | Correctly activates `retry_disabled_reason='cortensor_portal_no_idempotency'` and `provider_retry_max_attempts=1` to protect non-idempotent completions. |
| 3 | Native Cortensor Router (`providers.cortensor`, `/api/v2/completions`) | **PASS** | Initializes `name='cortensor'`, `model='gpt-oss-20b'`, `provider_retry_max_attempts=1`. |
| 4 | `@tool` decorator + custom tool execution | **PASS (Live `gpt-4.1`)** | All 4 tools (`scan_repo_health`, `load_issue_backlog`, `handoff_security_reviewer`, `write_triage_artifact`) executed cleanly (`tool_calls=4, tool_errors=0`) when invoked sequentially. |
| 5 | `Agent.run_stream(..., output_type=TriageReport)` | **PASS (Live `gpt-4.1`, with caveats)** | Delivered 46 live stream deltas and validated strict Pydantic `TriageReport` JSON (`NO_GO`, readiness `39/100`) — required explicit prompt schema + Pydantic tool gate due to Bugs #3–#5 below. |
| 6 | Live `Handoff` + `subagent(..., memory_posture='none')` (`tools=[]`) | **PASS (Live `gpt-4.1`)** | Main agent invoked `handoff_security_reviewer` inside its live tool loop, spawned isolated `gpt-4.1` child run (`40ed476a2a5349248f4ed2b3a236789c`), and returned a grounded 4-point remediation brief. |
| 7 | `Handoff` to `subagent(parent, tools=[@tool])` on shared runtime | **BUG (#2)** | Fails at runtime with `'Tool execution failed'` due to cross-thread `temporary_registration_scope()` lock rejection. |
| 8 | `approval_callback` denial + `output_type=BaseModel` | **ROUGH_EDGE** | Denying `write_triage_artifact` successfully blocks disk writes (0 bytes written), but OpenMinion returns plain refusal prose that crashes `Agent._coerce_output()` with `AgentOutputValidationError`. |
| 9 | `APIRuntime.submit_turn()` streaming handle | **PASS** | `handle.stream()` yielded 12 chunks and `handle.result()` returned `TurnResponse(final_text=...)` (`final_text_len=237`). |
| 10 | `ProviderError` propagation on unreachable endpoint | **PASS** | Properly raises public `ProviderError(code='PROVIDER_ERROR')` once loopback traffic bypasses host proxies (`NO_PROXY=127.0.0.1,localhost`). |
| 11 | Multi-turn SQLite session + `resume=True` thread continuity | **PASS (Live `gpt-4.1`)** | Turn 2 resumed exact `thread_id=sentineltriage-main:1729ab5b47bb470e9dee501f1cbe1c41` (`same_thread=True`) and correctly answered which issue (#101) and hotspots to patch first. |
| 12 | `Skill` harness (`validate_skill`) + `Skill.ingest_file` + `MemoryBundle` + Runtime Diagnostics | **PASS (Live `gpt-4.1`)** | `skills/repo-triage` passed `validate_skill` with `0` errors / `0` warnings / `0` parse warnings, ingested as `repo_triage`, `MemoryBundle` (`memory_bundle.v1`) persisted cleanly, and all 3 diagnostic APIs returned structured dicts. |

---

## 2. Five Verified Source-Code Bugs Found in `openminion==0.1.26`

### Bug #1: `AgentProfileConfig.name` display string collides with `agent_id` lookup key
- **Exact Root Cause**: `openminion/services/runtime/ingress/requests.py:103,108,113` passes `agent_profile.name` instead of `agent_resolution.public_agent_id` into `resolve_timeout_seconds(...)` -> `openminion/services/runtime/ingress/timeout.py:54` -> `openminion/base/config/core.py:407` (`resolve_agent_config`).
- **Minimal Reproduction** (automated in `scripts/sdk_probe.py`, Probe 3):
  ```python
  cfg = OpenMinionConfig.from_dict({
      "default_agent": "my_agent",
      "agents": {"my_agent": {"name": "My Display Agent", "provider": "echo"}},
  })
  rt = APIRuntime.from_config(config=cfg, home_root=h, data_root=d)
  Agent(name="my_agent", runtime=rt).run("ping")
  # Raises: UnknownProfileError: Unknown agent profile 'My Display Agent'. Valid profiles: 'my_agent'.
  ```
- **Suggested fix**: Pass `agent_resolution.public_agent_id` consistently in `requests.py:103,108,113`, keeping `AgentProfileConfig.name` strictly for display/rendering.

### Bug #2: `subagent(parent, tools=[@tool])` + `Handoff` fails on shared runtime with no `runtime=` escape hatch
- **Exact Root Cause**:
  - `openminion/api/handoff.py` (`subagent()`) unconditionally binds `runtime = parent._ensure_runtime()` and exposes no `runtime=` parameter.
  - When a parent `Agent(..., tools=[...], handoffs=[Handoff(target=child)])` invokes the handoff delegate tool in a worker thread, the child's `_run_once()` attempts to acquire `ToolRegistry.temporary_registration_scope()` on the shared runtime (`openminion/modules/tool/registry.py`), raising:
    `RuntimeError: Temporary tool registration in a cross-thread shared-runtime handoff would deadlock; use a separate runtime for the child agent`
  - Inside the turn loop, this surfaces to the parent as `'Tool execution failed'` (automated in `scripts/sdk_probe.py`, Probe 7).
- **Workaround used in SentinelTriage**: Pass `tools=[]` to the delegated `security_reviewer` subagent so live `Handoff` tool execution succeeds reliably on a single `APIRuntime`.
- **Suggested fix**: Reuse already-registered parent `@tool` specs without re-entering `temporary_registration_scope()` when `child._runtime is parent._runtime`, or add an explicit `runtime: APIRuntime | None = None` parameter to `subagent()`.

### Bug #3 (Live `gpt-4.1-mini`): ClosureJudge throws fatal `ValueError` on `memory_use_refs` when `available_memory_refs == []`
- **Exact Root Cause**: `openminion/modules/brain/execution/runtime/closure/evaluator.py:386-391` (`_validate_closure_memory_use_refs`) raises a hard `ValueError("judge memory use references unavailable memory")` whenever the closure judge model outputs any `MemoryUseRef` not in `state.decision_memory_refs`.
- **Observed Live**: Across 3 consecutive live runs on `openai/gpt-4.1-mini` (fresh SQLite runtime where `available_memory_refs == []`), the model successfully ran all 4 tools and persisted `triage_report.md`/`triage_report.json`, then populated a `MemoryUseRef` because `ClosureJudgment`'s JSON schema exposes `memory_use_refs` unconditionally. OpenMinion caught the `ValueError` in `finalization.py:181` and discarded the entire completed turn with:
  `[act] closure judgment unavailable; turn marked unverified and stopped. Inspect the closure judge before retrying; earlier tool side effects may exist.`
  (`sessions.db` event: `brain.closure_gate.failed {"error": "judge memory use references unavailable memory"}`).
- **Suggested fix**: Omit `memory_use_refs` from the `ClosureJudgment` schema when `available_memory_refs` is empty, or drop/warn on unknown refs instead of aborting a completed turn with side effects.

### Bug #4 (Live `gpt-4.1`): Parallel tool calls on entry turn trip `resolve_entry_task_update` (`Exactly one task_update is allowed`)
- **Exact Root Cause**: OpenMinion injects an internal `task_update` sidecar property into every entry-step tool schema, while `resolve_entry_task_update()` (`openminion/modules/brain/loop/context/task_entry.py:170-204`) enforces `if len(patches) != 1: raise ValueError("Exactly one task_update is allowed per entry response")`.
- **Observed Live**: When `openai/gpt-4.1` naturally emitted two parallel tool calls (`["scan_repo_health", "load_issue_backlog"]`) on turn 1, it filled `task_update` on both calls -> `len(patches) == 2` -> `task_entry.py:173` aborted the turn with `"I could not safely update the task conditions. Please restate the current task and its required conditions."`
- **Workaround used in SentinelTriage**: Instruct the model to call tools sequentially one at a time; after adding this rule, live `gpt-4.1` sailed cleanly through entry routing (`tool_calls=4, tool_errors=0`).
- **Suggested fix**: Deduplicate identical `task_update` sidecars across parallel tool calls in the same assistant response, or accept the first valid `task_update` instead of hard-failing parallel tool calls.

### Bug #5 (Live `gpt-4.1`): `Agent(output_type=BaseModel)` does not propagate schema to ClosureJudge, which rewrites JSON into prose
- **Exact Root Cause**: `openminion/api/agent.py:280-313` validates `output_type` only post-hoc via `model_validate_json()`, never forwarding `output_type` to the prompt or to `closure/evaluator.py:327` (which instructs the closure judge: *"When `next_action='close'`, `final_answer` should be a concise user-facing answer"*).
- **Observed Live**: On real `gpt-4.1`, even after the model produced a 100% schema-valid `TriageReport` JSON in `write_triage_artifact`, the closure judge occasionally rewrote the final turn `body` into concise Markdown prose (`"Offline repository triage complete. **Summary:**..."`), breaking `Agent._coerce_output()`.
- **Workaround used in SentinelTriage**: Validate `TriageReport` strictly inside `write_triage_artifact` (self-healing Pydantic gate) + embed compact field definitions in the user prompt + fall back cleanly to validating `triage_report.json` if the closure judge rewrites prose.
- **Suggested fix**: Pass `output_type` metadata into `ClosureGateContext` so `evaluator.py` preserves exact JSON output when a structured `output_type` is requested, and optionally inject `output_type.model_json_schema()`.

---

## 3. Additional Rough Edges & DX Recommendations

1. **LLM Call Amplification for Decentralized Inference (Cortensor)**: Even on a clean live `gpt-4.1` pass, 1 parent 4-tool turn issued **8 LLM calls** (`act=4, entry=1, freshness_classify=1, judge=1, reflect=1`, 34,911 input tokens, 65.9s) plus **3 LLM calls** for the subagent (`entry=1, freshness_classify=1, reflect=1`, 4,989 tokens, 26.7s) = **11 sequential calls** (and up to 19 in multi-step replay). Adding a `local_workflow_fast_path=True` / `freshness_classifier_mode="off"` config option would dramatically cut tail latency on Cortensor Portal / decentralized miners.
2. **Over-sensitive `freshness_classify` on offline subagents**: Without explicitly stating *"offline static analysis, no live web data needed"* in the handoff message, OpenMinion's freshness gate blocked the live `gpt-4.1-mini` security subagent with *"Missing live-data evidence for a freshness-sensitive answer."*
3. **Approval Denial + `output_type` (`scripts/sdk_probe.py`, Probe 8)**: Denying `approval_callback` returns plain prose (`"Confirmation denied. The action was not run."`), crashing `Agent._coerce_output()` with `AgentOutputValidationError` instead of raising a dedicated `ApprovalDeniedError`. Also `_ApprovalCallback` is private and fires on read-only `idempotent=True` tools.
4. **Empty `OpenMinionConfig()` vs `factory.py` (`Probe 2`)**: `infrastructure.py:172` rejects empty `agents`, contradicting `_resolve_default_provider_name()`'s comment that empty `agents` is the supported first-run shape.
5. **Missing `socksio` & loopback proxy bypass (`Probe 10`)**: `openminion` depends on `httpx<1,>=0.27` without `[socks]`, crashing behind `ALL_PROXY=socks5://...` even against local `127.0.0.1` routers/Ollama.
6. **Lazy `openminion.api.subagent` symbol (`Probe 1`)**: `dir(openminion.api)` lists `'subagent'`, while `import openminion.api.subagent` raises `ModuleNotFoundError`.

---

## 4. What Worked Really Well in `openminion==0.1.26`

1. **Cortensor Portal Retry Guard (`cortensor_portal_no_idempotency`)**: Automatically clamping `provider_retry_max_attempts=1` when `provider_identity={'service_vendor': 'cortensor'}` protects non-idempotent decentralized completions.
2. **Official Provider Setup Catalog (`setup_catalog.py`)**: Authoritative built-in presets for `cortensor-portal` (`https://api.cortensor.app/v1`, `480s` timeout) and `cortensor-router` (`http://127.0.0.1:8080/api/v2/completions`).
3. **Deep Observability & SQLite Event Forensics**: `runtime_posture()`, `capability_runtime_diagnostics()`, `runtime_self_model()`, `llm_call_counts_by_purpose`, and the local `sessions.db` / `openminion.db` event tables made pinpointing Bugs #3–#5 in live runs fast and unambiguous.
4. **Skill Harness (`validate_skill`) + Local-First Storage**: Zero external DB dependencies, clean `home_root`/`data_root` isolation, strict skill validation, and lossless `MemoryBundle` serialization.
