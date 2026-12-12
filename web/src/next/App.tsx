import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { RotateCw } from "./icons";
import {
  availabilityOf,
  fetchHealth,
  fetchPairs,
  fetchRuns,
  indexPairs,
  relative,
  rewardOf,
  shortId,
  terminal,
  toSummary,
  type Job,
  type Pair,
  type RunSummary,
} from "./api";
import { artifactUrl } from "../api/client";
import { demoDetail, demoPair, demoRuns } from "./demo";
import { buildTrace, diagnose, exposureSummary } from "./model";
import { STREAM_ERROR_KEY, useRunStream } from "./stream";
import { useGovernance } from "./useGovernance";
import { Trace, type Win } from "./Trace";
import { Rule, Mark, Stat, Empty, MagnetButton } from "./ui";
import { PairView, PolicyView, KnowledgeView, ReviewView } from "./Panels";
import { pluralKey, useLang, useT, type Key } from "../i18n";
import {
  BudgetBanner,
  EmptyRuns,
  ErrorState,
  InsufficientNote,
  Skeleton,
  StateGallery,
} from "./States";

function preferredRun(list: RunSummary[]) {
  const want = new URLSearchParams(window.location.search).get("run");
  if (!want) return null;
  const hit = list.find((r) => r.run_id.startsWith(want));
  return hit?.run_id ?? null;
}

type View = "run" | "pair" | "policy" | "knowledge" | "review" | "states";
const VIEWS: View[] = [
  "run",
  "pair",
  "policy",
  "knowledge",
  "review",
  "states",
];

const NAV: Array<{ id: View; label: Key; hint: Key }> = [
  { id: "run", label: "nav.run.label", hint: "nav.run.hint" },
  { id: "pair", label: "nav.pair.label", hint: "nav.pair.hint" },
  { id: "policy", label: "nav.policy.label", hint: "nav.policy.hint" },
  { id: "knowledge", label: "nav.knowledge.label", hint: "nav.knowledge.hint" },
  { id: "review", label: "nav.review.label", hint: "nav.review.hint" },
];

const BAD = new Set([
  "task_failed",
  "error",
  "budget_exceeded",
  "cancelled",
  "interrupted",
]);

