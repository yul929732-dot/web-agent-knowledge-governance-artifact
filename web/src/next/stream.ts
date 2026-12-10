import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import {
  emptyDetail,
  fetchEpisode,
  fetchEventPage,
  fetchJob,
  fetchRunArtifacts,
  fetchStepPage,
  terminal,
  type DTO,
  type EventPage,
  type PublicEvent,
  type RunDetail,
  type StepView,
} from "./api";

/** 读取失败的占位 key，由界面层翻译；避免 hook 内部依赖语言状态。 */
export const STREAM_ERROR_KEY = "stream.readFailed";

/**
 * 事件流读取。
 *
 * 后端语义（app.py `lines()`）：
 * - 每页最多 50 行且 256KiB，`limit` 参数无效；
 * - `next_cursor` 只在「本页非 partial 且还有剩余」时签发；
 * - `partial=true` 可能是尾行没写完，也可能是 episode 仍为 pending；
 * - 游标绑定 run_id:attempt_id:stream 与已消费前缀的 sha256，文件变了就 409 reset_required。
 *
 * 因此：partial 时不推进游标，下一轮从上一个好游标重读，再按 offset 去重。
 * 终态作业也要读完整条流（imported run 可能远超单轮 20 页），读完才停。
 */

/** 单轮最多追 20 页，避免异常流把浏览器拖死；剩余交给下一轮。 */
const MAX_PAGES_PER_TICK = 20;
const POLL_MS = 3000;

type StreamStore = {
  detail: RunDetail;
  /** offset → 事件 的增量索引，避免每页全量重建。 */
  index: Map<number, PublicEvent>;
  /** step_id → StepView 的增量索引。 */
  stepIndex: Map<number, StepView>;
  /** steps 流是否已读到末尾（读不到 steps.jsonl 也算读完，只是空）。 */
  stepsComplete: boolean;
  /** 防止手动 refresh 与在途轮询并发拉取。 */
  inFlight: boolean;
};

function newStore(): StreamStore {
  return {
    detail: { ...emptyDetail },
    index: new Map(),
    stepIndex: new Map(),
    stepsComplete: false,
    inFlight: false,
  };
}

export function mergeEvents(
  prev: PublicEvent[],
  incoming: PublicEvent[],
  index?: Map<number, PublicEvent>,
): PublicEvent[] {
  if (incoming.length === 0) return prev;
  const map = index ?? new Map();
  if (!index) for (const e of prev) map.set(e.offset, e);
  for (const e of incoming) map.set(e.offset, e);
  return [...map.values()].sort((a, b) => a.offset - b.offset);
}

export function nextCursor(
  cursor: string | null,
  page: EventPage,
): string | null {
  if (page.partial) return cursor;
  return page.next_cursor ?? cursor;
}

export function reducePage(detail: RunDetail, page: EventPage): RunDetail {
  const events = mergeEvents(detail.events, page.items);
  const cursor = nextCursor(detail.cursor, page);
  return {
    ...detail,
    events,
    cursor,
    partial: page.partial,
    complete: !page.partial && !page.next_cursor,
    pages: detail.pages + 1,
  };
}

function reducePageInto(store: StreamStore, page: EventPage): StreamStore {
  const events = mergeEvents(store.detail.events, page.items, store.index);
  const cursor = nextCursor(store.detail.cursor, page);
  return {
    ...store,
    detail: {
      ...store.detail,
      events,
      cursor,
      partial: page.partial,
      complete: !page.partial && !page.next_cursor,
      pages: store.detail.pages + 1,
    },
  };
}

function reduceStepPageInto(
  store: StreamStore,
  page: DTO<"StepPage">,
): StreamStore {
  for (const step of page.items) store.stepIndex.set(step.step_id, step);
  return {
    ...store,
    detail: {
      ...store.detail,
      steps: [...store.stepIndex.values()].sort(
        (a, b) => a.step_id - b.step_id,
      ),
      stepsCursor: page.partial
        ? store.detail.stepsCursor
        : (page.next_cursor ?? store.detail.stepsCursor),
      stepsPartial: page.partial,
    },
    stepsComplete: !page.partial && !page.next_cursor,
  };
}

