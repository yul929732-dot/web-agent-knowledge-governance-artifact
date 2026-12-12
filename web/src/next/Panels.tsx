import { Fragment, useMemo } from "react";
import { motion, useReducedMotion } from "motion/react";
import { ArrowRight, CornerUpLeft } from "./icons";
import type {
  ActiveSelection,
  Candidate,
  Decision,
  Pair,
  RunDetail,
  Version,
} from "./api";
import { shortId, stamp } from "./api";
import { Empty, Mark, Rule, cn } from "./ui";
import { ErrorState } from "./States";
import { useLang, useT, type Key } from "../i18n";

/* ────────────────────────────── 配对 ────────────────────────────── */

export function PairView({
  pair,
  detail,
}: {
  pair: Pair | null;
  detail: RunDetail | null;
}) {
  const t = useT();
  const reduce = useReducedMotion();

  if (!pair) {
    return (
      <section className="flex flex-col gap-5">
        <Header title="pair.title" body="pair.bodyShort" />
        <Rule />
        <Empty
          title={t("pair.emptyTitle")}
          body={t("pair.emptyBody")}
          hint="GET /api/v1/pairs → { items: [] }"
        />
      </section>
    );
  }

  const r = pair.result;
  const record = pair as Pair & { comparison_status?: string };
  const codeSha = (
    pair.provenance as unknown as { code_sha256?: string }
  ).code_sha256;
  const control = r.control;
  const treatment = r.treatment ?? null;
  const eligible = r.eligible_for_description;
  const reward = (side: typeof control | null) =>
    side?.evaluation?.reward ?? null;
  const rT = reward(treatment);
  const rC = reward(control);
  const bothKnown = rT !== null && rC !== null;

  const lanes = [
    {
      key: "K-on",
      side: treatment,
      label: "treatment",
      color: "var(--app-accent)",
      dash: false,
    },
    {
      key: "K-off",
      side: control,
      label: "control",
      color: "var(--app-unknown)",
      dash: true,
    },
  ];

  return (
    <section className="flex flex-col gap-5">
      <Header title="pair.title" body="pair.bodyLong" />
      <p className="prose text-[12px]" style={{ color: "var(--app-faint)" }}>
        Single diagnostic comparison; the later version validation is in Review.
      </p>

      <div
        className="num flex flex-wrap items-center gap-x-5 gap-y-1 text-[10px]"
        style={{ color: "var(--app-faint)" }}
      >
        <span>record {pair.comparison_type}</span>
        <span>status {record.comparison_status ?? "unknown"}</span>
        <span>code {codeSha ? codeSha.slice(0, 8) : "unavailable"}</span>
        <span>import {pair.import_integrity.status}</span>
        <span>config_matched {String(r.configuration_matched)}</span>
        <span>observed_state {r.observed_state_match}</span>
        <span>promotion {pair.provenance.promotion}</span>
      </div>

      <Rule />

      <div className="flex flex-col gap-3">
        {lanes.map((lane, i) => {
          const calls = lane.side?.actual_requests ?? 0;
          const shown = Math.min(calls, 8);
          return (
            <div key={lane.key} className="flex items-center gap-7">
              <div className="flex w-[164px] flex-col gap-1">
                <span className="num text-[13px] font-medium">{lane.key}</span>
                <span className="flex items-center gap-1.5">
                  <Mark
                    state={
                      lane.side?.exposure_confirmed ? "recorded" : "unknown"
                    }
                  />
                  <span
                    className="text-[11px]"
                    style={{ color: "var(--app-dim)" }}
                  >
                    exposure{" "}
                    {lane.side?.exposure_confirmed
                      ? "confirmed"
                      : "unconfirmed"}
                  </span>
                </span>
                <span
                  className="num flex items-center gap-2 text-[9px]"
                  style={{ color: "var(--app-faint)" }}
                >
                  <span>{lane.label}</span>
                  <span>{short(lane.side?.run_id)}</span>
                </span>
              </div>
              <div className="flex flex-1 items-center gap-2.5">
                {shown === 0 ? (
                  <span
                    className="num text-[10px]"
                    style={{ color: "var(--app-unknown)" }}
                  >
                    requests {lane.side ? "0" : "unknown"}
                  </span>
                ) : (
                  Array.from({ length: shown }).map((_, idx) => (
                    <motion.span
                      key={idx}
                      className="h-[8px] flex-1 rounded-[2px]"
                      style={{
                        background: lane.dash ? "transparent" : lane.color,
                        border: lane.dash
                          ? `1px dashed ${lane.color}`
                          : undefined,
                      }}
                      initial={reduce ? false : { scaleX: 0, opacity: 0 }}
                      animate={{ scaleX: 1, opacity: 1 }}
                      transition={
                        reduce
                          ? { duration: 0 }
                          : {
                              type: "spring",
                              stiffness: 110,
                              damping: 18,
                              delay: i * 0.09,
                            }
                      }
                    />
                  ))
                )}
              </div>
              <span
                className="num w-[64px] text-right text-[10px]"
                style={{ color: "var(--app-faint)" }}
              >
                {lane.side ? `${calls} calls` : "—"}
              </span>
            </div>
          );
        })}

        <motion.div
          className="flex items-center gap-3 pl-[164px] pr-[76px]"
          initial={reduce ? false : { opacity: 0 }}
          animate={{ opacity: 1 }}
          transition={{ delay: reduce ? 0 : 0.62, duration: 0.4 }}
        >
          <span
            className="h-px flex-1"
            style={{
              backgroundImage:
                "repeating-linear-gradient(90deg, var(--app-line) 0 4px, transparent 4px 10px)",
            }}
          />
          <span
            className="num flex items-center gap-4 text-[10px]"
            style={{ color: "var(--app-unknown)" }}
          >
            <span>causal_isolation {r.causal_isolation}</span>
            <span>causal_effect {r.causal_effect}</span>
          </span>
        </motion.div>
      </div>

      <Rule />

      {eligible ? (
        <div className="flex items-start gap-16 pl-[164px]">
          <div className="flex flex-col gap-1.5">
            <span className="label">REWARD</span>
            <span className="flex items-baseline gap-2.5">
              <span className="num text-[17px]">
                {bothKnown ? `${rT} / ${rC}` : "unknown"}
              </span>
              {bothKnown ? (
                <span
                  className="num text-[12px]"
                  style={{ color: "var(--app-faint)" }}
                >
                  Δ {rT - rC}
                </span>
              ) : null}
            </span>
          </div>
          <div className="flex flex-col gap-1.5">
            <span className="label">EXPOSURE</span>
            <span className="num text-[17px]">
              {treatment?.exposure_confirmed ? "on" : "off"} /{" "}
              {control.exposure_confirmed ? "on" : "off"}
            </span>
          </div>
          <div className="flex flex-col gap-1.5">
            <span className="label">DIAGNOSTIC RESULT</span>
            <span
              className="num text-[17px]"
              style={{
                color:
                  record.comparison_status === "failed"
                    ? "var(--app-bad)"
                    : "var(--app-accent)",
              }}
            >
              {record.comparison_status ?? "unknown"}
            </span>
          </div>
          <div className="flex flex-col gap-1.5">
            <span className="label">CAUSAL ISOLATION</span>
            <span
              className="num text-[17px]"
              style={{ color: "var(--app-unknown)" }}
            >
              {r.causal_isolation}
            </span>
          </div>
        </div>
      ) : (
        <div className="flex flex-col gap-2 pl-[164px]">
          <span className="text-[13px]" style={{ color: "var(--app-text)" }}>
            {t("pair.notEligible")}
          </span>
          {r.reasons?.length ? (
            <ul className="flex flex-col gap-1">
              {r.reasons.map((reason) => (
                <li
                  key={reason}
                  className="num text-[11px]"
                  data-raw
                  style={{ color: "var(--app-dim)" }}
                >
                  — {reason}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      )}

      <p className="prose pt-2 text-[13px]">
        {eligible && bothKnown
          ? rT === rC
            ? t("pair.sameReward")
            : t("pair.diffReward", { a: String(rT), b: String(rC) })
          : t("pair.reasonsOnly")}{" "}
        {t("pair.isolationNote", {
          iso: r.causal_isolation,
          effect: r.causal_effect,
        })}
      </p>

      {r.limitations?.length ? (
        <ul className="flex flex-col gap-1">
          {r.limitations.map((l) => (
            <li
              key={l}
              className="text-[11px]"
              data-raw
              style={{ color: "var(--app-faint)" }}
            >
              {l}
            </li>
          ))}
        </ul>
      ) : null}

      {detail?.partial ? (
        <span className="num text-[10px]" style={{ color: "var(--app-warn)" }}>
          {t("pair.partial")}
        </span>
      ) : null}
    </section>
  );
}

function Header({ title, body }: { title: Key; body: Key }) {
  const t = useT();
  return (
    <header className="flex flex-col gap-2">
      <h1 className="text-[26px] font-medium leading-tight">{t(title)}</h1>
      <p className="prose text-[13px]">{t(body)}</p>
    </header>
  );
}

const short = (id?: string) => (id ? id.slice(0, 8) : "unknown");

/* ────────────────────────────── 策略 ────────────────────────────── */

const ACTIONS: Array<{
  code: string;
  gloss: Key;
  outcome: Key;
  group: "escalation" | "unresolved";
}> = [
  {
    code: "KEEP",
    gloss: "policy.keep.gloss",
    outcome: "policy.keep.outcome",
    group: "escalation",
  },
  {
    code: "REVISE",
    gloss: "policy.revise.gloss",
    outcome: "policy.revise.outcome",
    group: "escalation",
  },
  {
    code: "GUARD",
    gloss: "policy.guard.gloss",
    outcome: "policy.guard.outcome",
    group: "escalation",
  },
  {
    code: "DELEGATE",
    gloss: "policy.delegate.gloss",
    outcome: "policy.delegate.outcome",
    group: "escalation",
  },
  {
    code: "RETIRE",
    gloss: "policy.retire.gloss",
    outcome: "policy.retire.outcome",
    group: "escalation",
  },
  {
    code: "WATCH",
    gloss: "policy.watch.gloss",
    outcome: "policy.watch.outcome",
    group: "unresolved",
  },
  {
    code: "RESIDUAL",
    gloss: "policy.residual.gloss",
    outcome: "policy.residual.outcome",
    group: "unresolved",
  },
  {
    code: "INTERACTION_PENDING",
    gloss: "policy.interaction.gloss",
    outcome: "policy.interaction.outcome",
    group: "unresolved",
  },
];

export function PolicyView() {
  const t = useT();
  const { lang } = useLang();
  return (
    <section className="flex flex-col gap-5">
      <header className="flex flex-col gap-2">
        <h1 className="text-[26px] font-medium leading-tight">
          {t("policy.title")}
        </h1>
        <p className="prose text-[13px]">{t("policy.body")}</p>
      </header>

      <Rule />

      <div
        className="grid grid-cols-[168px_1fr_84px] items-baseline gap-x-6 pb-1"
        style={
          lang === "en" ? { gridTemplateColumns: "200px 1fr 132px" } : undefined
        }
      >
        <span className="label">ACTION</span>
        <span className="label">{t("policy.meaning")}</span>
        <span className="label text-right">{t("policy.outcome")}</span>
      </div>

      {ACTIONS.map((a, i) => (
        <div key={a.code}>
          {a.group === "unresolved" &&
          ACTIONS[i - 1]?.group === "escalation" ? (
            <div className="h-6" />
          ) : null}
          <div
            className="grid grid-cols-[168px_1fr_84px] items-baseline gap-x-6 rounded-[4px] py-[13px] transition-colors hover:bg-[color:var(--app-track)]"
            style={{
              borderTop: i === 0 ? "none" : "1px solid var(--app-line-soft)",
              gridTemplateColumns:
                lang === "en" ? "200px 1fr 132px" : undefined,
              paddingTop: lang === "en" ? 9 : undefined,
              paddingBottom: lang === "en" ? 9 : undefined,
            }}
          >
            <span
              className="num text-[13px] font-medium"
              style={{
                color:
                  a.code === "WATCH"
                    ? "var(--app-accent)"
                    : a.group === "unresolved"
                      ? "var(--app-dim)"
                      : "var(--app-text)",
              }}
            >
              {a.code === "INTERACTION_PENDING"
                ? "INTERACTION-PENDING"
                : a.code}
            </span>
            <span
              className="text-[13px]"
              style={{
                color:
                  a.code === "WATCH" ? "var(--app-text)" : "var(--app-dim)",
              }}
            >
              {t(a.gloss)}
            </span>
            <span
              className="text-right text-[12px]"
              style={{ color: "var(--app-faint)" }}
            >
              {t(a.outcome)}
            </span>
          </div>
        </div>
      ))}

      <Rule />
      <p className="prose text-[12px]">{t("policy.tail")}</p>
    </section>
  );
}

/* ────────────────────────────── 知识版本 ────────────────────────────── */

export function KnowledgeView({
  versions,
  active,
  loading = false,
  error = null,
  okuId = null,
  onRetry,
}: {
  versions: Version[];
  active: ActiveSelection | null;
  loading?: boolean;
  error?: string | null;
  okuId?: string | null;
  onRetry?: () => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const rows = useMemo(
    () =>
      [...versions]
        .sort((a, b) => a.knowledge.version - b.knowledge.version)
        .map((v) => ({
          id: `${v.knowledge.oku_id}-v${v.knowledge.version}`,
          version: v.knowledge.version,
          at: v.registered_at,
          lifecycle: v.knowledge.lifecycle,
          placement: v.knowledge.placement,
          scope: v.knowledge.scope_task.replace("workarena.servicenow.", ""),
          content: v.knowledge.content,
          sha: v.knowledge.content_sha256,
        })),
    [versions],
  );

  if (error) return <ErrorState message={error} onRetry={onRetry} />;

  if (!rows.length) {
    return (
      <section className="flex flex-col gap-5">
        <Header title="knowledge.title" body="knowledge.bodyShort" />
        <Rule />
        <Empty
          title={
            loading ? t("knowledge.emptyLoading") : t("knowledge.emptyTitle")
          }
          body={t("knowledge.emptyBody")}
          hint="GET /api/v1/knowledge/{oku_id}/versions"
        />
      </section>
    );
  }

  const activeVersion = active?.pointer.version ?? null;
  const shown = rows.find((r) => r.version === activeVersion) ?? rows.at(-1)!;
  const rollback =
    active?.decision?.request.action === "rollback"
      ? active.decision.previous_version
      : null;

  return (
    <section className="flex flex-col gap-5">
      <header className="flex flex-col gap-2">
        <h1 className="text-[26px] font-medium leading-tight">
          {t("knowledge.title")}
        </h1>
        <p className="prose text-[13px]">{t("knowledge.bodyLong")}</p>
        <span className="num text-[10px]" style={{ color: "var(--app-faint)" }}>
          {okuId ?? rows[0].id.split("-v")[0]}
          {lang === "zh" ? "　" : " · "}
          {t("knowledge.count", { n: rows.length })}
        </span>
      </header>

      <Rule />

      <div
        className="grid"
        style={{
          gridTemplateColumns: "320px 132px minmax(0, 1fr)",
          columnGap: 24,
        }}
      >
        <div
          className="flex min-w-0 flex-col"
          style={{ gridColumn: 3, gridRow: `1 / ${rows.length + 1}` }}
        >
          <div className="flex items-baseline gap-3 pb-2.5">
            <span
              className="num text-[11px]"
              style={{
                color: activeVersion ? "var(--app-accent)" : "var(--app-dim)",
              }}
            >
              v{shown.version}{" "}
              {activeVersion ? t("knowledge.active") : t("knowledge.latest")}
            </span>
            <span
              className="num text-[10px]"
              style={{ color: "var(--app-faint)" }}
            >
              {shown.lifecycle}　{shown.placement}
            </span>
            <span className="flex-1" />
            <span
              className="num text-[10px]"
              style={{ color: "var(--app-faint)" }}
            >
              {stamp(shown.at, lang)}
            </span>
          </div>
          <Rule />
          <p
            className="pt-4 text-[12px] leading-[1.7]"
            data-raw
            style={{
              color: "var(--app-text)",
              overflowWrap: "anywhere",
              wordBreak: "break-word",
            }}
          >
            {shown.content}
          </p>
          <div className="h-4" />
          <span
            className="num text-[10px]"
            style={{ color: "var(--app-faint)" }}
          >
            scope {shown.scope}　sha {shown.sha.slice(0, 12)}
          </span>
          {active ? (
            <>
              <div className="h-5" />
              <Rule />
              <div
                className="num flex flex-col gap-1.5 pt-3.5 text-[10px]"
                style={{ color: "var(--app-faint)" }}
              >
                <span>revision {active.pointer.revision}</span>
                <span>decision {active.pointer.decision_id}</span>
                <span>frozen {stamp(active.decision.created_at, lang)}</span>
              </div>
            </>
          ) : null}
          <p
            className="pt-4 text-[12px] leading-[1.7]"
            style={{ color: "var(--app-dim)" }}
          >
            {t("knowledge.appendOnly")}
          </p>
        </div>

        {rows.map((row, i) => {
          const isActive = row.version === activeVersion;
          const isRollbackSource =
            rollback !== null && row.version === rollback;
          return (
            <Fragment key={row.id}>
              <div
                className="relative flex gap-4 pb-7"
                style={{ gridColumn: 1, gridRow: i + 1 }}
              >
                <div className="relative w-4 shrink-0">
                  {i < rows.length - 1 ? (
                    <span
                      className="absolute left-[7px] top-[13px] w-px"
                      style={{
                        height: "calc(100% + 12px)",
                        background: "var(--app-line)",
                      }}
                    />
                  ) : null}
                  <span
                    className="absolute left-[2px] top-[3px] flex h-[10px] w-[10px] items-center justify-center rounded-full"
                    style={{ background: "var(--app-bg)" }}
                  >
                    {isActive ? (
                      <>
                        <span
                          className="absolute inset-0 rounded-full"
                          style={{ border: "1px solid var(--app-accent)" }}
                        />
                        <span
                          className="block h-[4px] w-[4px] rounded-full"
                          style={{ background: "var(--app-accent)" }}
                        />
                      </>
                    ) : (
                      <span
                        className="block h-[5px] w-[5px] rounded-full"
                        style={{ background: "var(--app-unknown)" }}
                      />
                    )}
                  </span>
                </div>

                <div className="flex min-w-0 flex-col gap-[3px]">
                  <span className="flex items-baseline gap-2.5">
                    <span
                      className="num text-[12px] font-medium"
                      style={{
                        color: isActive
                          ? "var(--app-accent)"
                          : "var(--app-dim)",
                      }}
                    >
                      v{row.version}
                    </span>
                    <span
                      className="num text-[10px]"
                      style={{ color: "var(--app-faint)" }}
                    >
                      {row.at.slice(0, 10)}
                    </span>
                  </span>
                  <span
                    className="text-[11px]"
                    style={{ color: "var(--app-faint)" }}
                  >
                    {row.lifecycle}　{row.placement}
                  </span>
                  <span
                    className="text-[11px] leading-[1.6]"
                    data-raw
                    style={{
                      color: isActive ? "var(--app-text)" : "var(--app-dim)",
                      overflowWrap: "anywhere",
                      wordBreak: "break-word",
                    }}
                  >
                    {row.content}
                  </span>
                </div>
              </div>

              <div
                className="flex items-start pt-[2px]"
                style={{ gridColumn: 2, gridRow: i + 1 }}
              >
                {isActive ? (
                  <motion.div
                    className="flex items-center gap-2"
                    initial={{ opacity: 0, x: -6 }}
                    animate={{ opacity: 1, x: 0 }}
                    transition={{ duration: 0.4 }}
                  >
                    <span
                      className="text-[9px]"
                      style={{ color: "var(--app-accent)" }}
                    >
                      ActiveSelection
                    </span>
                    <span
                      className="h-px w-6"
                      style={{ background: "var(--app-accent)" }}
                    />
                    <ArrowRight size={10} color="var(--app-accent)" />
                  </motion.div>
                ) : isRollbackSource ? (
                  <div
                    className="flex items-center gap-2"
                    style={{ opacity: 0.75 }}
                  >
                    <CornerUpLeft size={10} color="var(--app-dim)" />
                    <span
                      className="text-[9px]"
                      style={{ color: "var(--app-dim)" }}
                    >
                      {t("knowledge.beforeRollback")}
                    </span>
                    <span
                      className="h-px w-6"
                      style={{
                        backgroundImage:
                          "repeating-linear-gradient(90deg, var(--app-dim) 0 3px, transparent 3px 7px)",
                      }}
                    />
                  </div>
                ) : null}
              </div>
            </Fragment>
          );
        })}
      </div>

      {!active ? (
        <p className="text-[12px]" style={{ color: "var(--app-unknown)" }}>
          {t("knowledge.noActive")}
        </p>
      ) : null}
    </section>
  );
}

/* ────────────────────────────── 复核 ────────────────────────────── */

const VERDICT: Record<string, { label: Key; tone: string }> = {
  initialize: { label: "review.verdict.initialize", tone: "var(--app-text)" },
  reject: { label: "review.verdict.reject", tone: "var(--app-dim)" },
  activate: { label: "review.verdict.activate", tone: "var(--app-ok)" },
  retire: { label: "review.verdict.retire", tone: "var(--app-warn)" },
  rollback: { label: "review.verdict.rollback", tone: "var(--app-accent)" },
};

export function ReviewView({
  active,
  decisions,
  candidates,
  pair,
  loading = false,
  error = null,
  onRetry,
}: {
  active: ActiveSelection | null;
  decisions: Decision[];
  candidates: Candidate[];
  pair: Pair | null;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const latest = decisions[0] ?? null;
  const pending = candidates.filter((c) => c.status === "pending");
  const focus = pending[0] ?? candidates[0] ?? null;

  if (error) return <ErrorState message={error} onRetry={onRetry} />;

  if (!latest && !candidates.length) {
    return (
      <section className="flex flex-col gap-5">
        <Header title="review.title" body="review.bodyShort" />
        <Rule />
        <Empty
          title={loading ? t("review.emptyLoading") : t("review.emptyTitle")}
          body={t("review.emptyBody")}
          hint="GET /api/v1/knowledge/{oku_id}/decisions"
        />
      </section>
    );
  }

  const action = latest?.request.action ?? null;
  const verdict = action ? VERDICT[action] : null;
  const validated =
    focus?.validation_status === "passed" && Boolean(focus.validation_id);

  const requirements: Array<{
    label: Key;
    value: string;
    state: "recorded" | "unknown" | "na";
    note: Key;
  }> = [
    {
      label: "review.req.activation",
      value: focus
        ? validated
          ? "passed"
          : focus.validation_status
        : t("review.req.none"),
      state: validated ? "recorded" : focus ? "unknown" : "na",
      note: "review.req.noteActivate",
    },
    {
      label: "review.req.evidence",
      value: focus?.evidence_status ?? t("review.req.none"),
      state:
        focus?.evidence_status === "research_evidence"
          ? "recorded"
          : focus
            ? "unknown"
            : "na",
      note: "review.req.noteEvidence",
    },
    {
      label: "review.req.isolation",
      value: pair?.result.causal_isolation ?? "unknown",
      state:
        (pair?.result.causal_isolation as string) === "verified" ? "recorded" : "unknown",
      note: "review.req.noteIsolation",
    },
    {
      label: "review.req.eligible",
      value: pair
        ? String(pair.result.eligible_for_description)
        : t("review.req.nonePair"),
      state: pair?.result.eligible_for_description ? "recorded" : "unknown",
      note: "review.req.noteEligible",
    },
  ];

  const rationales = focus?.proposal?.draft?.rationales ?? [];

  return (
    <section className="flex flex-col gap-5">
      <Header title="review.title" body="review.bodyLong" />

      <motion.div
        className="panel-surface flex flex-col gap-0 p-8"
        style={{ borderRadius: 12, border: "1px solid var(--app-line-soft)" }}
        initial={{ opacity: 0, y: 8 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.34, ease: [0.22, 0.61, 0.36, 1] }}
      >
        <div className="flex items-baseline gap-3.5">
          <span
            className="text-[22px] font-medium leading-none"
            style={{ color: verdict?.tone }}
          >
            {verdict ? t(verdict.label) : t("review.pending")}
          </span>
          <span
            className="num text-[11px]"
            style={{ color: "var(--app-faint)" }}
          >
            {action ?? "no decision"}
          </span>
          <span className="flex-1" />
          <span
            className="num text-[10px]"
            style={{ color: "var(--app-faint)" }}
          >
            {latest ? stamp(latest.created_at, lang) : "—"}
          </span>
        </div>

        {latest ? (
          <div
            className="num flex flex-wrap items-center gap-x-5 gap-y-1 pt-2.5 text-[10px]"
            style={{ color: "var(--app-faint)" }}
          >
            <span>actor {latest.request.actor}</span>
            <span>basis {latest.request.basis}</span>
            <span>revision {latest.resulting_revision}</span>
            <span>
              selection v{latest.previous_version ?? "—"} → v
              {latest.selected_version ?? "—"}
            </span>
          </div>
        ) : null}

        <div className="h-5" />
        <Rule />

        <div className="flex items-baseline gap-3 pb-1.5 pt-5">
          <span className="text-[13px] font-medium">{t("review.needs")}</span>
          <span className="flex-1" />
          <span className="text-[10px]" style={{ color: "var(--app-unknown)" }}>
            {t("review.unmet", {
              n: requirements.filter((r) => r.state === "unknown").length,
            })}
          </span>
        </div>

        {requirements.map((r) => (
          <div key={r.label} className="flex items-center gap-6 py-[13px]">
            <Mark state={r.state} />
            <span
              className="w-[72px] shrink-0 text-[11px]"
              style={{
                color: "var(--app-dim)",
                width: lang === "en" ? 150 : undefined,
              }}
            >
              {t(r.label)}
            </span>
            <span
              className="num text-[12px]"
              style={{
                color:
                  r.state === "recorded"
                    ? "var(--app-text)"
                    : "var(--app-unknown)",
              }}
            >
              {r.value}
            </span>
            <span className="flex-1" />
            <span
              className="max-w-[330px] text-right text-[10px]"
              style={{ color: "var(--app-faint)" }}
            >
              {t(r.note)}
            </span>
          </div>
        ))}

        {rationales.length ? (
          <div className="ml-[30px] flex flex-col gap-2 pb-3.5 pt-2">
            <Rule soft />
            <span
              className="pt-1.5 text-[10px]"
              style={{ color: "var(--app-faint)" }}
            >
              {t("review.rationales", { n: rationales.length })}
            </span>
            {rationales.map((r, i) => (
              <p
                key={`${r.sentence_index}-${i}`}
                className="max-w-[560px] text-[12px] leading-[1.7]"
                data-raw
                style={{ color: "var(--app-dim)" }}
              >
                {r.rationale}
              </p>
            ))}
          </div>
        ) : null}

        <div className="h-4" />
        <Rule />

        <div className="flex flex-col gap-1.5 pt-5">
          <span className="text-[10px]" style={{ color: "var(--app-faint)" }}>
            {t("review.reasonLabel")}
          </span>
          <p className="max-w-[560px] text-[13px] leading-[1.75]" data-raw>
            {latest?.request.reason ?? t("review.noDecision")}
          </p>
        </div>

        <div className="h-6" />
        <Rule />

        <div className="flex flex-col gap-2 pt-4">
          <div className="flex items-baseline gap-3">
            <span className="text-[10px]" style={{ color: "var(--app-faint)" }}>
              {t("review.candidateLabel")}
            </span>
            <span
              className="num text-[10px]"
              style={{ color: "var(--app-dim)" }}
            >
              {t("review.pendingCount", {
                n: pending.length,
                total: candidates.length,
              })}
            </span>
            <span className="flex-1" />
            <span
              className="num text-[10px]"
              style={{ color: "var(--app-faint)" }}
            >
              decisions {decisions.length}
            </span>
          </div>
          {candidates.slice(0, 6).map((c) => (
            <div
              key={c.candidate_id}
              className="flex items-center gap-4 py-1.5"
            >
              <span
                className="num text-[10px]"
                style={{ color: "var(--app-dim)" }}
              >
                {shortId(c.candidate_id, 12)}
              </span>
              <span
                className="text-[11px]"
                style={{
                  color:
                    c.status === "pending"
                      ? "var(--app-text)"
                      : "var(--app-faint)",
                }}
              >
                {c.status}
              </span>
              <span
                className="num text-[10px]"
                style={{ color: "var(--app-faint)" }}
              >
                {c.evidence_status}
              </span>
              <span
                className="num text-[10px]"
                style={{
                  color:
                    c.validation_status === "passed"
                      ? "var(--app-ok)"
                      : c.validation_status === "failed"
                        ? "var(--app-bad)"
                        : "var(--app-unknown)",
                }}
              >
                {c.validation_status}
              </span>
              <span className="flex-1" />
              <span
                className="num text-[10px]"
                style={{ color: "var(--app-faint)" }}
              >
                {c.proposal?.generation_method ?? "—"}
              </span>
            </div>
          ))}
        </div>

        {active ? (
          <>
            <div className="h-5" />
            <Rule />
            <div
              className={cn(
                "num flex flex-wrap gap-x-5 gap-y-1 pt-4 text-[10px]",
              )}
              style={{ color: "var(--app-faint)" }}
            >
              <span>ActiveSelection v{active.pointer.version}</span>
              <span>revision {active.pointer.revision}</span>
              <span>pointer decision {active.pointer.decision_id}</span>
            </div>
          </>
        ) : null}
      </motion.div>
    </section>
  );
}
