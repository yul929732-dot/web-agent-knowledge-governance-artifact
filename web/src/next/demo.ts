import type {
  ActiveSelection,
  Candidate,
  Decision,
  Episode,
  Job,
  KnowledgeVersion,
  Pair,
  PublicEvent,
  RunDetail,
  RunSummary,
  StepView,
  Version,
} from "./api";

/**
 * 示例数据。仅在 /health 不可达时启用，顶栏持续显示「示例数据」。
 * 字段名、枚举值、ID pattern 与后端 contract 一致，渲染走同一条派生路径，不开小灶。
 * sha / id 的十六进制段是展示用假值，长度保持 64 位以免被误读为真实摘要。
 */

const now = Date.now();
const iso = (minutesAgo: number) =>
  new Date(now - minutesAgo * 60_000).toISOString();
const hash = (ch: string) => ch.repeat(64).slice(0, 64);

const OKU = "oku.sort-asset-list.ordering";
const RUN_ON = "5a6cfc3a8d0e4d0f8ffb012968de3f17";
const RUN_OFF = "eb71384b2c7a4f19a0d55e6b31c0f8a2";
const RUN_ERR = "7f21c0de93b14a2e8c6f5d0a1b2c3d4e";
const RUN_GUARD = "a91f0c22e5d34b7f9a8c1e2d3f4a5b6c";
const RUN_SINGLE = "b04c9e17f2a34c8d9e0f1a2b3c4d5e6f";
const PAIR_ID = `pair_${hash("4")}`;
const CAND_1 = `candidate_${hash("1")}`;
const CAND_2 = `candidate_${hash("2")}`;
const DEC_REJECT = "dec-7a31";
const DEC_INIT = "dec-initialize-v3";

export const demoRuns: RunSummary[] = [
  {
    run_id: RUN_ON,
    status: "succeeded",
    phase: "terminal",
    source: "imported",
    created_at: iso(12),
    condition: "K-on",
    pair_id: PAIR_ID,
    reward: 1,
  },
  {
    run_id: RUN_OFF,
    status: "succeeded",
    phase: "terminal",
    source: "imported",
    created_at: iso(14),
    condition: "K-off",
    pair_id: PAIR_ID,
    reward: 1,
  },
  {
    run_id: RUN_ERR,
    status: "budget_exceeded",
    phase: "terminal",
    source: "new",
    created_at: iso(96),
    condition: "single",
    pair_id: null,
    reward: null,
  },
  {
    run_id: RUN_GUARD,
    status: "succeeded",
    phase: "terminal",
    source: "imported",
    created_at: iso(180),
    condition: "single",
    pair_id: null,
    reward: 1,
  },
  {
    run_id: RUN_SINGLE,
    status: "running",
    phase: "executing",
    source: "new",
    created_at: iso(2),
    condition: "single",
    pair_id: null,
    reward: null,
  },
];

export const demoTasks: Record<string, string> = {
  [RUN_ON]: "workarena.servicenow.sort-asset-list",
  [RUN_OFF]: "workarena.servicenow.sort-asset-list",
  [RUN_ERR]: "workarena.servicenow.filter-incident-list",
  [RUN_GUARD]: "workarena.servicenow.offboard-user",
  [RUN_SINGLE]: "workarena.servicenow.create-user",
};

/** 与 chat_completions.py `_call_fields()` 对齐的公共字段。 */
const callFields = (call: number, step: number, ordinal = 1) => ({
  call_id: call,
  step_id: step,
  step_call_ordinal: ordinal,
  adapter_attempt: 1,
  transport_attempt: null,
});

/** ExposureRecord 的公共形状（contracts.py:442-453）。 */
const exposure = (
  prepared_presence: "full" | "absent" | "partial",
  exposed: boolean,
  reason: string,
) => ({
  selection: { available: true, selected: true, injected: exposed },
  prepared_presence,
  exposed,
  reason,
  locations: [],
  content_matches: [],
  content_hash: hash("c"),
  block_hash: hash("b"),
});

