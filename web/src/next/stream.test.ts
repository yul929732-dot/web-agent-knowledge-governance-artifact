import test from "node:test";
import assert from "node:assert/strict";
import { mergeEvents, nextCursor, reducePage } from "./stream";
import { emptyDetail, type EventPage, type PublicEvent } from "./api";

const ev = (offset: number): PublicEvent => ({
  offset,
  data: { event: "step" },
});

const page = (
  items: PublicEvent[],
  next: string | null,
  partial = false,
): EventPage =>
  ({
    items,
    next_cursor: next,
    partial,
    integrity: { status: "valid", reasons: [] },
  }) as EventPage;

test("按 offset 去重并排序，重读同一页不会翻倍", () => {
  const prev = [ev(0), ev(10), ev(20)];
  const once = mergeEvents(prev, [ev(20), ev(30)]);
  assert.deepEqual(
    once.map((e) => e.offset),
    [0, 10, 20, 30],
  );
  const twice = mergeEvents(once, [ev(20), ev(30)]);
  assert.deepEqual(
    twice.map((e) => e.offset),
    [0, 10, 20, 30],
  );
});

test("空页保持原数组引用，避免无谓重渲染", () => {
  const prev = [ev(0)];
  assert.equal(mergeEvents(prev, []), prev);
});

test("partial=true 时不推进游标", () => {
  assert.equal(
    nextCursor("cursor-a", page([ev(1)], "cursor-b", true)),
    "cursor-a",
  );
});

test("非 partial 时推进到 next_cursor", () => {
  assert.equal(nextCursor("cursor-a", page([ev(1)], "cursor-b")), "cursor-b");
});

test("非 partial 且没有 next_cursor 时保留旧游标，不从零重读", () => {
  assert.equal(nextCursor("cursor-a", page([ev(1)], null)), "cursor-a");
});

test("reducePage 在流末尾标记 complete", () => {
  const next = reducePage({ ...emptyDetail }, page([ev(0)], null));
  assert.equal(next.complete, true);
  assert.equal(next.partial, false);
  assert.equal(next.pages, 1);
});

test("reducePage 在 partial 时不 complete", () => {
  const next = reducePage({ ...emptyDetail }, page([ev(0)], null, true));
  assert.equal(next.complete, false);
  assert.equal(next.partial, true);
});

test("连续两页累计事件且页数递增", () => {
  const first = reducePage({ ...emptyDetail }, page([ev(0)], "c1"));
  const second = reducePage(first, page([ev(1), ev(2)], null));
  assert.deepEqual(
    second.events.map((e) => e.offset),
    [0, 1, 2],
  );
  assert.equal(second.pages, 2);
  assert.equal(second.complete, true);
});