export default function App() {
  const t = useT();
  const { lang } = useLang();
  const localizeError = (message: string | null) =>
    message === STREAM_ERROR_KEY ? t("stream.readFailed") : message;
  const [mode, setMode] = useState<"loading" | "live" | "demo">("loading");
  const [material, setMaterial] = useState<"graphite" | "aqua">("graphite");
  const [jobs, setJobs] = useState<Job[]>([]);
  const [pairs, setPairs] = useState<Pair[]>([]);
  const [runId, setRunId] = useState<string | null>(null);
  const [view, setViewState] = useState<View>(() => {
    const h = window.location.hash.slice(1) as View;
    return VIEWS.includes(h) ? h : "run";
  });
  const setView = (v: View) => {
    setViewState(v);
    if (window.location.hash !== `#${v}`)
      window.history.replaceState(null, "", `#${v}`);
  };
  const [selected, setSelected] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [revealed, setRevealed] = useState<number | null>(null);
  const [zoom, setZoom] = useState<Win | null>(null);
  const [tick, setTick] = useState(0);
  const [govTick, setGovTick] = useState(0);
  const retry = () => setTick((t) => t + 1);
  const retryGov = () => setGovTick((t) => t + 1);
  const replayTimer = useRef<number | null>(null);

  const runs = useMemo(() => {
    const index = indexPairs(pairs);
    return (mode === "demo" ? demoRuns : jobs).map((job) =>
      "condition" in job ? (job as RunSummary) : toSummary(job as Job, index),
    );
  }, [jobs, pairs, mode]);

  const live = useRunStream(mode === "live" ? runId : null, tick);
  const detail = useMemo(
    () => (mode === "demo" ? (runId ? demoDetail(runId) : null) : live.detail),
    [mode, runId, live.detail],
  );
  const streamError = mode === "live" ? live.error : null;
  const error =
    streamError && (!detail || detail.events.length === 0) ? streamError : null;

  const current = runs.find((r) => r.run_id === runId) ?? null;
  const pair = useMemo(() => {
    if (mode === "demo") return demoPair;
    if (!pairs.length) return null;
    return (
      pairs.find(
        (p) =>
          p.result.control.run_id === runId ||
          p.result.treatment?.run_id === runId,
      ) ?? pairs[0]
    );
  }, [pairs, mode, runId]);

  const gov = useGovernance(mode, detail?.snapshot?.oku_id ?? null, govTick);

  const budget = useMemo(() => {
    const hit = detail?.events.find(
      (e) => (e.data as Record<string, unknown>).event === "budget_exceeded",
    );
    if (!hit) return null;
    const data = hit.data as Record<string, unknown>;
    return {
      completed:
        typeof data.completed_calls === "number" ? data.completed_calls : null,
      reason: typeof data.reason === "string" ? data.reason : null,
    };
  }, [detail]);
  const exposure = useMemo(
    () => exposureSummary(detail?.events ?? []),
    [detail],
  );

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        await fetchHealth();
        const [list, ps] = await Promise.all([
          fetchRuns(),
          fetchPairs().catch(() => [] as Pair[]),
        ]);
        if (!alive) return;
        setMode("live");
        setJobs(list);
        setPairs(ps);
        setRunId(
          preferredRun(list.map((j) => toSummary(j, indexPairs(ps)))) ??
            list[0]?.run_id ??
            null,
        );
      } catch {
        if (!alive) return;
        setMode("demo");
        setRunId(preferredRun(demoRuns) ?? demoRuns[0].run_id);
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    const onHash = () => {
      const h = window.location.hash.slice(1) as View;
      if (VIEWS.includes(h)) setViewState(h);
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  const events = detail?.events;
  const steps = detail?.steps;
  const trace = useMemo(
    () => buildTrace(events ?? [], steps ?? []),
    [events, steps],
  );
  const questions = useMemo(
    () =>
      diagnose(
        detail?.events ?? [],
        availabilityOf(detail),
        detail?.episode ?? null,
      ),
    [detail],
  );

  const spans = useMemo(() => {
    if (revealed == null) return trace.spans;
    return trace.spans.slice(0, revealed);
  }, [trace.spans, revealed]);

  const win: Win = zoom ?? { start: 0, end: Math.max(trace.total, 1) };
  const selectedSpan = spans.find((s) => s.id === selected) ?? null;

  const replay = useCallback(() => {
    setRevealed(0);
    setSelected(null);
    let i = 0;
    const step = () => {
      i += 1;
      setRevealed(i);
      if (i < trace.spans.length) {
        replayTimer.current = window.setTimeout(step, 110);
      } else {
        setRevealed(null);
      }
    };
    if (replayTimer.current) window.clearTimeout(replayTimer.current);
    step();
  }, [trace.spans.length]);

  useEffect(
    () => () => {
      if (replayTimer.current) window.clearTimeout(replayTimer.current);
    },
    [],
  );

  const toggle = useCallback((id: string) => {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const stats = useMemo(() => {
    const groups = trace.spans.filter((s) => s.kind === "step").length;
    const calls = trace.spans.filter((s) => s.kind === "request").length;
    // STEPS 用 StepView 数量（真实端点），读不到时退回事件派生的组数并标注
    const steps = detail?.steps.length ?? groups;
    return {
      steps,
      calls,
      presence: exposure.value,
      exposureState: exposure.state,
      stepsDerived: !detail?.steps.length && groups > 0,
    };
  }, [trace.spans, exposure, detail]);

  const running = detail?.job ? !terminal(detail.job) : false;

  return (
    <div
      className="wkg flex h-screen flex-col gap-2.5 overflow-hidden p-2.5"
      data-material={material}
      data-lang={lang}
    >
      <TopBar
        material={material}
        onMaterial={setMaterial}
        run={current}
        mode={mode}
        onReplay={replay}
        replaying={revealed !== null}
        progress={revealed}
        total={trace.spans.length}
      />

      <div className="flex min-h-0 flex-1 gap-2.5">
        <RunRail
          runs={runs}
          runId={runId}
          onPick={(id) => {
            setRunId(id);
            setSelected(null);
            setZoom(null);
            setView("run");
          }}
          view={view}
          onView={setView}
          mode={mode}
          pairCount={mode === "demo" ? 1 : pairs.length}
        />

        <main className="sheet flex min-w-0 flex-1 overflow-hidden">
          <div className="relative flex min-h-0 min-w-0 flex-1 flex-col gap-5 px-7 py-6 [&>*]:shrink-0">
            <AnimatePresence mode="wait">
              <motion.div
                key={view}
                initial={{ opacity: 0, y: 6 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -4 }}
                transition={{ duration: 0.22, ease: [0.22, 0.61, 0.36, 1] }}
                className={`flex min-h-0 min-w-0 flex-1 flex-col gap-5 [&>*]:shrink-0 ${view === "run" ? "overflow-hidden" : "overflow-y-auto"}`}
              >
                {mode === "loading" ? <Skeleton /> : null}

                {error ? (
                  <ErrorState
                    message={localizeError(error) ?? ""}
                    onRetry={retry}
                  />
                ) : null}

                {!error && mode === "live" && runs.length === 0 ? (
                  <EmptyRuns onRetry={retry} />
                ) : null}

                {view === "states" ? <StateGallery /> : null}

                {mode !== "loading" &&
                runs.length > 0 &&
                view === "run" &&
                !error ? (
                  <>
                    <RunHeader
                      run={current}
                      stats={stats}
                      detail={detail}
                      state={
                        pair &&
                        (pair.result.control.run_id === runId ||
                          pair.result.treatment?.run_id === runId)
                          ? pair.result.governance_state
                          : null
                      }
                    />
                    {streamError && detail ? (
                      <StreamNotice
                        message={localizeError(streamError) ?? ""}
                        onRetry={live.refresh}
                      />
                    ) : null}
                    {detail && detail.resets > 0 ? (
                      <span
                        className="num text-[10px]"
                        style={{ color: "var(--app-warn)" }}
                      >
                        {t(
                          pluralKey(
                            detail.resets,
                            "run.cursorResetOne",
                            "run.cursorResetMany",
                          ),
                          { n: detail.resets },
                        )}
                      </span>
                    ) : null}
                    {budget !== null ? (
                      <BudgetBanner
                        completed={budget.completed}
                        reason={budget.reason}
                      />
                    ) : null}
                    {trace.spans.length === 0 ? (
                      <Empty
                        title={detail ? t("run.noEvents") : t("run.reading")}
                        body={t("run.emptyBody")}
                        hint="GET /api/v1/runs/{id}/events"
                      />
                    ) : (
                      <div
                        className="flex min-h-0 flex-1 flex-col overflow-hidden"
                        style={{ flexShrink: 1 }}
                      >
                        <Trace
                          spans={spans}
                          total={trace.total}
                          win={win}
                          onWin={setZoom}
                          selectedId={selected}
                          onSelect={setSelected}
                          partial={Boolean(
                            detail?.partial || !detail?.complete,
                          )}
                          live={running}
                          collapsed={collapsed}
                          onToggle={toggle}
                        />
                      </div>
                    )}
                    <Rule soft />
                    <Diagnosis questions={questions} />
                    {exposure.state === "unknown" && detail ? (
                      <InsufficientNote />
                    ) : null}
                  </>
                ) : null}

                {view === "pair" && !error ? (
                  <PairView pair={pair} detail={detail} />
                ) : null}
                {view === "policy" && !error ? <PolicyView /> : null}
                {view === "knowledge" && !error ? (
                  <KnowledgeView
                    versions={gov.versions}
                    active={gov.active}
                    loading={gov.loading}
                    error={gov.error}
                    okuId={gov.okuId}
                    onRetry={retryGov}
                  />
                ) : null}
                {view === "review" && !error ? (
                  <ReviewView
                    active={gov.active}
                    decisions={gov.decisions}
                    candidates={gov.candidates}
                    pair={pair}
                    loading={gov.loading}
                    error={gov.error}
                    onRetry={retryGov}
                  />
                ) : null}
              </motion.div>
            </AnimatePresence>
          </div>
        </main>

        <Inspector
          span={selectedSpan}
          questions={questions}
          mode={mode}
          detail={detail}
        />
      </div>
    </div>
  );
}

function StreamNotice({
  message,
  onRetry,
}: {
  message: string;
  onRetry: () => void;
}) {
  const t = useT();
  return (
    <div
      className="flex items-center gap-3 rounded-[6px] px-3 py-2"
      style={{
        border:
          "1px solid color-mix(in oklab, var(--app-warn) 34%, transparent)",
        color: "var(--app-warn)",
      }}
      role="status"
    >
      <span className="text-[11px]">{t("run.streamInterrupted")}</span>
      <span className="num flex-1 truncate text-[10px] opacity-70">
        {message}
      </span>
      <button type="button" onClick={onRetry} className="text-[11px] underline">
        {t("run.retryNow")}
      </button>
    </div>
  );
}

function TopBar({
  material,
  onMaterial,
  run,
  mode,
  onReplay,
  replaying = false,
  progress = null,
  total = 0,
}: {
  material: "graphite" | "aqua";
  onMaterial: (m: "graphite" | "aqua") => void;
  run: RunSummary | null;
  mode: "loading" | "live" | "demo";
  onReplay: () => void;
  replaying?: boolean;
  progress?: number | null;
  total?: number;
}) {
  const t = useT();
  const { lang, setLang } = useLang();
  return (
    <header className="sheet-bar flex h-11 shrink-0 items-center gap-3 px-4">
      <span className="text-[13px] font-semibold tracking-tight">GuideKeeper</span>
      <span className="h-3.5 w-px" style={{ background: "var(--app-line)" }} />
      <span className="num text-[10px]" style={{ color: "var(--app-faint)" }}>
        operational knowledge
      </span>
      {run ? (
        <>
          <span className="num text-[11px]" style={{ color: "var(--app-dim)" }}>
            {shortId(run.run_id, 32)}
          </span>
          <span
            className="block h-[5px] w-[5px] rounded-full"
            style={{
              background:
                run.status === "succeeded"
                  ? "var(--app-ok)"
                  : BAD.has(run.status)
                    ? "var(--app-bad)"
                    : "var(--app-warn)",
            }}
          />
          <span
            className="num text-[10px]"
            style={{ color: "var(--app-faint)" }}
          >
            {run.status}
          </span>
        </>
      ) : null}

      <div className="flex-1" />

      {mode === "demo" ? (
        <span
          className="rounded-[3px] px-1.5 py-0.5 text-[9px]"
          style={{
            color: "var(--app-warn)",
            border:
              "1px solid color-mix(in oklab, var(--app-warn) 40%, transparent)",
          }}
          title={t("topbar.sampleTitle")}
        >
          {t("topbar.sample")}
        </span>
      ) : null}

      <div
        className="flex items-center gap-0.5 rounded-full p-0.5"
        style={{ background: "var(--app-track)" }}
        role="group"
        aria-label={t("lang.aria")}
      >
        {(["en", "zh"] as const).map((next) => (
          <button
            key={next}
            type="button"
            onClick={() => setLang(next)}
            aria-pressed={lang === next}
            data-allow-cjk={next === "zh" ? "" : undefined}
            className="num relative rounded-full px-2.5 py-[3px] text-[10px] tracking-[0.08em]"
            style={{
              color: lang === next ? "var(--app-text)" : "var(--app-faint)",
            }}
          >
            {lang === next ? (
              <motion.span
                layoutId="lang-thumb"
                className="absolute inset-0 rounded-full"
                style={{
                  background: "var(--app-panel-2)",
                  border: "1px solid var(--app-line-soft)",
                  boxShadow: "0 1px 3px rgba(0,0,0,0.22)",
                }}
                transition={{ type: "spring", stiffness: 420, damping: 32 }}
              />
            ) : null}
            <span className="relative">{next === "en" ? "EN" : "中"}</span>
          </button>
        ))}
      </div>

      <div
        className="flex items-center gap-0.5 rounded-full p-0.5"
        style={{ background: "var(--app-track)" }}
        role="group"
        aria-label={t("topbar.material")}
      >
        {(["graphite", "aqua"] as const).map((m) => (
          <button
            key={m}
            type="button"
            onClick={() => onMaterial(m)}
            aria-pressed={material === m}
            className="num relative rounded-full px-2.5 py-[3px] text-[10px] tracking-[0.08em]"
            style={{
              color: material === m ? "var(--app-text)" : "var(--app-faint)",
            }}
          >
            {material === m ? (
              <motion.span
                layoutId="material-thumb"
                className="absolute inset-0 rounded-full"
                style={{
                  background: "var(--app-panel-2)",
                  border: "1px solid var(--app-line-soft)",
                  boxShadow: "0 1px 3px rgba(0,0,0,0.22)",
                }}
                transition={{ type: "spring", stiffness: 420, damping: 32 }}
              />
            ) : null}
            <span className="relative">{m.toUpperCase()}</span>
          </button>
        ))}
      </div>
      <span className="h-3.5 w-px" style={{ background: "var(--app-line)" }} />
      <button
        type="button"
        onClick={onReplay}
        aria-label={t("topbar.replay")}
        className="relative flex items-center gap-1 overflow-hidden rounded-[5px] px-1.5 py-1 text-[10px] transition-opacity hover:opacity-70"
        style={{ color: replaying ? "var(--app-accent)" : "var(--app-dim)" }}
      >
        {replaying && total > 0 ? (
          <motion.span
            aria-hidden
            className="absolute inset-y-0 left-0"
            style={{
              background:
                "color-mix(in oklab, var(--app-accent) 16%, transparent)",
            }}
            animate={{
              width: `${Math.min(((progress ?? 0) / total) * 100, 100)}%`,
            }}
            transition={{ duration: 0.12, ease: "linear" }}
          />
        ) : null}
        <RotateCw
          size={11}
          strokeWidth={1.8}
          className={replaying ? "relative" : undefined}
          style={
            replaying
              ? { animation: "wkg-spin 1.1s linear infinite" }
              : undefined
          }
        />
        <span className="relative num">
          {replaying && total > 0 ? `${progress ?? 0}/${total}` : "replay"}
        </span>
      </button>
    </header>
  );
}

function RunRail({
  runs,
  runId,
  onPick,
  view,
  onView,
  mode,
  pairCount,
}: {
  runs: RunSummary[];
  runId: string | null;
  onPick: (id: string) => void;
  view: View;
  onView: (v: View) => void;
  mode: "loading" | "live" | "demo";
  pairCount: number;
}) {
  const t = useT();
  const { lang } = useLang();
  return (
    <aside
      className="sheet flex w-[212px] shrink-0 flex-col gap-1 overflow-hidden py-3.5"
      style={lang === "en" ? { width: 232 } : undefined}
    >
      <div className="flex items-center justify-between px-2.5 pb-2">
        <span className="label">RUNS</span>
        <span className="num text-[10px]" style={{ color: "var(--app-faint)" }}>
          {runs.length}
        </span>
      </div>

      <div className="flex min-h-0 flex-1 flex-col gap-px overflow-y-auto px-1.5">
        {runs.map((run) => {
          const active = run.run_id === runId && view === "run";
          return (
            <MagnetButton
              key={run.run_id}
              type="button"
              onClick={() => onPick(run.run_id)}
              aria-current={active}
              className="flex flex-col items-start gap-[3px] rounded-[5px] px-2.5 py-2 text-left transition-colors"
              style={{
                background: active ? "var(--app-track)" : "transparent",
              }}
            >
              <span className="flex w-full items-center gap-2">
                <span
                  className="num text-[11px]"
                  style={{
                    color: active ? "var(--app-accent)" : "var(--app-dim)",
                  }}
                >
                  {run.condition === "single" ? run.source : run.condition}
                </span>
                <span
                  className="num ml-auto text-[9px]"
                  style={{ color: "var(--app-faint)" }}
                >
                  {relative(run.created_at, lang)}
                </span>
              </span>
              <span
                className="num w-full truncate text-[10px]"
                style={{ color: "var(--app-dim)" }}
              >
                {shortId(run.run_id, 16)}
              </span>
              <span
                className="num text-[9px]"
                style={{
                  color: BAD.has(run.status)
                    ? "var(--app-bad)"
                    : "var(--app-faint)",
                }}
              >
                {run.status}
              </span>
            </MagnetButton>
          );
        })}
      </div>

      <nav
        className="flex shrink-0 flex-col gap-px px-1.5 pb-1 pt-2"
        aria-label={t("nav.aria")}
      >
        {NAV.map((item, i) => (
          <MagnetButton
            key={item.id}
            type="button"
            onClick={() => onView(item.id)}
            aria-current={view === item.id}
            className="flex items-center gap-2 rounded-[5px] px-2.5 py-1.5 text-left transition-colors"
            style={{
              background: view === item.id ? "var(--app-track)" : "transparent",
            }}
          >
            <span
              className="num text-[9px]"
              style={{ color: "var(--app-faint)" }}
            >
              {String(i + 1).padStart(2, "0")}
            </span>
            <span
              className="text-[11px]"
              style={{
                color: view === item.id ? "var(--app-text)" : "var(--app-dim)",
              }}
            >
              {t(item.label)}
            </span>
            <span
              className="ml-auto text-[9px]"
              style={{ color: "var(--app-faint)" }}
            >
              {t(item.hint)}
            </span>
          </MagnetButton>
        ))}
      </nav>

      <div
        className="num flex items-center justify-between px-2.5 pt-2 text-[9px]"
        style={{ color: "var(--app-faint)" }}
      >
        <span>pairs {pairCount}</span>
        <span>{mode === "live" ? "live" : "demo"}</span>
      </div>
    </aside>
  );
}

function RunHeader({
  run,
  stats,
  detail,
  state,
}: {
  run: RunSummary | null;
  stats: {
    steps: number;
    calls: number;
    presence: string;
    stepsDerived: boolean;
  };
  detail: ReturnType<typeof useRunStream>["detail"];
  state: string | null;
}) {
  const t = useT();
  const reward = rewardOf(detail, run);
  const scoped = detail ? !detail.complete || detail.stepsPartial : false;
  return (
    <section className="flex flex-col gap-4">
      <div className="flex items-baseline gap-3">
        <span
          className="text-[11px] tracking-[0.12em]"
          style={{ color: "var(--app-faint)" }}
        >
          RUN DETAIL
        </span>
        <h1
          className="text-[15px] font-medium"
          style={{ color: "var(--app-text)" }}
        >
          {detail?.taskName ?? t("run.taskUnavailable")}
        </h1>
        <span className="num text-[10px]" style={{ color: "var(--app-faint)" }}>
          {run?.phase ?? "—"}
        </span>
        <span className="flex-1" />
        {state ? (
          <span
            className="rounded-[3px] px-1.5 py-0.5 text-[9px] tracking-[0.1em]"
            style={{
              color: "var(--app-accent)",
              border:
                "1px solid color-mix(in oklab, var(--app-accent) 42%, transparent)",
            }}
          >
            {state}
          </span>
        ) : null}
      </div>

      <div className="grid grid-cols-5 gap-6">
        <Stat
          label="STEPS"
          value={stats.steps || "—"}
          hint={
            scoped
              ? t("run.partialRead")
              : stats.stepsDerived
                ? t("run.derivedFromEvents")
                : undefined
          }
        />
        <Stat
          label="REQUESTS"
          value={stats.calls || "—"}
          hint={scoped ? t("run.partialRead") : undefined}
        />
        <Stat
          label="REWARD"
          value={reward ?? "unknown"}
          tone={reward == null ? "unknown" : "text"}
        />
        <Stat
          label="EXPOSURE"
          value={stats.presence}
          tone={stats.presence === "unknown" ? "unknown" : "text"}
        />
        <Stat
          label="COST"
          value="unknown"
          tone="unknown"
          hint="cost_usd=null"
        />
      </div>
    </section>
  );
}

function Diagnosis({ questions }: { questions: ReturnType<typeof diagnose> }) {
  const t = useT();
  const { lang } = useLang();
  return (
    <section className="flex flex-col gap-1">
      <div className="flex items-center gap-3 pb-1">
        <span
          className="text-[11px] tracking-[0.12em]"
          style={{ color: "var(--app-faint)" }}
        >
          DIAGNOSIS
        </span>
        <span className="text-[10px]" style={{ color: "var(--app-faint)" }}>
          {t("diagnosis.sub")}
        </span>
      </div>
      {questions.map((q) => (
        <div key={q.key} className="flex items-baseline gap-3 py-1.5">
          <span
            className="w-[86px] shrink-0 text-[11px]"
            style={{
              color: "var(--app-dim)",
              width: lang === "en" ? 118 : undefined,
            }}
          >
            {t(q.label)}
          </span>
          <span
            className="num w-[220px] shrink-0 truncate text-[10px]"
            style={{ color: "var(--app-faint)" }}
          >
            {q.field}
          </span>
          <span
            className="num w-[92px] shrink-0 text-[11px]"
            style={{
              color:
                q.state === "recorded"
                  ? "var(--app-text)"
                  : "var(--app-unknown)",
              width: lang === "en" ? 106 : undefined,
            }}
          >
            {q.valueKey ? t(q.valueKey) : q.value}
          </span>
          <span className="flex-1" />
          <span className="text-[10px]" style={{ color: "var(--app-faint)" }}>
            {t(q.note)}
          </span>
          <Mark state={q.state} />
        </div>
      ))}
    </section>
  );
}

function Inspector({
  span,
  questions,
  mode,
  detail,
}: {
  span: ReturnType<typeof buildTrace>["spans"][number] | null;
  questions: ReturnType<typeof diagnose>;
  mode: "loading" | "live" | "demo";
  detail: ReturnType<typeof useRunStream>["detail"];
}) {
  const t = useT();
  return (
    <aside className="sheet flex w-[302px] shrink-0 flex-col gap-3 overflow-y-auto py-6 pl-6 pr-5">
      <div className="flex items-baseline justify-between">
        <span className="label">INSPECTOR</span>
        <span className="num text-[9px]" style={{ color: "var(--app-faint)" }}>
          read only
        </span>
      </div>

      {span ? (
        <>
          <div className="flex flex-col gap-1">
            <span
              className="num text-[13px]"
              style={{ color: "var(--app-text)" }}
            >
              {span.label}
            </span>
            <span
              className="num text-[10px]"
              style={{ color: "var(--app-faint)" }}
            >
              offset {span.offset}
            </span>
          </div>
          {span.depth === 0 && typeof span.raw.observation === "string" ? (
            <p
              className="num max-h-[72px] overflow-y-auto rounded-[4px] p-2 text-[9px] leading-[1.6]"
              data-raw
              style={{
                background: "var(--app-track)",
                color: "var(--app-dim)",
                whiteSpace: "pre-wrap",
              }}
            >
              {span.raw.observation}
            </p>
          ) : null}
          {span.depth === 0 &&
          mode === "live" &&
          typeof span.raw.screenshot_artifact_id === "string" &&
          detail?.job ? (
            <img
              src={artifactUrl(
                detail.job.run_id,
                span.raw.screenshot_artifact_id,
              )}
              alt={t("inspector.stepAlt", { id: String(span.raw.step_id) })}
              className="w-full rounded-[4px]"
              style={{ border: "1px solid var(--app-line-soft)" }}
              loading="lazy"
            />
          ) : null}
          <Rule soft />
          <motion.div
            className="flex flex-col"
            data-raw
            key={span.id}
            initial={{ opacity: 0, y: 4 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.2, ease: [0.22, 0.61, 0.36, 1] }}
          >
            {span.meta.map(([k, v]) => (
              <div
                key={k}
                className="flex items-baseline justify-between gap-3 py-[6px]"
              >
                <span
                  className="num text-[10px]"
                  style={{ color: "var(--app-faint)" }}
                >
                  {k}
                </span>
                <span
                  className="num max-w-[170px] truncate text-[10px]"
                  style={{
                    color:
                      v === "unknown"
                        ? "var(--app-unknown)"
                        : "var(--app-text)",
                  }}
                  title={v}
                >
                  {v}
                </span>
              </div>
            ))}
          </motion.div>
          <Rule soft />
          <details className="group">
            <summary
              className="flex cursor-pointer items-center gap-1.5 text-[10px]"
              style={{ color: "var(--app-faint)" }}
            >
              <span className="transition-transform group-open:rotate-90">
                ▸
              </span>
              {t("inspector.raw")}
            </summary>
            <pre
              className="num mt-2 max-h-[220px] overflow-auto rounded-[4px] p-2 text-[9px] leading-[1.6]"
              data-raw
              style={{
                background: "var(--app-track)",
                color: "var(--app-dim)",
                whiteSpace: "pre-wrap",
                wordBreak: "break-all",
              }}
            >
              {JSON.stringify(span.raw, null, 2)}
            </pre>
          </details>
          <Rule soft />
          <div className="flex flex-col gap-1.5 pt-1">
            <span className="label">GOVERNANCE</span>
            <KvLine
              k="conformance"
              v={detail?.episode?.episode?.conformance ?? "unknown"}
            />
            <KvLine
              k="conformance reason"
              v={detail?.episode?.episode?.conformance_reason ?? "not_measured"}
            />
            <KvLine
              k="causal_effect"
              v={detail?.episode?.episode?.causal_effect ?? "unknown"}
            />
            <KvLine k="cost_usd" v="null" />
          </div>
          <div className="flex-1" />
          <p
            className="text-[10px] leading-[1.7]"
            style={{ color: "var(--app-faint)" }}
          >
            {t("inspector.note")}
          </p>
        </>
      ) : (
        <>
          <p className="prose text-[12px]">{t("inspector.empty")}</p>
          <Rule soft />
          <div className="flex flex-col gap-1.5">
            {questions.map((q) => (
              <div key={q.key} className="flex items-center gap-2">
                <Mark state={q.state} />
                <span
                  className="text-[11px]"
                  style={{ color: "var(--app-dim)" }}
                >
                  {t(q.label)}
                </span>
                <span
                  className="num ml-auto text-[10px]"
                  style={{ color: "var(--app-faint)" }}
                >
                  {q.valueKey ? t(q.valueKey) : q.value}
                </span>
              </div>
            ))}
          </div>
          {detail?.snapshot ? (
            <>
              <Rule soft />
              <div className="flex flex-col gap-1.5">
                <span className="label">FROZEN SNAPSHOT</span>
                <KvLine k="oku_id" v={detail.snapshot.oku_id} />
                <KvLine k="version" v={`v${detail.snapshot.version}`} />
                <KvLine k="placement" v={detail.snapshot.placement} />
                <KvLine k="lifecycle" v={detail.snapshot.lifecycle} />
              </div>
            </>
          ) : null}
          <div className="flex-1" />
          <span
            className="num text-[9px]"
            style={{ color: "var(--app-faint)" }}
          >
            {mode === "live" ? "connected" : "record view"}
          </span>
        </>
      )}
    </aside>
  );
}

function KvLine({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <span className="num text-[10px]" style={{ color: "var(--app-faint)" }}>
        {k}
      </span>
      <span
        className="num max-w-[180px] truncate text-[10px]"
        style={{ color: "var(--app-dim)" }}
        title={v}
      >
        {v}
      </span>
    </div>
  );
}