function ev(
  offset: number,
  type: string,
  data: Record<string, unknown>,
): PublicEvent {
  return { offset, data: { event: type, ...data } };
}

const onEvents: PublicEvent[] = [
  ev(0, "model_budget_started", { timing_start: iso(12), wall_seconds: 180 }),
  ev(1, "http_request_prepared", {
    ...callFields(1, 0),
    provider: "openai",
    endpoint: { host: "api.example.com", path: "/v1/chat/completions" },
    source: "step",
    raw_body_ref: "requests/0001.json",
    raw_body_sha256: hash("a"),
    exposure: exposure("full", true, "full_native_block"),
    sdk_max_retries: 0,
    remaining_wall_seconds: 168.2,
  }),
  ev(2, "http_response", {
    ...callFields(1, 0),
    response: { model: "demo-model", choices: [] },
    latency_seconds: 1.42,
    cost_usd: null,
  }),
  ev(3, "http_request_prepared", {
    ...callFields(2, 1),
    provider: "openai",
    endpoint: { host: "api.example.com", path: "/v1/chat/completions" },
    source: "step",
    raw_body_ref: "requests/0002.json",
    raw_body_sha256: hash("b"),
    exposure: exposure("full", true, "full_native_block"),
    sdk_max_retries: 0,
    remaining_wall_seconds: 160.1,
  }),
  ev(4, "http_response", {
    ...callFields(2, 1),
    response: { model: "demo-model", choices: [] },
    latency_seconds: 1.18,
    cost_usd: null,
  }),
  ev(5, "research_state_read_query", {
    table: "alm_asset",
    fields: ["sys_id", "name", "license"],
    offset: 0,
    limit: 1000,
  }),
  ev(6, "research_state_read_response", {
    table: "alm_asset",
    status_code: 200,
  }),
  ev(7, "http_request_prepared", {
    ...callFields(3, 2),
    provider: "openai",
    endpoint: { host: "api.example.com", path: "/v1/chat/completions" },
    source: "step",
    raw_body_ref: "requests/0003.json",
    raw_body_sha256: hash("c"),
    exposure: exposure("full", true, "full_native_block"),
    sdk_max_retries: 0,
    remaining_wall_seconds: 151.9,
  }),
  ev(8, "http_response", {
    ...callFields(3, 2),
    response: { model: "demo-model", choices: [] },
    latency_seconds: 0.97,
    cost_usd: null,
  }),
  ev(9, "rule_observation", {
    action_id: "sort-submit",
    decision: "sorted_by_license_then_name",
    reason: "observation matches expected ordering",
    enforcing: false,
    queries: 1,
    shared_with_guard: false,
    action_sha256: hash("9"),
  }),
  ev(10, "rule_dispatch", {
    action_id: "sort-submit",
    dispatch: "confirmed",
    observed_at_unix_ms: now - 11 * 60_000,
  }),
  ev(11, "guard_read_query", {
    query_index: 1,
    http_method: "GET",
    table: "sys_user",
    filter_field: "active",
    filter_operator: "equals",
    filter_value_sha256: hash("7"),
    fields: ["name"],
  }),
  ev(12, "guard_decision", {
    guard: "offboard_unassign_before_user_delete",
    decision: "allow",
    reason: "prerequisite satisfied",
    action_sha256: hash("5"),
    button_label_sha256: hash("3"),
    visible_state_sha256: hash("e"),
    target_name_sha256: hash("f"),
  }),
  ev(13, "guard_dispatch", {
    guard: "offboard_unassign_before_user_delete",
    action_sha256: hash("5"),
    dispatch: "confirmed",
    observed_at_unix_ms: now - 10 * 60_000,
  }),
  ev(14, "http_request_prepared", {
    ...callFields(4, 3),
    provider: "openai",
    endpoint: { host: "api.example.com", path: "/v1/chat/completions" },
    source: "step",
    raw_body_ref: "requests/0004.json",
    raw_body_sha256: hash("d"),
    exposure: exposure("full", true, "full_native_block"),
    sdk_max_retries: 0,
    remaining_wall_seconds: 143.5,
  }),
  ev(15, "http_response", {
    ...callFields(4, 3),
    response: { model: "demo-model", choices: [] },
    latency_seconds: 1.33,
    cost_usd: null,
  }),
];

