import assert from "node:assert/strict";
import test from "node:test";
import { buildTrace, diagnose, exposureSummary } from "./model";
import type { Episode, PublicEvent } from "./api";

const ev = (offset: number, data: Record<string, unknown>): PublicEvent => ({
  offset,
  data,
});

const call = (offset: number, callId: number, stepId: number) =>
  ev(offset, {
    event: "http_request_prepared",
    call_id: callId,
    step_id: stepId,
    step_call_ordinal: 1,
    adapter_attempt: 1,
    transport_attempt: null,
    exposure: {
      prepared_presence: stepId === 0 ? "full" : "absent",
      reason: "demo",
    },
  });

const respond = (
  offset: number,
  callId: number,
  stepId: number,
  latency = 1.2,
) =>
  ev(offset, {
    event: "http_response",
    call_id: callId,
    step_id: stepId,
    response: { model: "demo-model" },
    latency_seconds: latency,
    cost_usd: null,
  });

const run: PublicEvent[] = [
  ev(0, {
    event: "model_budget_started",
    timing_start: "t",
    wall_seconds: 180,
  }),
  call(1, 1, 0),
  respond(2, 1, 0),
  call(3, 2, 1),
  ev(4, {
    event: "http_error",
    call_id: 2,
    step_id: 1,
    error_type: "APIStatusError",
    status: 502,
  }),
];

test("空事件流不制造假 span", () => {
  const t = buildTrace([]);
  assert.equal(t.spans.length, 0);
  assert.equal(t.total, 1);
});

test("分组由事件自带的 step_id 派生，宽度覆盖到下一个组开始", () => {
  const t = buildTrace(run);
  const g0 = t.spans.find((s) => s.id === "g0");
  const g1 = t.spans.find((s) => s.id === "g1");
  assert.ok(g0 && g1, "应存在两个由 step_id 派生的组头");
  assert.equal(g0.label, "step 0");
  assert.equal(g0.start, 1);
  assert.equal(g0.width, 2);
  assert.equal(g1.start, 3);
  assert.equal(g1.width, 2);
  assert.equal(g1.meta[0][0], "step_id");
  assert.equal(g1.meta[0][1], "1");
});

test("子事件 parentId 指向所属组，无 step_id 的事件归入当前打开的组", () => {
  const t = buildTrace(run);
  const prepared = t.spans.find((s) => s.id === "e1")!;
  const error = t.spans.find((s) => s.id === "e4")!;
  assert.equal(prepared.parentId, "g0");
  assert.equal(prepared.depth, 1);
  assert.equal(error.parentId, "g1");
  // budget 事件没有 step_id，也没有前置组，保持顶层行
  const budget = t.spans.find((s) => s.id === "e0")!;
  assert.equal(budget.parentId, null);
  assert.equal(budget.depth, 0);
});

test("http_error 标记 blocked，detail 携带真实 status", () => {
  const t = buildTrace(run);
  const err = t.spans.find((s) => s.id === "e4")!;
  assert.equal(err.status, "blocked");
  assert.equal(err.detail, "502");
});

test("latency_seconds 是真实测量值，cost_usd 是 schema 固定 null", () => {
  const t = buildTrace(run);
  const response = t.spans.find((s) => s.id === "e2")!;
  const meta = Object.fromEntries(response.meta);
  assert.equal(meta.latency_seconds, "1.2");
  assert.equal(meta.cost_usd, "null");
});

test("未知事件类型保留原名并降级", () => {
  const t = buildTrace([ev(0, { event: "some_future_event", x: 1 })]);
  assert.deepEqual(t.unknownTypes, ["some_future_event"]);
  assert.equal(t.spans[0].label, "some_future_event");
  assert.equal(t.spans[0].raw.x, 1);
});

test("原始记录原样保留，便于检查器展示", () => {
  const t = buildTrace(run);
  const response = t.spans.find((s) => s.id === "e2")!;
  assert.equal(response.raw.call_id, 1);
  assert.deepEqual(response.raw.response, { model: "demo-model" });
});

test("暴露汇总：全部同值显示该值，混合显示 mixed 与分桶", () => {
  const events: PublicEvent[] = [call(0, 1, 0), call(1, 2, 1)];
  assert.equal(exposureSummary(events).value, "mixed (absent 1/full 1)");
  const single: PublicEvent[] = [call(0, 1, 0)];
  assert.equal(exposureSummary(single).value, "full");
});

test("暴露汇总：没有请求就没有证据", () => {
  const s = exposureSummary([]);
  assert.equal(s.value, "unknown");
  assert.equal(s.state, "unknown");
});

test("四问：暴露来自逐请求汇总，可用性只由选择集记录决定", () => {
  const q = diagnose(run, null);
  assert.equal(q[0].state, "unknown");
  assert.equal(q[0].value, "unknown");
  assert.equal(q[1].state, "recorded");
  assert.equal(q[1].value, "mixed (absent 1/full 1)");
  assert.equal(diagnose(run, true)[0].valueKey, "diag.available.present");
  assert.equal(diagnose(run, false)[0].valueKey, "diag.available.absent");
});

test("四问：conformance 与 causal_effect 读 episode 真实值", () => {
  const episode = {
    state: "published",
    integrity: { status: "valid", reasons: [] },
    episode: {
      conformance: "unknown",
      conformance_reason: "not_measured",
      causal_effect: "unknown",
      causal_effect_reason: "no_valid_pair",
    },
  } as unknown as Episode;
  const q = diagnose(run, true, episode);
  assert.equal(q[2].value, "unknown");
  assert.equal(q[2].state, "unknown");
  assert.equal(q[3].value, "unknown (no_valid_pair)");
  assert.equal(q[3].state, "unknown");
});

test("四问：没有暴露记录的运行保持 unknown，不臆造 absent", () => {
  const q = diagnose([ev(0, { event: "rule_dispatch", action_id: "a" })]);
  assert.equal(q[1].value, "unknown");
  assert.equal(q[1].state, "unknown");
});
