import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { Ban, ChevronRight, Maximize2 } from "./icons";
import type { Span, SpanKind } from "./model";
import { cn } from "./ui";
import { useT, type Key } from "../i18n";

const KIND_COLOR: Record<SpanKind, string> = {
  step: "var(--app-unknown)",
  request: "var(--app-accent)",
  response: "var(--app-ok)",
  query: "var(--app-unknown)",
  check: "var(--app-accent-soft)",
};

const KIND_LABEL: Record<SpanKind, Key> = {
  step: "trace.kind.step",
  request: "trace.kind.request",
  response: "trace.kind.response",
  query: "trace.kind.query",
  check: "trace.kind.check",
};

export type Win = { start: number; end: number };

const matches = (s: Span, q: string) =>
  (s.label + " " + s.detail + " " + s.meta.map((m) => m.join(" ")).join(" "))
    .toLowerCase()
    .includes(q);

export function Trace({
  spans,
  total,
  win,
  onWin,
  selectedId,
  onSelect,
  partial,
  collapsed,
  onToggle,
  live = false,
}: {
  spans: Span[];
  total: number;
  win: Win;
  /** null 表示复位到完整窗口。 */
  onWin: (w: Win | null) => void;
  selectedId: string | null;
  onSelect: (id: string) => void;
  partial: boolean;
  collapsed: Set<string>;
  onToggle: (id: string) => void;
  live?: boolean;
}) {
  const t = useT();
  const reduce = useReducedMotion();
  const [hover, setHover] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [errorsOnly, setErrorsOnly] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  const [following, setFollowing] = useState(true);

  const size = Math.max(win.end - win.start, 1);
  const narrowed = win.start > 0 || win.end < total;

  const childrenOf = useCallback(
    (id: string) => spans.filter((s) => s.parentId === id),
    [spans],
  );

  const matched = useMemo(() => {
    const q = query.trim().toLowerCase();
    return spans.filter((s) => {
      if (errorsOnly) {
        const blocked =
          s.status === "blocked" ||
          (s.depth === 0 &&
            childrenOf(s.id).some((c) => c.status === "blocked"));
        if (!blocked) return false;
      }
      if (!q) return true;
      return (
        matches(s, q) ||
        (s.depth === 0 && childrenOf(s.id).some((c) => matches(c, q)))
      );
    });
  }, [spans, query, errorsOnly, childrenOf]);

  const visible = useMemo(
    () =>
      matched.filter((s) => {
        if (s.depth === 0) return true;
        return !(s.parentId && collapsed.has(s.parentId));
      }),
    [matched, collapsed],
  );

  const hiddenCount = spans.length - visible.length;
  const lastId = spans.at(-1)?.id ?? null;
  const ticks = useMemo(
    () =>
      Array.from({ length: 5 }, (_, i) =>
        Math.round(win.start + (i * size) / 4),
      ),
    [win.start, size],
  );

  const select = useCallback((id: string) => onSelect(id), [onSelect]);

  // 实时跟随：运行中且用户没有向上翻时，新事件保持在视野内。
  const count = spans.length;
  useEffect(() => {
    if (!live || !following || count === 0) return;
    const box = scrollRef.current;
    if (box) box.scrollTop = box.scrollHeight;
  }, [count, live, following]);

  const onKeyDown = (e: React.KeyboardEvent) => {
    const idx = visible.findIndex((s) => s.id === selectedId);
    const current = idx === -1 ? null : visible[idx];
    const move = (next: number) => {
      const clamped = Math.min(Math.max(next, 0), visible.length - 1);
      select(visible[clamped].id);
    };
    switch (e.key) {
      case "ArrowDown":
        e.preventDefault();
        move((idx === -1 ? -1 : idx) + 1);
        return;
      case "ArrowUp":
        e.preventDefault();
        move((idx === -1 ? 1 : idx) - 1);
        return;
      case "Home":
        e.preventDefault();
        move(0);
        return;
      case "End":
        e.preventDefault();
        move(visible.length - 1);
        return;
      case "Enter":
      case " ":
        if (current) {
          e.preventDefault();
          select(current.id);
        }
        return;
      case "ArrowRight":
        if (current?.depth === 0 && collapsed.has(current.id)) {
          e.preventDefault();
          onToggle(current.id);
        }
        return;
      case "ArrowLeft":
        if (current?.depth === 0 && !collapsed.has(current.id)) {
          e.preventDefault();
          onToggle(current.id);
        }
        return;
      default:
    }
  };

  return (
    <section className="flex min-h-0 flex-1 flex-col gap-3">
      <header className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <h2 className="text-[11px] tracking-[0.14em] text-[color:var(--app-faint)]">
          TRACE
        </h2>
        <div className="flex items-center gap-3.5">
          {(
            ["step", "request", "response", "query", "check"] as SpanKind[]
          ).map((kind) => (
            <span key={kind} className="flex items-center gap-1.5">
              <span
                className="block h-[7px] w-[7px] rounded-[2px]"
                style={{ background: KIND_COLOR[kind] }}
              />
              <span
                className="whitespace-nowrap text-[10px]"
                style={{ color: "var(--app-dim)" }}
              >
                {t(KIND_LABEL[kind])}
              </span>
            </span>
          ))}
          <span className="flex items-center gap-1.5">
            <span
              className="block h-[7px] w-[7px] rounded-[2px]"
              style={{
                border: "1px dashed var(--app-line)",
                background: "transparent",
              }}
            />
            <span
              className="whitespace-nowrap text-[10px]"
              style={{ color: "var(--app-faint)" }}
            >
              {t("trace.notMeasured")}
            </span>
          </span>
        </div>
        <div className="ml-auto flex items-center gap-3">
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={t("trace.search")}
            aria-label={t("trace.search")}
            className="num h-[24px] w-[128px] rounded-[6px] px-2 text-[10px] outline-none"
            style={{
              background: "var(--app-track)",
              color: "var(--app-text)",
              border: "1px solid var(--app-line-soft)",
            }}
          />
          <button
            type="button"
            onClick={() => setErrorsOnly((v) => !v)}
            aria-pressed={errorsOnly}
            className="flex items-center gap-1 whitespace-nowrap rounded-[6px] px-1.5 py-1 text-[10px] transition-colors"
            style={{
              color: errorsOnly ? "var(--app-bad)" : "var(--app-faint)",
              border: errorsOnly
                ? "1px solid color-mix(in oklab, var(--app-bad) 45%, transparent)"
                : "1px solid transparent",
            }}
          >
            <Ban size={11} strokeWidth={1.8} />
            {t("trace.errorsOnly")}
          </button>
          {partial || live ? (
            <span className="flex items-center gap-1.5" role="status">
              <motion.span
                className="pulse-dot block h-[6px] w-[6px] rounded-full"
                style={{ background: "var(--app-accent)" }}
                animate={reduce ? undefined : { opacity: [1, 0.45, 1] }}
                transition={{
                  duration: 2.2,
                  repeat: Infinity,
                  ease: "easeInOut",
                }}
              />
              <span
                className="whitespace-nowrap text-[10px]"
                style={{ color: "var(--app-dim)" }}
              >
                {live ? t("trace.running") : t("trace.receiving")}
              </span>
            </span>
          ) : null}
          <span
            className="num text-[10px]"
            style={{ color: "var(--app-faint)" }}
          >
            SPANS {spans.length}
          </span>
          <span
            className="num text-[10px]"
            style={{ color: "var(--app-faint)" }}
          >
            INDEX {win.start}–{Math.max(win.end - 1, win.start)}
          </span>
        </div>
      </header>

      <Overview
        spans={spans}
        total={total}
        win={win}
        onWin={onWin}
        narrowed={narrowed}
      />

      <div
        className="flex items-center gap-2 pl-[calc(300px+16px)]"
        aria-hidden
      >
        {ticks.map((t, i) => (
          <span
            key={`${t}-${i}`}
            className="num text-[9px]"
            style={{
              color: "var(--app-faint)",
              flex: i === 0 || i === ticks.length - 1 ? "none" : 1,
              textAlign: i === ticks.length - 1 ? "right" : "left",
            }}
          >
            {t}
          </span>
        ))}
      </div>

      <div
        ref={scrollRef}
        onScroll={(e) => {
          const box = e.currentTarget;
          setFollowing(
            box.scrollHeight - box.scrollTop - box.clientHeight < 48,
          );
        }}
        className="inset-panel min-h-0 flex-1 overflow-y-auto px-3 py-2.5"
        style={{
          maskImage:
            "linear-gradient(to bottom, transparent 0, #000 2px, #000 calc(100% - 24px), transparent 100%)",
          WebkitMaskImage:
            "linear-gradient(to bottom, transparent 0, #000 2px, #000 calc(100% - 24px), transparent 100%)",
        }}
      >
        <ul
          role="tree"
          tabIndex={0}
          onKeyDown={onKeyDown}
          aria-label={t("trace.treeAria")}
          aria-activedescendant={selectedId ?? undefined}
          className="-mx-2 flex flex-col rounded-[4px] outline-none"
        >
          {visible.map((span, rowIndex) => {
            const selected = span.id === selectedId;
            const emphasised = (live && span.id === lastId) || selected;
            const isParent = span.depth === 0;
            const left = ((span.start - win.start) / size) * 100;
            const width = (span.width / size) * 100;
            const clippedLeft = Math.max(left, 0);
            const clippedWidth =
              Math.min(left + Math.max(width, 2.1), 100) - clippedLeft;
            if (clippedWidth <= 0) return null;

            // 分段条：组头行按子事件着色（DSH/Kobra 瀑布的单行分段条处理）。
            // 段间防重叠钳制 + 去圆角，读作一条分段带，而不是堆叠的药丸。
            const segments = isParent
              ? (() => {
                  const raw = childrenOf(span.id)
                    .map((c) => {
                      const left = ((c.start - win.start) / size) * 100;
                      const width = (c.width / size) * 100;
                      return {
                        id: c.id,
                        left,
                        width: Math.max(width, 0.8),
                        color:
                          c.status === "unknown"
                            ? "transparent"
                            : KIND_COLOR[c.kind],
                        dashed: c.status === "unknown",
                      };
                    })
                    .filter((s) => s.left < 100 && s.left + s.width > 0)
                    .sort((a, b) => a.left - b.left);
                  return raw
                    .map((seg, i) => {
                      const next = raw[i + 1];
                      const cap = next
                        ? Math.max(next.left - seg.left, 0)
                        : 100 - seg.left;
                      const left = Math.max(seg.left, 0);
                      return { ...seg, left, width: Math.min(seg.width, cap) };
                    })
                    .filter((s) => s.width > 0.2);
                })()
              : [];

            return (
              <motion.li
                key={span.id}
                id={span.id}
                role="treeitem"
                aria-level={span.depth + 1}
                aria-selected={selected}
                aria-expanded={isParent ? !collapsed.has(span.id) : undefined}
                onMouseEnter={() => setHover(span.id)}
                onMouseLeave={() => setHover(null)}
                className="relative"
                initial={reduce ? false : { opacity: 0, x: -4 }}
                animate={{ opacity: 1, x: 0 }}
                transition={{
                  duration: 0.26,
                  delay: reduce ? 0 : Math.min(rowIndex * 0.014, 0.4),
                  ease: [0.22, 0.61, 0.36, 1],
                }}
              >
                <div
                  onClick={() => select(span.id)}
                  className="grid w-full cursor-pointer grid-cols-[300px_1fr] items-center gap-4 rounded-[4px] px-2 py-0 text-left transition-colors duration-150"
                  style={{
                    height: isParent ? 34 : 26,
                    background: selected
                      ? "var(--app-track)"
                      : hover === span.id
                        ? "color-mix(in oklab, var(--app-track) 55%, transparent)"
                        : "transparent",
                  }}
                >
                  <span className="flex min-w-0 items-center gap-2">
                    <span
                      className="flex w-3 shrink-0 items-center justify-center"
                      style={{ marginLeft: span.depth * 14 }}
                    >
                      {isParent ? (
                        <button
                          type="button"
                          tabIndex={-1}
                          aria-label={
                            collapsed.has(span.id)
                              ? t("trace.expand", { label: span.label })
                              : t("trace.collapse", { label: span.label })
                          }
                          onClick={(e) => {
                            e.stopPropagation();
                            onToggle(span.id);
                          }}
                          className="flex h-4 w-4 items-center justify-center rounded-[3px]"
                        >
                          <motion.span
                            animate={{
                              rotate: collapsed.has(span.id) ? 0 : 90,
                            }}
                            transition={{
                              type: "spring",
                              stiffness: 500,
                              damping: 30,
                            }}
                            style={{ display: "flex" }}
                          >
                            <ChevronRight
                              size={11}
                              strokeWidth={1.8}
                              color="var(--app-faint)"
                            />
                          </motion.span>
                        </button>
                      ) : (
                        <span
                          className="block h-[3px] w-[3px] rounded-full"
                          style={{ background: "var(--app-line)" }}
                        />
                      )}
                    </span>
                    <span
                      className={cn(
                        "num truncate text-[11px] transition-colors",
                      )}
                      style={{
                        color:
                          isParent || selected || hover === span.id
                            ? "var(--app-text)"
                            : "var(--app-dim)",
                        fontWeight: isParent ? 500 : 400,
                        textShadow:
                          hover === span.id && !reduce
                            ? "0 0 12px var(--app-glow)"
                            : undefined,
                      }}
                    >
                      {span.label}
                    </span>
                    {span.detail ? (
                      <span
                        className="num truncate text-[10px]"
                        style={{ color: "var(--app-faint)" }}
                      >
                        {span.detail}
                      </span>
                    ) : null}
                    {span.status === "blocked" ? (
                      <span
                        className="ml-1 shrink-0 rounded-[2px] px-1 text-[9px]"
                        style={{
                          color: "var(--app-bad)",
                          border:
                            "1px solid color-mix(in oklab, var(--app-bad) 45%, transparent)",
                        }}
                      >
                        {t("trace.failed")}
                      </span>
                    ) : null}
                  </span>

                  <span
                    className="relative flex h-full items-center"
                    aria-hidden
                  >
                    <span
                      className="absolute inset-x-0 top-1/2 h-px -translate-y-1/2"
                      style={{
                        background: "var(--app-line-soft)",
                        opacity: isParent ? 0 : 1,
                      }}
                    />
                    {isParent && segments.length > 0 ? (
                      segments.map((seg, si) => (
                        <motion.span
                          key={seg.id}
                          className="absolute top-1/2 h-[8px] -translate-y-1/2"
                          style={{
                            left: `${seg.left}%`,
                            borderRadius: 1,
                            background: seg.color,
                            border: seg.dashed
                              ? "1px dashed var(--app-line)"
                              : undefined,
                          }}
                          initial={reduce ? false : { width: 0, opacity: 0 }}
                          animate={{ width: `${seg.width}%`, opacity: 1 }}
                          transition={{
                            type: "spring",
                            stiffness: 150,
                            damping: 24,
                            mass: 0.9,
                            delay: reduce ? 0 : si * 0.03,
                          }}
                        >
                          {emphasised &&
                          !reduce &&
                          si === segments.length - 1 ? (
                            <motion.span
                              className="absolute inset-y-0"
                              style={{
                                background:
                                  "linear-gradient(90deg, transparent, rgba(255,255,255,.26), transparent)",
                                borderRadius: 3,
                              }}
                              initial={{ left: "-70%", opacity: 0 }}
                              animate={{ left: "170%", opacity: [0, 1, 1, 0] }}
                              transition={{
                                duration: 2.4,
                                times: [0, 0.25, 0.75, 1],
                                repeat: Infinity,
                                ease: [0.4, 0, 0.6, 1],
                              }}
                            />
                          ) : null}
                        </motion.span>
                      ))
                    ) : (
                      <motion.span
                        className="absolute top-1/2 h-[8px] -translate-y-1/2"
                        style={{
                          left: `${clippedLeft}%`,
                          borderRadius: 2,
                          background:
                            span.status === "unknown"
                              ? "transparent"
                              : KIND_COLOR[span.kind],
                          border:
                            span.status === "unknown"
                              ? "1px dashed var(--app-line)"
                              : undefined,
                          opacity: isParent ? 0.5 : 1,
                        }}
                        initial={reduce ? false : { width: 0, opacity: 0 }}
                        animate={{ width: `${clippedWidth}%`, opacity: 1 }}
                        transition={{
                          type: "spring",
                          stiffness: 150,
                          damping: 24,
                          mass: 0.9,
                        }}
                      >
                        {emphasised && !reduce ? (
                          <motion.span
                            className="absolute inset-y-0"
                            style={{
                              background:
                                "linear-gradient(90deg, transparent, rgba(255,255,255,.26), transparent)",
                              borderRadius: 2,
                            }}
                            initial={{ left: "-70%", opacity: 0 }}
                            animate={{ left: "170%", opacity: [0, 1, 1, 0] }}
                            transition={{
                              duration: 2.4,
                              times: [0, 0.25, 0.75, 1],
                              repeat: Infinity,
                              ease: [0.4, 0, 0.6, 1],
                            }}
                          />
                        ) : null}
                      </motion.span>
                    )}
                  </span>
                </div>
                {selected ? (
                  <motion.span
                    layoutId="trace-cursor"
                    className="absolute left-0 top-0 h-full w-[2px]"
                    style={{ background: "var(--app-accent)" }}
                    transition={{ type: "spring", stiffness: 460, damping: 38 }}
                  />
                ) : null}
              </motion.li>
            );
          })}
        </ul>

        <AnimatePresence initial={false}>
          {hiddenCount > 0 ? (
            <motion.p
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              className="num pl-[316px] text-[9px]"
              style={{ color: "var(--app-faint)" }}
            >
              {t("trace.hidden", { n: hiddenCount })}
            </motion.p>
          ) : null}
        </AnimatePresence>
      </div>
    </section>
  );
}