const offEvents: PublicEvent[] = [
  ev(0, "model_budget_started", { timing_start: iso(14), wall_seconds: 180 }),
  ev(1, "http_request_prepared", {
    ...callFields(1, 0),
    provider: "openai",
    endpoint: { host: "api.example.com", path: "/v1/chat/completions" },
    source: "step",
    raw_body_ref: "requests/0001.json",
    raw_body_sha256: hash("a"),
    exposure: exposure("absent", false, "no_snapshot"),
    sdk_max_retries: 0,
    remaining_wall_seconds: 174.4,
  }),
  ev(2, "http_response", {
    ...callFields(1, 0),
    response: { model: "demo-model", choices: [] },
    latency_seconds: 1.51,
    cost_usd: null,
  }),
  ev(3, "http_request_prepared", {
    ...callFields(2, 1),
    provider: "openai",
    endpoint: { host: "api.example.com", path: "/v1/chat/completions" },
    source: "step",
    raw_body_ref: "requests/0002.json",
    raw_body_sha256: hash("b"),
    exposure: exposure("absent", false, "no_snapshot"),
    sdk_max_retries: 0,
    remaining_wall_seconds: 166.0,
  }),
  ev(4, "http_response", {
    ...callFields(2, 1),
    response: { model: "demo-model", choices: [] },
    latency_seconds: 1.22,
    cost_usd: null,
  }),
  ev(5, "research_state_read_query", {
    table: "alm_asset",
    fields: ["sys_id", "name", "license"],
    offset: 0,
    limit: 1000,
  }),
  ev(6, "research_state_read_response", {
    table: "alm_asset",
    status_code: 200,
  }),
  ev(7, "rule_observation", {
    action_id: "sort-submit",
    decision: "sorted_by_name_only",
    reason: "license field not consulted",
    enforcing: false,
    queries: 1,
    shared_with_guard: false,
    action_sha256: hash("9"),
  }),
  ev(8, "rule_dispatch", {
    action_id: "sort-submit",
    dispatch: "confirmed",
    observed_at_unix_ms: now - 13 * 60_000,
  }),
];

const failedEvents: PublicEvent[] = [
  ev(0, "model_budget_started", { timing_start: iso(96), wall_seconds: 120 }),
  ev(1, "http_request_prepared", {
    ...callFields(1, 0),
    provider: "openai",
    endpoint: { host: "api.example.com", path: "/v1/chat/completions" },
    source: "step",
    raw_body_ref: "requests/0001.json",
    raw_body_sha256: hash("a"),
    exposure: exposure("absent", false, "no_snapshot"),
    sdk_max_retries: 0,
    remaining_wall_seconds: 118.0,
  }),
  ev(2, "http_error", {
    ...callFields(1, 0),
    error_type: "APIStatusError",
    status: 502,
  }),
  ev(3, "http_request_prepared", {
    ...callFields(2, 1),
    provider: "openai",
    endpoint: { host: "api.example.com", path: "/v1/chat/completions" },
    source: "step",
    raw_body_ref: "requests/0002.json",
    raw_body_sha256: hash("b"),
    exposure: exposure("absent", false, "no_snapshot"),
    sdk_max_retries: 0,
    remaining_wall_seconds: 96.5,
  }),
  ev(4, "budget_exceeded", {
    step_id: 1,
    step_call_ordinal: 2,
    completed_calls: 2,
    exposure: "unknown",
    exposure_reason: "not_prepared",
    reason: "calls_or_time",
  }),
];

export const demoSnapshot: KnowledgeVersion = {
  schema_version: 1,
  oku_id: OKU,
  version: 3,
  purpose: "workarena_oku_replay",
  content:
    "Order by license type, then filename. Ties go to the most recently modified file. Scope is fixed to sort-asset-list.",
  content_sha256: hash("c"),
  scope_task: "workarena.servicenow.sort-asset-list",
  placement: "language",
  lifecycle: "active",
  guard_predicate: null,
} as unknown as KnowledgeVersion;

