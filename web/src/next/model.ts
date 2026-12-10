import type { Episode, PublicEvent, StepView } from "./api";
import type { Key } from "../i18n";

export type SpanStatus = "ok" | "unknown" | "blocked";
export type SpanKind = "step" | "request" | "response" | "query" | "check";

export type Span = {
  id: string;
  offset: number;
  label: string;
  detail: string;
  kind: SpanKind;
  status: SpanStatus;
  depth: number;
  start: number;
  width: number;
  meta: Array<[string, string]>;
  raw: Record<string, unknown>;
  parentId: string | null;
};

const str = (v: unknown, fallback = "") =>
  typeof v === "string" ? v : typeof v === "number" ? String(v) : fallback;

/**
 * 后端真实写入的事件类型（runtime/chat_completions.py、guard.py、research_state.py）。
 * 认不出的类型一律降级成 unknown 槽位并保留原始名，前端不发明事件。
 */
const KNOWN: Record<
  string,
  { kind: SpanKind; label: string; status: SpanStatus }
> = {
  http_request_prepared: { kind: "request", label: "request", status: "ok" },
  http_response: { kind: "response", label: "response", status: "ok" },
  http_error: { kind: "response", label: "http_error", status: "blocked" },
  model_budget_started: { kind: "query", label: "budget", status: "ok" },
  budget_exceeded: {
    kind: "query",
    label: "budget_exceeded",
    status: "blocked",
  },
  guard_read_query: { kind: "query", label: "guard_read", status: "ok" },
  rule_read_query: { kind: "query", label: "rule_read", status: "ok" },
  guard_decision: { kind: "check", label: "guard_decision", status: "ok" },
  guard_dispatch: { kind: "check", label: "guard_dispatch", status: "ok" },
  rule_observation: { kind: "check", label: "rule_observation", status: "ok" },
  rule_dispatch: { kind: "check", label: "rule_dispatch", status: "ok" },
  research_state_read_query: {
    kind: "query",
    label: "state_read",
    status: "ok",
  },
  research_state_read_response: {
    kind: "check",
    label: "state_response",
    status: "ok",
  },
};

const RESPONSE_META_HINTS = ["latency_seconds", "cost_usd", "server_received"];

/** http_request_prepared 里的 exposure 记录（ExposureRecord dump）。 */
function exposureOf(event: PublicEvent): Record<string, unknown> | null {
  const raw = (event.data as Record<string, unknown>).exposure;
  return raw && typeof raw === "object"
    ? (raw as Record<string, unknown>)
    : null;
}

export type ExposureSummary = {
  /** run 级别汇总值：单一枚举值、mixed，或 unknown（无请求）。 */
  value: string;
  state: "recorded" | "unknown";
  /** 按 prepared_presence 分桶计数；空对象表示没有任何暴露记录。 */
  counts: Record<string, number>;
};

/**
 * 暴露只有逐请求的记录（每次 http_request_prepared 带一份 ExposureRecord）。
 * run 级别由前端汇总：全部同值显示该值，混合显示 mixed 及分桶，绝不只取第一条。
 */
export function exposureSummary(events: PublicEvent[]): ExposureSummary {
  const counts: Record<string, number> = {};
  for (const event of events) {
    if (str(event.data.event) !== "http_request_prepared") continue;
    const exposure = exposureOf(event);
    const presence = str(exposure?.prepared_presence, "");
    if (!["full", "partial", "absent", "unknown"].includes(presence)) continue;
    counts[presence] = (counts[presence] ?? 0) + 1;
  }
  const keys = Object.keys(counts);
  if (keys.length === 0) {
    return { value: "unknown", state: "unknown", counts };
  }
  if (keys.length === 1) {
    return { value: keys[0], state: "recorded", counts };
  }
  const breakdown = keys
    .sort()
    .map((k) => `${k} ${counts[k]}`)
    .join("/");
  return { value: `mixed (${breakdown})`, state: "recorded", counts };
}