export function useRunStream(
  runId: string | null,
  tick: number,
): { detail: RunDetail | null; error: string | null; refresh: () => void } {
  const [detail, setDetail] = useState<RunDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const store = useRef<StreamStore>(newStore());

  const kick = useRef<(() => void) | null>(null);
  useEffect(() => {
    if (!runId) {
      setDetail(null);
      kick.current = null;
      return;
    }
    let alive = true;
    let timer: number | null = null;
    store.current = newStore();
    setDetail(null);
    setError(null);

    const commit = (next: StreamStore) => {
      store.current = next;
      if (alive) setDetail(next.detail);
    };

    const drain = async (signal?: AbortSignal) => {
      for (let i = 0; i < MAX_PAGES_PER_TICK; i += 1) {
        const page = await fetchEventPage(
          runId,
          store.current.detail.cursor,
          signal,
        );
        if (!alive) return;
        commit(reducePageInto(store.current, page));
        // partial 时游标不推进，继续追只会重读同一页，必须停下等下一轮。
        if (page.partial || !page.next_cursor || page.items.length === 0)
          return;
      }
    };

    const drainSteps = async (signal?: AbortSignal) => {
      for (
        let i = 0;
        i < MAX_PAGES_PER_TICK && !store.current.stepsComplete;
        i += 1
      ) {
        const page = await fetchStepPage(
          runId,
          store.current.detail.stepsCursor,
          signal,
        );
        if (!alive) return;
        commit(reduceStepPageInto(store.current, page));
        if (page.partial || !page.next_cursor || page.items.length === 0)
          return;
      }
    };

    const load = async () => {
      if (store.current.inFlight || !alive) return;
      store.current.inFlight = true;
      try {
        const [job, episode] = await Promise.all([
          fetchJob(runId),
          fetchEpisode(runId),
        ]);
        if (!alive) return;
        commit({
          ...store.current,
          detail: { ...store.current.detail, job, episode },
        });
        const artifacts = await fetchRunArtifacts(runId, episode);
        if (!alive) return;
        commit({
          ...store.current,
          detail: {
            ...store.current.detail,
            taskName:
              artifacts.config?.task_name ?? store.current.detail.taskName,
            snapshot: artifacts.snapshot ?? store.current.detail.snapshot,
          },
        });
        await drain();
        if (!alive) return;
        try {
          await drainSteps();
        } catch {
          // steps 是补充证据（部分运行没有 steps.jsonl）；失败不影响事件流，停止重试。
          if (alive) commit({ ...store.current, stepsComplete: true });
        }
        if (!alive) return;
        setError(null);
        const current = store.current.detail;
        const running = current.job ? !terminal(current.job) : true;
        // 运行中持续轮询；已终态但流没读完整的（imported 大运行）继续追页。
        if (
          (running || !current.complete || !store.current.stepsComplete) &&
          alive
        ) {
          timer = window.setTimeout(() => void load(), POLL_MS);
        }
      } catch (e) {
        if (!alive) return;
        if (e instanceof ApiError && e.code === "reset_required") {
          // 流被截断或 attempt 变了：丢弃已读内容，从头重读，并记录重置次数。
          const resets = store.current.detail.resets + 1;
          commit({ ...newStore(), detail: { ...emptyDetail, resets } });
          timer = window.setTimeout(() => void load(), POLL_MS);
          return;
        }
        setError(e instanceof Error ? e.message : STREAM_ERROR_KEY);
        // 已经读到内容时按瞬时故障处理，保留数据并自动重试；首屏失败交给用户点重试。
        if (store.current.detail.events.length > 0 && alive) {
          timer = window.setTimeout(() => void load(), POLL_MS * 2);
        }
      } finally {
        store.current.inFlight = false;
      }
    };

    void load();
    kick.current = () => void load();
    return () => {
      alive = false;
      if (timer) window.clearTimeout(timer);
    };
  }, [runId, tick]);

  /** 手动重试：不重置已读内容，从当前游标继续追一轮。 */
  const refresh = useCallback(() => {
    setError(null);
    kick.current?.();
  }, []);

  return { detail, error, refresh };
}