function demoEpisode(
  runId: string,
  reward: number | null,
  available: boolean,
): Episode {
  return {
    state: "published",
    integrity: { status: "valid", reasons: [] },
    episode: {
      schema_version: 2,
      run_id: runId,
      purpose: "workarena_oku_replay",
      status: reward === null ? "budget_exceeded" : "succeeded",
      evaluation: { reward, terminated: true, truncated: false, steps: 4 },
      knowledge_selection: {
        available,
        selected: available,
        injected: available,
      },
      cost_usd: null,
      conformance: "unknown",
      conformance_reason: "not_measured",
      causal_effect: "unknown",
      causal_effect_reason: "no_valid_pair",
      paired_replay_validity: "not_applicable",
      integrity: { status: "valid", reasons: [] },
      limitations: [],
    },
  } as unknown as Episode;
}

function demoJob(summary: RunSummary): Job {
  return {
    run_id: summary.run_id,
    attempt_id: "attempt-demo",
    source: summary.source,
    status: summary.status,
    phase: summary.phase,
    created_at: summary.created_at,
    started_at: summary.created_at,
    finished_at: summary.phase === "terminal" ? summary.created_at : null,
    cancel_requested_at: null,
    result_status: summary.phase === "terminal" ? summary.status : null,
    result_reason: null,
    integrity: {
      status: "valid",
      reasons: [],
      source: "database_frozen",
      recomputed: false,
    },
    worker: {
      state: "ready",
      allow_api: false,
      heartbeat_at: null,
      reason: null,
    },
    publication_sha: hash("9"),
    integrity_provenance: "database_frozen",
    integrity_frozen_at: summary.created_at,
  } as unknown as Job;
}

/** StepView 形状与 runtime/steps.py export_steps 一致；demo 不带截图。 */
function step(id: number, action: string, reward: number | null): StepView {
  return {
    step_id: id,
    action,
    observation: `axtree snapshot for step ${id}: page body with asset table and sort controls (demo text)`,
    evaluation:
      reward === null
        ? null
        : { reward, terminated: id === 3, truncated: false },
    screenshot_artifact_id: null,
  };
}

export const demoSteps: Record<string, StepView[]> = {
  [RUN_ON]: [
    step(0, "click [button] 'Sort' (ascending)", 0),
    step(1, "fill [input] 'License Type' with 'perpetual'", 0),
    step(2, "click [button] 'Apply Sort'", 0),
    step(3, "click [button] 'Save'", 1),
  ],
  [RUN_OFF]: [
    step(0, "click [button] 'Sort' (ascending)", 0),
    step(1, "fill [input] 'Name' with 'alpha'", 0),
    step(2, "click [button] 'Apply Sort'", 0),
    step(3, "click [button] 'Save'", 1),
  ],
  [RUN_ERR]: [
    step(0, "click [a] 'Incidents'", null),
    step(1, "click [button] 'New'", null),
  ],
  [RUN_GUARD]: [
    step(0, "click [a] 'Users'", 0),
    step(1, "click [button] 'Offboard'", 0),
    step(2, "click [button] 'Confirm offboard'", 1),
  ],
  [RUN_SINGLE]: [],
};

export function demoDetail(runId: string): RunDetail {
  const summary = demoRuns.find((r) => r.run_id === runId) ?? demoRuns[0];
  const events =
    runId === RUN_OFF
      ? offEvents
      : summary.status === "budget_exceeded"
        ? failedEvents
        : runId === RUN_SINGLE
          ? []
          : onEvents;
  const paired = summary.pair_id !== null;
  return {
    job: demoJob(summary),
    episode: paired
      ? demoEpisode(runId, summary.reward, summary.condition === "K-on")
      : null,
    events,
    partial: false,
    complete: true,
    cursor: null,
    steps: demoSteps[runId] ?? [],
    stepsCursor: null,
    stepsPartial: false,
    resets: 0,
    pages: 1,
    taskName: demoTasks[runId] ?? null,
    snapshot: summary.condition === "K-on" ? demoSnapshot : null,
  };
}