/** 三车道总览（input/model/tools 语义：步骤、模型调用、工具查询判定），拖拽框选缩放。 */
function Overview({
  spans,
  total,
  win,
  onWin,
  narrowed,
}: {
  spans: Span[];
  total: number;
  win: Win;
  onWin: (w: Win | null) => void;
  narrowed: boolean;
}) {
  const t = useT();
  const reduce = useReducedMotion();
  const ref = useRef<HTMLDivElement>(null);
  const [drag, setDrag] = useState<{ a: number; b: number } | null>(null);

  const lanes: Array<{
    key: string;
    label: Key;
    test: (s: Span) => boolean;
  }> = [
    { key: "steps", label: "trace.lane.steps", test: (s) => s.depth === 0 },
    {
      key: "model",
      label: "trace.lane.model",
      test: (s) => s.kind === "request" || s.kind === "response",
    },
    {
      key: "tools",
      label: "trace.lane.tools",
      test: (s) => s.kind === "query" || s.kind === "check",
    },
  ];

  const toIndex = (clientX: number) => {
    const box = ref.current?.getBoundingClientRect();
    if (!box) return 0;
    const ratio = Math.min(Math.max((clientX - box.left) / box.width, 0), 1);
    return Math.round(ratio * total);
  };

  const commit = (a: number, b: number) => {
    const lo = Math.min(a, b);
    const hi = Math.max(a, b);
    if (hi - lo < 2) return;
    onWin({ start: lo, end: hi });
  };

  const nudge = (dx: number) => {
    const size = win.end - win.start;
    const start = Math.min(
      Math.max(win.start + dx, 0),
      Math.max(total - size, 0),
    );
    onWin({ start, end: start + size });
  };

  const zoomBy = (factor: number) => {
    const size = win.end - win.start;
    const next = Math.min(Math.max(Math.round(size * factor), 2), total);
    const center = (win.start + win.end) / 2;
    const start = Math.min(
      Math.max(Math.round(center - next / 2), 0),
      total - next,
    );
    onWin(next >= total ? null : { start, end: start + next });
  };

  return (
    <div className="grid grid-cols-[300px_1fr_auto] items-center gap-4">
      {/* 车道标签：说明三条车道各自是什么，不是无名色块 */}
      <div className="flex flex-col gap-[3px] py-1 pl-2">
        {lanes.map((lane) => (
          <span
            key={lane.key}
            className="num h-[8px] text-[9px] leading-[8px]"
            style={{ color: "var(--app-faint)" }}
          >
            {t(lane.label)}
          </span>
        ))}
      </div>
      <div
        ref={ref}
        role="slider"
        tabIndex={0}
        aria-label={t("trace.windowAria")}
        aria-valuemin={0}
        aria-valuemax={total}
        aria-valuenow={win.start}
        aria-valuetext={t("trace.windowValue", {
          start: win.start,
          end: win.end,
        })}
        className="relative flex flex-1 cursor-crosshair select-none flex-col gap-[3px] rounded-[4px] p-1 outline-none"
        style={{ background: "var(--app-track)" }}
        onPointerDown={(e) => {
          e.currentTarget.setPointerCapture(e.pointerId);
          const i = toIndex(e.clientX);
          setDrag({ a: i, b: i });
        }}
        onPointerMove={(e) => {
          if (!drag) return;
          setDrag({ a: drag.a, b: toIndex(e.clientX) });
        }}
        onPointerUp={() => {
          if (drag) commit(drag.a, drag.b);
          setDrag(null);
        }}
        onDoubleClick={() => onWin(null)}
        onKeyDown={(e) => {
          if (e.key === "ArrowLeft") {
            e.preventDefault();
            nudge(-1);
          } else if (e.key === "ArrowRight") {
            e.preventDefault();
            nudge(1);
          } else if (e.key === "+" || e.key === "=") {
            e.preventDefault();
            zoomBy(0.5);
          } else if (e.key === "-") {
            e.preventDefault();
            zoomBy(2);
          } else if (e.key === "0") {
            e.preventDefault();
            onWin(null);
          }
        }}
        title={t("trace.zoomTitle")}
      >
        {lanes.map((lane) => (
          <div key={lane.key} className="relative h-[8px] rounded-[2px]">
            {spans.filter(lane.test).map((s, i) => {
              const left = (s.start / total) * 100;
              const width = Math.max((s.width / total) * 100, 0.35);
              return (
                <motion.span
                  key={s.id}
                  className="absolute inset-y-0"
                  style={{
                    left: `${left}%`,
                    width: `${width}%`,
                    background:
                      s.status === "unknown"
                        ? "var(--app-line)"
                        : KIND_COLOR[s.kind],
                    opacity: s.depth === 0 ? 0.5 : 0.92,
                    borderRadius: 1,
                    transformOrigin: "left center",
                  }}
                  initial={reduce ? false : { scaleX: 0, opacity: 0 }}
                  animate={{ scaleX: 1, opacity: s.depth === 0 ? 0.5 : 0.92 }}
                  transition={{
                    duration: 0.42,
                    delay: Math.min(i * 0.006, 0.3),
                    ease: [0.22, 0.61, 0.36, 1],
                  }}
                />
              );
            })}
          </div>
        ))}

        <span
          className="pointer-events-none absolute inset-y-0 rounded-[3px]"
          style={{
            left: `${(win.start / total) * 100}%`,
            width: `${((win.end - win.start) / total) * 100}%`,
            border: narrowed
              ? "1px solid var(--app-accent)"
              : "1px solid transparent",
            background: narrowed
              ? "color-mix(in oklab, var(--app-accent) 8%, transparent)"
              : "transparent",
          }}
        />
        {drag ? (
          <span
            className="pointer-events-none absolute inset-y-0"
            style={{
              left: `${(Math.min(drag.a, drag.b) / total) * 100}%`,
              width: `${(Math.abs(drag.b - drag.a) / total) * 100}%`,
              background:
                "color-mix(in oklab, var(--app-accent) 22%, transparent)",
            }}
          />
        ) : null}
      </div>

      <button
        type="button"
        onClick={() => onWin(null)}
        className={cn(
          "flex items-center gap-1 text-[10px] transition-opacity",
          narrowed ? "opacity-100" : "pointer-events-none opacity-0",
        )}
        style={{ color: "var(--app-faint)" }}
      >
        <Maximize2 size={10} strokeWidth={1.8} />
        {t("trace.reset")}
      </button>
    </div>
  );
}
