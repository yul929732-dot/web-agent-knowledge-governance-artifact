import type { ReactNode } from "react";
import { motion, useReducedMotion } from "motion/react";
import { AlertTriangle, Ban, CircleSlash, Inbox, RotateCw } from "./icons";
import { Rule } from "./ui";
import { useT, type Key } from "../i18n";
import { REQUEST_FAILED_KEY } from "../api/client";
import { GOVERNANCE_ERROR_KEY } from "./useGovernance";

/* ── 加载中 ───────────────────────────────────────────── */

export function Skeleton({ rows = 7 }: { rows?: number }) {
  const t = useT();
  const reduce = useReducedMotion();
  return (
    <div
      className="flex flex-col gap-3 py-2"
      aria-busy="true"
      aria-live="polite"
    >
      <span className="label">LOADING</span>
      {Array.from({ length: rows }).map((_, i) => (
        <motion.div
          key={i}
          className="flex items-center gap-4"
          initial={false}
          animate={reduce ? undefined : { opacity: [0.55, 1, 0.55] }}
          transition={{
            duration: 2.6,
            repeat: Infinity,
            delay: i * 0.12,
            ease: "easeInOut",
          }}
        >
          <span
            className="shimmer h-[8px] rounded-[2px]"
            style={{ width: 120 + ((i * 37) % 90) }}
          />
          <span
            className="shimmer h-[6px] flex-1 rounded-[2px]"
            style={{ maxWidth: `${30 + ((i * 13) % 40)}%` }}
          />
        </motion.div>
      ))}
      <span
        className="num pt-1 text-[10px]"
        style={{ color: "var(--app-faint)" }}
      >
        {t("states.loading")}
      </span>
    </div>
  );
}

/* ── 空态 ─────────────────────────────────────────────── */

export function EmptyRuns({ onRetry }: { onRetry?: () => void }) {
  const t = useT();
  return (
    <div className="flex max-w-[560px] flex-col gap-3 py-12">
      <motion.span
        style={{ display: "inline-flex" }}
        animate={{ opacity: [0.55, 1, 0.55], y: [0, -1.5, 0] }}
        transition={{ duration: 3.4, repeat: Infinity, ease: "easeInOut" }}
      >
        <Inbox size={18} strokeWidth={1.4} color="var(--app-faint)" />
      </motion.span>
      <span className="text-[17px] leading-snug">
        {t("states.empty.title")}
      </span>
      <p className="prose text-[12px]">{t("states.empty.body")}</p>
      <span className="num text-[10px]" style={{ color: "var(--app-faint)" }}>
        GET /api/v1/jobs → {"{ items: [] }"}
      </span>
      {onRetry ? (
        <button
          type="button"
          onClick={onRetry}
          className="mt-1 flex w-fit items-center gap-1.5 rounded-[4px] px-2.5 py-1 text-[11px]"
          style={{
            border: "1px solid var(--app-line)",
            color: "var(--app-dim)",
          }}
        >
          <RotateCw size={11} strokeWidth={1.8} />
          {t("states.reload")}
        </button>
      ) : null}
    </div>
  );
}

/* ── 失败 ─────────────────────────────────────────────── */

export function ErrorState({
  message,
  requestId,
  onRetry,
}: {
  message: string;
  requestId?: string | null;
  onRetry?: () => void;
}) {
  const t = useT();
  const text =
    message === REQUEST_FAILED_KEY
      ? t("client.requestFailed")
      : message === GOVERNANCE_ERROR_KEY
        ? t("governance.readFailed")
        : message;
  return (
    <div className="flex max-w-[620px] flex-col gap-3 py-10">
      <AlertTriangle size={18} strokeWidth={1.4} color="var(--app-bad)" />
      <span className="text-[17px] leading-snug">
        {t("states.error.title")}
      </span>
      <p className="prose text-[12px]">{text}</p>
      <div className="flex flex-wrap items-center gap-4">
        {requestId ? (
          <span
            className="num text-[10px]"
            style={{ color: "var(--app-faint)" }}
          >
            request {requestId}
          </span>
        ) : null}
        <span className="num text-[10px]" style={{ color: "var(--app-faint)" }}>
          {t("states.error.note")}
        </span>
      </div>
      {onRetry ? (
        <button
          type="button"
          onClick={onRetry}
          className="mt-1 flex w-fit items-center gap-1.5 rounded-[4px] px-2.5 py-1 text-[11px]"
          style={{
            border: "1px solid var(--app-line)",
            color: "var(--app-dim)",
          }}
        >
          <RotateCw size={11} strokeWidth={1.8} />
          {t("run.retryNow")}
        </button>
      ) : null}
    </div>
  );
}