const side = (
  run: string,
  reward: number,
  requests: number,
  exposureConfirmed: boolean,
) => ({
  run_id: run,
  episode_sha256: hash("9"),
  config_sha256: hash("5"),
  snapshot_sha256: exposureConfirmed ? hash("c") : null,
  configuration_sha256: hash("0"),
  code_sha256: null,
  agent_configuration_sha256: hash("a"),
  upstream_identity_sha256: hash("d"),
  resources_confirmed: true,
  setup_confirmed: true,
  initially_unsolved: true,
  integrity_valid: true,
  status: "succeeded",
  evaluation: { reward, terminated: true, truncated: false, steps: 4 },
  actual_requests: requests,
  exposure_confirmed: exposureConfirmed,
  normal_native_end: true,
  state_sha256: null,
  state_truncated: false,
  initial_sort: null,
  observed_model_ids: [],
});

export const demoPair: Pair = {
  pair_id: PAIR_ID,
  comparison_type: "knowledge_on_off",
  imported_at: iso(12),
  result: {
    schema_version: 1,
    purpose: "workarena_oku_replay",
    control: side(RUN_OFF, 1, 4, false),
    treatment: side(RUN_ON, 1, 4, true),
    configuration_matched: true,
    observed_state_match: "matched",
    eligible_for_description: true,
    reasons: [],
    causal_isolation: "unverified",
    causal_effect: "unknown",
    governance_state: "WATCH",
    cost_usd: null,
    limitations: [
      "Isolation is unverified: the two runs are not replays of the same instance.",
    ],
  },
  provenance: {
    kind: "genuine_derived_pair_result_not_raw_episode",
    source_phase: "research",
    execution_commit: hash("a").slice(0, 40),
    source_pair_sha256: hash("7"),
    source_pair_bytes: 48213,
    source_integrity: "valid",
    raw_episodes_included: false,
    raw_transfer_status: "withheld",
    causal_isolation: "unverified",
    causal_effect: "unknown",
    promotion: "withheld",
    validated_golden_cases: 0,
  },
  import_integrity: {
    status: "valid",
    result_sha256: hash("2"),
    result_bytes: 18211,
    provenance_sha256: hash("9"),
    provenance_bytes: 4021,
  },
  control: {
    run_id: RUN_OFF,
    knowledge_enabled: false,
    state: "verified",
    integrity: { status: "valid", reasons: [] },
    episode_url: "https://evidence.example/imported/eb71/episode.json",
  },
  treatment: {
    run_id: RUN_ON,
    knowledge_enabled: true,
    state: "verified",
    integrity: { status: "valid", reasons: [] },
    episode_url: "https://evidence.example/imported/5a6c/episode.json",
  },
} as unknown as Pair;

export const demoVersions: Version[] = [
  {
    knowledge: {
      ...demoSnapshot,
      version: 1,
      lifecycle: "retired",
      content: "Order by license, then name.",
      content_sha256: hash("1"),
    },
    registered_at: iso(60 * 24 * 41),
  },
  {
    knowledge: {
      ...demoSnapshot,
      version: 2,
      lifecycle: "retired",
      content:
        "Added duplicate-name handling, but left the sort direction unspecified.",
      content_sha256: hash("2"),
    },
    registered_at: iso(60 * 24 * 25),
  },
  {
    knowledge: demoSnapshot,
    registered_at: iso(60 * 24 * 4),
  },
] as unknown as Version[];

export const demoDecision: Decision = {
  decision_id: DEC_REJECT,
  oku_id: OKU,
  created_at: iso(11),
  request: {
    operation_id: DEC_REJECT,
    action: "reject",
    actor: "researcher",
    reason:
      "Isolation is unverified; the evidence does not support activation.",
    expected_revision: 11,
    candidate_id: CAND_1,
    target_version: null,
    basis: "withhold",
    validation_id: null,
  },
  previous_version: 3,
  selected_version: 3,
  resulting_revision: 11,
} as unknown as Decision;

