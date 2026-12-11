# OpenMinion 0.1.26 SDK Field Report (Cortensor Hackathon #5)

- **Tested Package**: `openminion==0.1.26` (Python 3.12.13, macOS arm64, `uv` virtualenv)
- **Workload**: **SentinelTriage** — repeatable repository release-readiness and issue backlog triage agent exercising custom `@tool` families, `approval_callback` write gating, live `Handoff` + `subagent` delegation, Pydantic `output_type` structured outputs, durable SQLite sessions + `resume=True` thread continuity, cross-run `MemoryBundle` history/diffing, `Skill` harness validation + SQLite ingestion, Cortensor Native & Portal provider profiles, `APIRuntime.submit_turn()`, and runtime diagnostics.
- **Reproducible Probe Command**: `.venv/bin/python scripts/sdk_probe.py`
- **Verified Probe Output**: [`reports/sdk_probe_results.json`](./reports/sdk_probe_results.json) (**12 probes: 7 PASS / 3 ROUGH_EDGE / 2 BUG / 0 FAIL**)

---

## 1. Building-Block Test Matrix (12 Surfaces)

| # | OpenMinion 0.1.26 Building Block | Status | Observed Result |
|---|---|---|---|
| 1 | `OpenMinionConfig.from_dict` + `APIRuntime.from_config` | **PASS** (with caveat) | Clean SQLite session/retrieve/memory bootstrap once `agents` catalog is populated; zero-arg `OpenMinionConfig()` raises `ConfigValidationError`. |
| 2 | Cortensor Portal OpenAI-compat profile (`https://api.cortensor.app/v1`, `provider_identity={'service_vendor':'cortensor'}`) | **PASS** | Correctly activates `retry_disabled_reason='cortensor_portal_no_idempotency'` and `provider_retry_max_attempts=1` to protect non-idempotent completions. |
| 3 | Native Cortensor Router (`providers.cortensor`, `/api/v2/completions`) | **PASS** | Initializes `name='cortensor'`, `model='gpt-oss-20b'`, `provider_retry_max_attempts=1`. |
| 4 | `@tool` decorator + custom tool execution | **PASS** | `scan_repo_health`, `load_issue_backlog`, and `write_triage_artifact` (`dangerous=True`) register cleanly and execute across multi-step HTTP tool rounds. |
| 5 | `Agent.run_stream(..., output_type=TriageReport)` | **PASS** (with caveat) | Delivered 66 stream deltas and validated strict Pydantic `TriageReport` JSON (`NO_GO`, 5 blockers, 3 hotspots) — *provided the caller manually embeds the JSON schema in `instructions`*. |
| 6 | Live `Handoff` + `subagent(..., memory_posture='none')` (`tools=[]`) | **PASS** | Main agent invoked `handoff_security_reviewer` inside its live tool loop, spawned an isolated child run (`handoff_mode='handoff_tool'`, `child_run_id` returned), and returned the remediation brief cleanly. |
| 7 | `Handoff` to `subagent(parent, tools=[@tool])` on shared runtime | **BUG** | Fails at runtime with `'Tool execution failed'` due to cross-thread `temporary_registration_scope()` lock rejection (Bug #2 below). |
| 8 | `approval_callback` denial + `output_type=BaseModel` | **ROUGH_EDGE** | Denying `write_triage_artifact` successfully blocks disk writes (0 bytes written), but OpenMinion returns plain refusal prose that crashes `Agent._coerce_output()` with `AgentOutputValidationError`. |
| 9 | `APIRuntime.submit_turn()` streaming handle | **PASS** | `handle.stream()` yielded 12 chunks and `handle.result()` returned `TurnResponse(final_text=...)` (`final_text_len=237`). |
| 10 | `ProviderError` propagation on unreachable endpoint | **PASS** | Properly raises public `ProviderError(code='PROVIDER_ERROR')` once loopback traffic bypasses host proxies (`NO_PROXY=127.0.0.1,localhost`). |
| 11 | Multi-turn SQLite session + `resume=True` thread continuity | **PASS** | Second turn resumed the exact same `thread_id` (`same_thread=True`) and preserved prior session context cleanly. |
| 12 | `Skill` harness (`validate_skill`) + `Skill.ingest_file` + `MemoryBundle` + Runtime Diagnostics | **PASS** | `skills/repo-triage` passed `validate_skill` with `0` errors / `0` warnings / `0` parse warnings, ingested as `repo_triage`, `MemoryBundle` (`memory_bundle.v1`) round-tripped losslessly, and `runtime_posture()` / `capability_runtime_diagnostics()` / `runtime_self_model()` all returned structured dicts. |

---

## 2. Verified Bugs Found in `openminion==0.1.26`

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
- **Why it matters**: Any developer who configures a human-readable display `name` different from the map key breaks turn ingress on every call.
- **Suggested fix**: Pass `agent_resolution.public_agent_id` consistently in `requests.py:103,108,113`, keeping `AgentProfileConfig.name` strictly for display/rendering.

### Bug #2: `subagent(parent, tools=[@tool])` + `Handoff` fails on shared runtime with no `runtime=` escape hatch
- **Exact Root Cause**:
  - `openminion/api/handoff.py` (`subagent()`) unconditionally binds `runtime = parent._ensure_runtime()` and exposes no `runtime=` parameter.
  - When a parent `Agent(..., tools=[...], handoffs=[Handoff(target=child)])` invokes the handoff delegate tool in a worker thread, the child's `_run_once()` attempts to acquire `ToolRegistry.temporary_registration_scope()` on the shared runtime (`openminion/modules/tool/registry.py`), which raises:
    `RuntimeError: Temporary tool registration in a cross-thread shared-runtime handoff would deadlock; use a separate runtime for the child agent`
  - Inside the turn loop, this is surfaced to the parent as `'Tool execution failed'`.
- **Minimal Reproduction** (automated in `scripts/sdk_probe.py`, Probe 7):
  ```python
  proto = Agent(name="sentinel_triage", agent_id="sentinel_triage", runtime=rt)
  child = subagent(proto, name="tool_child", instructions="Inspect.", tools=[scan_repo_health])
  parent = Agent(name="sentinel_triage", agent_id="sentinel_triage", runtime=rt,
                 tools=[scan_repo_health], handoffs=[Handoff(target=child, name="handoff_tool_child")])
  res = parent.run("Delegate", approval_callback=lambda *_: True)
  # Returns: 'sentinel_triage: Tool execution failed'
  ```
- **Workaround used in SentinelTriage**: Pass `tools=[]` to the delegated `security_reviewer` subagent (pure synthesis over parent-collected findings), which allows live `Handoff` tool execution to succeed reliably on a single `APIRuntime`.
- **Suggested fix**: Either reuse already-registered parent `@tool` specs without re-entering `temporary_registration_scope()` when `child._runtime is parent._runtime`, or add an explicit `runtime: APIRuntime | None = None` override to `subagent()`.

---

## 3. High-Impact Rough Edges & DX Improvements

### Rough Edge #1: `Agent(output_type=BaseModel)` validates post-hoc without injecting JSON Schema into prompts
- **Where**: `openminion/api/agent.py:280-313` (`_coerce_output`)
- **Observed**: Passing `output_type=TriageReport` validates the model's final reply via `TriageReport.model_validate_json()`, but OpenMinion neither appends `output_type.model_json_schema()` to the system prompt nor passes `response_format` to OpenAI-compatible providers. Without manual schema injection in `instructions`, real LLMs guess field names and fail with `AgentOutputValidationError`.
- **Suggested fix**: Add an opt-in or default `inject_output_schema=True` behavior in `Agent._build_payload()` (plus optional `response_format` when supported by the provider profile).

### Rough Edge #2: High LLM Call Amplification on Multi-Tool Turns (15–19 calls for 1 workflow)
- **Observed**: From OpenMinion's own `result.metadata["llm_call_counts_by_purpose"]` during our instrumented 4-tool turn (`scan_repo_health` -> `load_issue_backlog` -> `handoff_security_reviewer` -> `write_triage_artifact`), the parent turn alone issued **15 LLM calls** (`act=7, entry=3, freshness_classify=2, judge=2, reflect=1`) plus **4 calls** inside the delegated subagent = **19 total HTTP requests** (23 with a follow-up turn).
- **Why it matters for Cortensor**: Decentralized inference nodes on Cortensor have higher per-request latency (OpenMinion's own `setup_catalog.py` sets Cortensor Portal timeout to `480s`). Issuing 15–19 sequential calls for a deterministic local tool workflow multiplies tail latency and cost.
- **Suggested fix**: Expose a top-level `RuntimeConfig` flag such as `local_workflow_fast_path=True` or `freshness_classifier_mode="off"` so deterministic local-tool agents can skip repeated web-freshness classification and redundant reflection passes.

### Rough Edge #3: Denying `approval_callback` on a typed `Agent(output_type=BaseModel)` crashes with `AgentOutputValidationError`
- **Where**: `openminion/api/agent.py:366-410` (automated in `scripts/sdk_probe.py`, Probe 8)
- **Observed**: Returning `False` from `approval_callback` correctly blocks `write_triage_artifact` (zero files written), but OpenMinion ends the turn with plain prose (`"sentinel_triage: Confirmation denied. The action was not run."`), which then crashes `Agent._coerce_output()` with `AgentOutputValidationError`.
- **Also observed**:
  1. `_ApprovalCallback` (`openminion/api/agent.py:33`) is private and not exported in `openminion.__all__`.
  2. Passing `approval_callback` triggers approvals on **all** custom `@tool` calls — even read-only tools explicitly marked `@tool(idempotent=True, dangerous=False)`.
- **Suggested fix**: Raise a dedicated `ApprovalDeniedError` (or return a structured tool-denial result to the model loop so it can still emit a valid typed `output_type`), export `ApprovalCallback` publicly, and support `approval_policy="dangerous_only"`.

### Rough Edge #4: Empty `OpenMinionConfig()` contradicts provider factory fallback comment
- **Where**: `openminion/api/core/infrastructure.py:172` vs `openminion/modules/llm/providers/factory.py` (`_resolve_default_provider_name`)
- **Observed**: `APIRuntime.from_config(config=OpenMinionConfig(), ...)` raises `ConfigValidationError: OpenMinionConfig.agents is empty`, even though `_resolve_default_provider_name()` explicitly states *"An empty agent catalog is the supported first-run shape; keep echo for it."* Additionally, `AgentProfileConfig` is not re-exported from the top-level `openminion` namespace.
- **Suggested fix**: Export `AgentProfileConfig` from `openminion` root and offer a 1-line `OpenMinionConfig.minimal(...)` helper.

### Rough Edge #5: Missing `socksio` dependency & proxy routing for loopback endpoints
- **Where**: `openminion` package metadata (`httpx<1,>=0.27` without `[socks]`)
- **Observed**: On macOS/Linux hosts with `ALL_PROXY=socks5://...` or `HTTP_PROXY` active, OpenMinion fails immediately with `ImportError: Using SOCKS proxy, but the 'socksio' package is not installed` — even when talking to local `http://127.0.0.1` routers or Ollama. Furthermore, loopback requests routed through an HTTP proxy mask `ConnectionRefusedError` as `TurnTimeoutError` unless `NO_PROXY=127.0.0.1,localhost` is explicitly set.
- **Suggested fix**: Depend on `httpx[socks]` (or document it prominently) and bypass proxy settings by default for loopback hosts (`127.0.0.1`, `localhost`, `::1`).

### Rough Edge #6: `openminion.api.subagent` is a lazy symbol, not a submodule
- **Observed**: `dir(openminion.api)` includes `'subagent'` and `from openminion.api import subagent` succeeds, while `import openminion.api.subagent` raises `ModuleNotFoundError`.
- **Suggested fix**: Highlight the canonical root import (`from openminion import subagent`) in all quickstarts.

---

## 4. What Worked Really Well in `openminion==0.1.26`

1. **Cortensor Portal Retry Guard (`cortensor_portal_no_idempotency`)**: Automatically clamping `provider_retry_max_attempts=1` when `provider_identity={'service_vendor': 'cortensor'}` prevents duplicate non-idempotent completions on decentralized nodes.
2. **Official Provider Setup Catalog (`setup_catalog.py`)**: Having built-in presets for `cortensor-portal` (`https://api.cortensor.app/v1`, `480s` timeout) and `cortensor-router` (`http://127.0.0.1:8080/api/v2/completions`) gave us an authoritative reference for aligning timeouts and endpoints.
3. **Structured Runtime Introspection**: `runtime_posture()`, `capability_runtime_diagnostics()`, `runtime_self_model()`, and `metadata["llm_call_counts_by_purpose"]` made debugging internal brain loop behavior transparent and measurable.
4. **Skill Harness (`validate_skill`) + Local-First SQLite State**: Zero external database dependencies, clean isolated `home_root`/`data_root`, deterministic `Skill` validation/ingestion, and lossless `MemoryBundle` serialization.