/* ── 预算耗尽 / 证据不足 ───────────────────────────────── */

export function BudgetBanner({
  completed,
  reason,
}: {
  completed?: number | null;
  reason?: string | null;
}) {
  const t = useT();
  const cause: Key | null =
    reason === "calls_or_time"
      ? "states.budget.calls"
      : reason === "request_bytes"
        ? "states.budget.bytes"
        : null;
  const causeText = cause ? t(cause) : (reason ?? "unknown");
  return (
    <div
      className="flex items-center gap-3 px-3 py-2"
      style={{
        borderTop:
          "1px solid color-mix(in oklab, var(--app-warn) 45%, transparent)",
        borderBottom:
          "1px solid color-mix(in oklab, var(--app-warn) 45%, transparent)",
        background: "color-mix(in oklab, var(--app-warn) 7%, transparent)",
      }}
    >
      <Ban size={13} strokeWidth={1.6} color="var(--app-warn)" />
      <span className="flex flex-col gap-0.5">
        <span className="text-[12px]" style={{ color: "var(--app-text)" }}>
          budget_exceeded
          {completed !== null && completed !== undefined
            ? t("states.budget.after", { n: completed })
            : ""}
        </span>
        <span className="text-[11px]" style={{ color: "var(--app-dim)" }}>
          {t("states.budget.reason", { cause: causeText })}
        </span>
      </span>
    </div>
  );
}

export function InsufficientNote() {
  const t = useT();
  return (
    <div className="flex items-start gap-2.5 pt-1">
      <CircleSlash size={13} strokeWidth={1.6} color="var(--app-unknown)" />
      <p
        className="max-w-[640px] text-[12px] leading-[1.7]"
        style={{ color: "var(--app-dim)" }}
      >
        {t("states.insufficient")}
      </p>
    </div>
  );
}

/* ── 状态陈列（演示用深链 #states） ───────────────────── */

export function StateGallery() {
  const t = useT();
  const items: Array<{ id: string; name: Key; body: ReactNode }> = [
    { id: "01", name: "states.gallery.empty", body: <EmptyRuns /> },
    {
      id: "02",
      name: "states.gallery.loading",
      body: <Skeleton rows={5} />,
    },
    {
      id: "03",
      name: "states.gallery.error",
      body: (
        <ErrorState
          message={t("states.gallery.errorMessage")}
          requestId="req-7f21c0de"
        />
      ),
    },
    {
      id: "04",
      name: "states.gallery.budget",
      body: <BudgetBanner completed={2} reason="calls_or_time" />,
    },
    {
      id: "05",
      name: "states.gallery.insufficient",
      body: <InsufficientNote />,
    },
  ];
  return (
    <section className="flex flex-col gap-6">
      <header className="flex flex-col gap-2">
        <h1 className="text-[26px] font-medium leading-tight">
          {t("states.gallery.title")}
        </h1>
        <p className="prose text-[13px]">{t("states.gallery.body")}</p>
      </header>
      <div className="columns-2 gap-x-12">
        {items.map((it) => (
          <div key={it.id} className="mb-8 flex break-inside-avoid flex-col">
            <div className="flex items-baseline gap-3 pb-2">
              <span
                className="num text-[10px]"
                style={{ color: "var(--app-faint)" }}
              >
                {it.id}
              </span>
              <span
                className="text-[13px]"
                style={{ color: "var(--app-text)" }}
              >
                {t(it.name)}
              </span>
            </div>
            <Rule soft />
            <div className="-mx-1 py-4">{it.body}</div>
          </div>
        ))}
      </div>
    </section>
  );
}