export const demoDecisions: Decision[] = [
  demoDecision,
  {
    ...demoDecision,
    decision_id: DEC_INIT,
    created_at: iso(60 * 24 * 4),
    request: {
      operation_id: DEC_INIT,
      action: "initialize",
      actor: "researcher",
      reason: "Selected v3 as the first active version.",
      expected_revision: 0,
      candidate_id: null,
      target_version: 3,
      basis: "baseline_selection",
      validation_id: null,
    },
    previous_version: null,
    selected_version: 3,
    resulting_revision: 1,
  } as unknown as Decision,
];

/** ActiveSelection 的 decision 必须是当前生效指针的收据；reject 不能作为指针决定。 */
export const demoActive: ActiveSelection = {
  pointer: {
    oku_id: OKU,
    version: 3,
    content_sha256: demoSnapshot.content_sha256,
    revision: 1,
    decision_id: DEC_INIT,
  },
  knowledge: demoSnapshot,
  decision: demoDecisions[1],
} as unknown as ActiveSelection;

const rationale = (index: number, code: string, text: string) => ({
  sentence_index: index,
  reason_code: code,
  rationale: text,
  evidence: [
    {
      side: "treatment",
      request_call_id: 2,
      step_id: 1,
      step_call_ordinal: 1,
      artifact: null,
      event: null,
    },
  ],
});

export const demoCandidates: Candidate[] = [
  {
    candidate_id: CAND_1,
    created_at: iso(30),
    proposal: {
      draft: {
        source: {
          oku_id: OKU,
          version: 3,
          purpose: "workarena_oku_replay",
          scope_task: "workarena.servicenow.sort-asset-list",
          content_sha256: demoSnapshot.content_sha256,
        },
        scope_task: "workarena.servicenow.sort-asset-list",
        target_content:
          "Order by license type, then filename. Ties go to the most recently modified file. Scope is fixed to sort-asset-list.",
        target_content_sha256: demoSnapshot.content_sha256,
        rationales: [
          rationale(
            0,
            "unsupported_by_pair",
            "The pair covers only the fixed-order pilot run. The ascending/descending extension has no independent evidence.",
          ),
        ],
        status: "draft_unvalidated",
      },
      pair_id: PAIR_ID,
      research_evidence_ids: [],
      policy_id: null,
      target_placement: "language",
      target_lifecycle: "active",
      target_guard_predicate: null,
      migrated_guidance: null,
      generation_method: "diagnosis_draft",
      generation_author: null,
    },
    status: "pending",
    target_version: null,
    decision_id: null,
    evidence_status: "pair_reference_only",
    validation_status: "insufficient_evidence",
    validation_id: null,
  },
  {
    candidate_id: CAND_2,
    created_at: iso(58),
    proposal: {
      draft: {
        source: {
          oku_id: OKU,
          version: 2,
          purpose: "workarena_oku_replay",
          scope_task: "workarena.servicenow.sort-asset-list",
          content_sha256: hash("2"),
        },
        scope_task: "workarena.servicenow.sort-asset-list",
        target_content:
          "Check that the license field is not empty before submission.",
        target_content_sha256: hash("e"),
        rationales: [
          rationale(
            0,
            "behavior_contradicted",
            "The engineering smoke run contradicts this line for duplicate-name ordering.",
          ),
        ],
        status: "draft_unvalidated",
      },
      pair_id: PAIR_ID,
      research_evidence_ids: [],
      policy_id: null,
      target_placement: "language",
      target_lifecycle: "active",
      target_guard_predicate: null,
      migrated_guidance: null,
      generation_method: "human_authored",
      generation_author: "researcher",
    },
    status: "rejected",
    target_version: null,
    decision_id: DEC_REJECT,
    evidence_status: "engineering_only",
    validation_status: "failed",
    validation_id: null,
  },
] as unknown as Candidate[];