/**
 * 事件 → 轨道。
 * 分组只由事件自带的 step_id 派生（call 类事件都带 step_id；不带的事件归入
 * 当前打开的分组，这是展示性归类，meta 里仍是原始字段）。没有 step_id 前缀
 * 的事件作为顶层行。后端没有 step 事件；组头的具体内容来自 /runs/{id}/steps
 * 的 StepView（action / evaluation / 截图），读不到就只显示 step_id，不编造。
 */
export function buildTrace(
  events: PublicEvent[],
  steps: StepView[] = [],
): {
  spans: Span[];
  total: number;
  unknownTypes: string[];
} {
  const unknown = new Set<string>();
  const total = Math.max(events.length, 1);
  const stepById = new Map(steps.map((s) => [s.step_id, s]));
  const clip = (text: string, head = 46) =>
    text.length > head ? `${text.slice(0, head)}…` : text;

  // 第一遍：确定每个事件归属的组（step_id 或 null）与组内顺序。
  type Row = {
    event: PublicEvent;
    type: string;
    stepId: string | null;
    index: number;
  };
  const rows: Row[] = [];
  const groupOrder: string[] = [];
  const groupStart = new Map<string, number>();
  let currentGroup: string | null = null;

  events.forEach((event, index) => {
    const type = str(event.data.event, "event");
    const stepIdRaw = event.data.step_id;
    const stepId =
      stepIdRaw === null || stepIdRaw === undefined || stepIdRaw === ""
        ? null
        : String(stepIdRaw);
    if (stepId !== null) {
      if (!groupStart.has(stepId)) {
        groupStart.set(stepId, index);
        groupOrder.push(stepId);
      }
      currentGroup = stepId;
    }
    rows.push({ event, type, stepId: stepId ?? currentGroup, index });
  });

  // 组的 start/width：从组首事件到下一个组开始之前。
  const groupRange = new Map<string, { start: number; end: number }>();
  groupOrder.forEach((id, i) => {
    const start = groupStart.get(id)!;
    const nextStart =
      i + 1 < groupOrder.length ? groupStart.get(groupOrder[i + 1])! : total;
    groupRange.set(id, { start, end: nextStart });
  });

  const spans: Span[] = [];
  // 组头行：内容来自 StepView（真实读取），没有 StepView 就只有 step_id。
  for (const id of groupOrder) {
    const range = groupRange.get(id)!;
    const step = stepById.get(Number(id));
    const first = rows.find((r) => r.stepId === id)!;
    const known = KNOWN[first.type];
    const meta: Array<[string, string]> = [["step_id", id]];
    let detail = "";
    let raw: Record<string, unknown> = { step_id: id };
    if (step) {
      if (step.action) {
        meta.push(["action", clip(step.action)]);
        detail = clip(step.action);
      }
      const evaluation = step.evaluation;
      if (evaluation) {
        meta.push([
          "evaluation",
          `reward=${evaluation.reward ?? "null"} terminated=${evaluation.terminated ?? "null"} truncated=${evaluation.truncated ?? "null"}`,
        ]);
      }
      if (step.screenshot_artifact_id) {
        meta.push(["screenshot", step.screenshot_artifact_id]);
      }
      raw = step as unknown as Record<string, unknown>;
    }
    spans.push({
      id: `g${id}`,
      offset: first.event.offset,
      label: `step ${id}`,
      detail,
      kind: "step",
      status: known?.status ?? "unknown",
      depth: 0,
      start: range.start,
      width: Math.max(range.end - range.start, 1),
      meta,
      raw,
      parentId: null,
    });
  }

  for (const row of rows) {
    const known = KNOWN[row.type];
    if (!known) unknown.add(row.type);
    const kind = known?.kind ?? "check";
    const meta: Array<[string, string]> = [["event", row.type]];
    const callId = str(row.event.data.call_id);
    const stepId = str(row.event.data.step_id);
    if (callId) meta.push(["call_id", callId]);
    if (stepId) meta.push(["step_id", stepId]);
    for (const [key, value] of Object.entries(row.event.data)) {
      if (["event", "call_id", "step_id"].includes(key)) continue;
      if (RESPONSE_META_HINTS.includes(key)) {
        // latency_seconds 是真实测量值；cost_usd/server_received 是 schema 固定 null/unknown。
        meta.push([
          key,
          key === "cost_usd"
            ? "null"
            : str(value, JSON.stringify(value)) || "unknown",
        ]);
        continue;
      }
      const nested = value !== null && typeof value === "object";
      meta.push([
        key,
        nested ? JSON.stringify(value) : str(value, JSON.stringify(value)),
      ]);
    }

    const status: SpanStatus = known?.status ?? "unknown";
    const parentId = row.stepId !== null ? `g${row.stepId}` : null;
    const presence =
      row.type === "http_request_prepared"
        ? str(exposureOf(row.event)?.prepared_presence, "")
        : "";
    const detail = presence
      ? presence
      : str(
          row.event.data.reason ??
            row.event.data.decision ??
            row.event.data.dispatch ??
            row.event.data.status ??
            row.event.data.status_code ??
            "",
        );

    spans.push({
      id: `e${row.event.offset}`,
      offset: row.event.offset,
      label: known?.label ?? row.type,
      detail,
      kind,
      status,
      depth: parentId ? 1 : 0,
      // start/width 用事件自身位置；有组头时子事件贴着组头
      start: row.index,
      width: 1,
      meta,
      raw: row.event.data,
      parentId,
    });
  }

  return { spans, total, unknownTypes: [...unknown] };
}

