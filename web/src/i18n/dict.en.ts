import type { Key } from "./dict.zh";

/**
 * 英文文案。术语以 COLING 2027 Demo 论文为准（见 glossary-draft-2026-12-09.md）。
 * 规则：sentence case、不用缩写、不用 we/you、ASCII 标点、美式拼写。
 */
export const en: Record<Key, string> = {
  "app.title": "WKG Console",

  "nav.run.label": "Runs",
  "nav.run.hint": "Execution and evidence",
  "nav.pair.label": "Pairs",
  "nav.pair.hint": "Paired comparison",
  "nav.policy.label": "Policy",
  "nav.policy.hint": "Five actions, three states",
  "nav.knowledge.label": "Knowledge",
  "nav.knowledge.hint": "Versions and pointer",
  "nav.review.label": "Review",
  "nav.review.hint": "Decisions and validation",
  "nav.aria": "Views",

  "topbar.sample": "sample data",
  "topbar.sampleTitle":
    "Backend not connected. Showing sample data with the same schema as real records.",
  "topbar.material": "Material",
  "topbar.replay": "Replay trace",
  "lang.aria": "Language",

  "run.taskUnavailable": "Task name unavailable",
  "run.partialRead": "Partial read",
  "run.derivedFromEvents": "Derived from events",
  "run.cursorResetOne":
    "Cursor invalidated; restarted from the beginning once.",
  "run.cursorResetMany":
    "Cursor invalidated; restarted from the beginning {n} times.",
  "run.noEvents": "No events yet",
  "run.reading": "Reading the event stream",
  "run.emptyBody":
    "Runs are produced by the research-side WorkArena CLI after it freezes an ActiveSelection. The console is read-only and never starts a run.",
  "run.streamInterrupted":
    "Stream interrupted; read events are kept and the console retries automatically.",
  "run.retryNow": "Retry now",
  "stream.readFailed": "Failed to read",
  "client.requestFailed": "Request failed",
  "governance.readFailed": "Failed to read governance records",

  "diagnosis.sub":
    "Four dimensions, assessed separately. A dimension without evidence does not pass to the next.",

  "diag.availability": "Availability",
  "diag.exposure": "Exposure",
  "diag.conformance": "Conformance",
  "diag.causal": "Causal effect",
  "diag.available.present": "present",
  "diag.available.absent": "absent",
  "diag.note.unpublished":
    "Episode not published; the selection set is unreadable.",
  "diag.note.selection": "Whether it entered the selection set before the run.",
  "diag.note.noExposure": "No per-request exposure records.",
  "diag.note.mixed": "Aggregated per request; mixed values.",
  "diag.note.summary": "Aggregated across per-request records.",
  "diag.note.notMeasured":
    "Not measured by the backend; the schema fixes it to unknown.",
  "diag.note.isolation": "Without verified isolation, it can only be unknown.",

  "inspector.empty":
    "Select a trace row to see its raw record. Events on the left, the four derived dimensions on the right.",
  "inspector.raw": "Raw record",
  "inspector.note":
    "conformance and causal_effect come from the episode. The backend does not measure behavioral conformance; the interface does not infer it.",
  "inspector.stepAlt": "step {id} screenshot",

  "trace.kind.step": "Step",
  "trace.kind.request": "Request",
  "trace.kind.response": "Response",
  "trace.kind.query": "Query",
  "trace.kind.check": "Check",
  "trace.notMeasured": "Not measured",
  "trace.search": "Search trace",
  "trace.errorsOnly": "Errors only",
  "trace.running": "running",
  "trace.receiving": "receiving",
  "trace.treeAria":
    "Trace. Arrow keys move; left and right collapse or expand.",
  "trace.expand": "Expand {label}",
  "trace.collapse": "Collapse {label}",
  "trace.failed": "failed",
  "trace.hidden": "{n} spans collapsed or filtered",
  "trace.lane.steps": "Steps",
  "trace.lane.model": "Model",
  "trace.lane.tools": "Tools",
  "trace.windowAria":
    "Time window. Left and right pan; plus and minus zoom; 0 resets.",
  "trace.windowValue": "{start} to {end}",
  "trace.zoomTitle":
    "Drag to zoom into a range; double-click to reset. Keyboard: left/right pan, plus/minus zoom, 0 resets.",
  "trace.reset": "Reset",

  "states.loading": "Reading the event stream",
  "states.empty.title": "No runs yet",
  "states.empty.body":
    "Runs are produced by the research-side WorkArena CLI after it freezes an ActiveSelection. The console is read-only and never starts a run.",
  "states.reload": "Read again",
  "states.error.title": "Failed to read",
  "states.error.note": "Keeps what was read and retries automatically.",
  "states.budget.calls": "call count or wall-clock time",
  "states.budget.bytes": "request byte budget",
  "states.budget.after": ": terminated after {n} calls",
  "states.budget.reason":
    "Terminated by {cause}. reward is the backend-frozen value; the interface does not add a conclusion.",
  "states.insufficient":
    "No exposure evidence in this round. With one of the four dimensions missing, nothing is inferred: behavioral conformance and causal effect stay unknown, no conclusion is drawn, and no gain is plotted.",
  "states.gallery.title": "Five boundary states",
  "states.gallery.body":
    "All taken from real backend semantics: empty set, partial cursor, http_error, budget_exceeded, missing evidence. None is hypothetical.",
  "states.gallery.empty": "Empty",
  "states.gallery.loading": "Loading",
  "states.gallery.error": "Request failed",
  "states.gallery.budget": "Budget exceeded",
  "states.gallery.insufficient": "Insufficient evidence",
  "states.gallery.errorMessage":
    "http_error 502: the upstream returned a non-retryable error.",

  "pair.title": "Paired replay",
  "pair.bodyShort":
    "Same task instance, same knowledge version; only the exposure condition changes.",
  "pair.emptyTitle": "No pair to describe yet",
  "pair.emptyBody":
    "Pairs are imported by the research side; the console is read-only. Without a pair there is no comparison, and no causal inference is made.",
  "pair.bodyLong":
    "Same task instance, same knowledge version; only the exposure condition changes. This is the only unit where numbers may be compared side by side; no other difference can be attributed.",
  "pair.notEligible":
    "This pair is not eligible for description; values are not placed side by side.",
  "pair.sameReward":
    "No difference this round: both runs ended with the same reward.",
  "pair.diffReward": "The two runs differ in reward ({a} vs {b}).",
  "pair.reasonsOnly":
    "When a pair is not eligible for description, only reasons are shown; values are not placed side by side.",
  "pair.isolationNote":
    "With causal isolation marked {iso}, the difference cannot be attributed to knowledge; the causal effect remains {effect}.",
  "pair.partial":
    "The run is still receiving events; pair values come from the frozen result at import time and do not change with the stream.",

  "policy.title": "Governance policy",
  "policy.body":
    "A recommendation is one of eight: five actions and three states. The five actions advance a candidate; the three states are not conclusions.",
  "policy.meaning": "Meaning",
  "policy.outcome": "Outcome",
  "policy.tail":
    "Activation requires a passed validation record. Human decisions are initialize / reject / activate / retire / rollback. There is no approve.",
  "policy.keep.gloss":
    "keep; low risk, and the model still needs this guidance",
  "policy.keep.outcome": "stays in guidance",
  "policy.revise.gloss":
    "revise; local mismatch, edit the text but keep the registered task scope",
  "policy.revise.outcome": "new version",
  "policy.guard.gloss":
    "guard; bind the instruction to a deterministic predicate",
  "policy.guard.outcome": "rule checked in code",
  "policy.delegate.gloss":
    "delegate; low risk, sufficient model, passed isolated comparison",
  "policy.delegate.outcome": "model takes over",
  "policy.retire.gloss": "retire; invalid across the declared task scope",
  "policy.retire.outcome": "lifecycle retired",
  "policy.watch.gloss": "watch; more evidence required",
  "policy.watch.outcome": "configuration unchanged",
  "policy.residual.gloss": "residual; an independent cause is supported",
  "policy.residual.outcome": "configuration unchanged",
  "policy.interaction.gloss":
    "interaction pending; interactions remain unresolved",
  "policy.interaction.outcome": "configuration unchanged",

  "knowledge.title": "Knowledge version chain",
  "knowledge.bodyShort":
    "History on the left; on the right, the version ActiveSelection currently points to.",
  "knowledge.emptyLoading": "Reading the version chain",
  "knowledge.emptyTitle": "No knowledge version to locate yet",
  "knowledge.emptyBody":
    "Reads the version chain from /knowledge/{oku}/versions. The OKU is located by the frozen knowledge-snapshot.json of the current run or by a candidate draft; if neither exists, the view stays empty and does not fall back to sample data.",
  "knowledge.bodyLong":
    "History on the left; on the right, the version ActiveSelection currently points to. The pointer moves; the color does not.",
  "knowledge.count": "{n} versions",
  "knowledge.active": "current",
  "knowledge.latest": "latest registered, not current",
  "knowledge.appendOnly":
    "Versions are append-only. Rollback moves the pointer; it does not delete. Registering extends the chain; it does not activate.",
  "knowledge.beforeRollback": "before rollback",
  "knowledge.noActive":
    "/active has not returned an active pointer: this OKU has no initialize decision yet. The right side shows the latest registered version.",

  "review.title": "Human review",
  "review.bodyShort":
    "Five actions: initialize / reject / activate / retire / rollback. There is no approve.",
  "review.emptyLoading": "Reading review records",
  "review.emptyTitle": "No human review records yet",
  "review.emptyBody":
    "Review exists only when candidates and decisions exist. Activating a research candidate requires a passed validation record. With no records, this view stays empty; no sample conclusions are written.",
  "review.bodyLong":
    "None of the five actions is approve. Every conclusion is read from decision records and candidate state; the interface does not decide for the reviewer.",
  "review.pending": "Pending review",
  "review.needs": "Requirements",
  "review.unmet": "{n} unmet",
  "review.rationales": "Reasons from the candidate draft ({n})",
  "review.reasonLabel": "Decision reason",
  "review.noDecision":
    "No decision yet; the candidate is still pending review.",
  "review.candidateLabel": "Candidates",
  "review.pendingCount": "{n} pending / {total} total",
  "review.req.activation": "activation validation record",
  "review.req.evidence": "evidence source",
  "review.req.isolation": "causal isolation",
  "review.req.eligible": "eligible for description",
  "review.req.none": "no candidate",
  "review.req.nonePair": "no pair",
  "review.req.noteActivate":
    "activate requires validation_status=passed with a validation_id",
  "review.req.noteEvidence":
    "pair_reference_only only references a pair; it is not research evidence",
  "review.req.noteIsolation": "without verified isolation, no attribution",
  "review.req.noteEligible":
    "with eligible_for_description=false, values are not placed side by side",
  "review.verdict.initialize": "Initialized",
  "review.verdict.reject": "Rejected",
  "review.verdict.activate": "Activated",
  "review.verdict.retire": "Retired",
  "review.verdict.rollback": "Rolled back",
};