export type Question = {
  key: "availability" | "exposure" | "conformance" | "causal";
  label: Key;
  field: string;
  value: string;
  valueKey?: Key;
  state: "recorded" | "unknown" | "na";
  note: Key;
};

/**
 * 四问。缺证据的一律不给结论，也不做推断。
 * 可用性：episode.knowledge_selection.available；暴露：逐请求 prepared_presence 汇总；
 * 行为一致性：episode.conformance（schema 常量 unknown）；因果效应：episode.causal_effect。
 */
export function diagnose(
  events: PublicEvent[],
  knowledgeAvailable: boolean | null = null,
  episode: Episode | null = null,
): Question[] {
  const exposure = exposureSummary(events);
  const doc = episode?.episode ?? null;
  const conformance = str(doc?.conformance, "unknown");
  const causal = str(doc?.causal_effect, "unknown");
  const causalReason = str(doc?.causal_effect_reason, "");
  return [
    {
      key: "availability",
      label: "diag.availability",
      field: "knowledge_selection.available",
      value: knowledgeAvailable === null ? "unknown" : "",
      valueKey:
        knowledgeAvailable === null
          ? undefined
          : knowledgeAvailable
            ? "diag.available.present"
            : "diag.available.absent",
      state: knowledgeAvailable === null ? "unknown" : "recorded",
      note:
        knowledgeAvailable === null
          ? "diag.note.unpublished"
          : "diag.note.selection",
    },
    {
      key: "exposure",
      label: "diag.exposure",
      field: "request.exposure.prepared_presence",
      value: exposure.value,
      state: exposure.state,
      note:
        exposure.state === "unknown"
          ? "diag.note.noExposure"
          : Object.keys(exposure.counts).length > 1
            ? "diag.note.mixed"
            : "diag.note.summary",
    },
    {
      key: "conformance",
      label: "diag.conformance",
      field: "episode.conformance",
      value: conformance,
      state: conformance === "unknown" ? "unknown" : "recorded",
      note: "diag.note.notMeasured",
    },
    {
      key: "causal",
      label: "diag.causal",
      field: "episode.causal_effect",
      value: causalReason ? `${causal} (${causalReason})` : causal,
      state: causal === "unknown" ? "unknown" : "recorded",
      note: "diag.note.isolation",
    },
  ];
}
