# Offline sentence-level diagnosis

`wkg diagnose-pair` reads an imported pair and the raw runs on both sides,
checks the `read_back` of each episode, the knowledge snapshot, request evidence,
and reference locations, then writes a diagnosis draft for human calibration.
The command does not call a model provider or WorkArena, does not create a
candidate record, and does not activate anything.

```sh
wkg diagnose-pair \
  --pair-id pair_<64 lowercase hex> \
  --data-root <directory with the pair and both runs> \
  --annotation <annotation JSON outside any raw run> \
  --output <data-root>/derived/diagnoses/<new file>.json
```

`--data-root` must already exist and contain `index.sqlite3` with the pair and
both runs; the command does not create a store for diagnosis. The output must
resolve under `<data-root>/derived/diagnoses/` and outside every raw run subtree.
An existing file is never overwritten. Validation and serialization finish before
the output is created exclusively. Errors return stable codes and do not echo
annotation content or local paths.

## Annotation input

`AnnotationDocument` is a strict Pydantic contract and rejects unknown fields.

- `source_knowledge`: a complete `KnowledgeVersion`, identical to both sides'
  snapshots.
- `provenance`: annotation source. An agent-written draft uses
  `authorship: "agent_authored"` and
  `calibration_status: "pending_human_calibration"` with no calibrator or time.
  Only a real human calibration may set `human_calibrated` and provide a source
  and timezone-aware timestamp.
- `sentences`: per-sentence control/treatment behaviour judgments and trace
  references. Source text is addressed by half-open UTF-8 byte ranges; ranges
  are ordered, non-overlapping, cover the whole text including whitespace, and
  carry a SHA-256 of the substring.
- `candidate` (optional): target text, source identity, content hash, and
  per-sentence rationales. Its status is fixed to `draft_unvalidated`; no target
  version number is allocated.

Each trace location may name a request `call_id`, `step_id`, and in-step
`ordinal`, plus an artifact or event line in the manifest. The builder cross-binds
these to the episode's `request_evidence`; step references must come from a
verified `steps.jsonl`. Annotations store evidence locations and judgments, not
copies of observations, prompts, or provider responses.

## Reading the result

The builder computes pair identity, PairResult, PairProvenance, import integrity,
both run/read-back summaries, code provenance, and prepared-request exposure.
Annotations cannot override these fields. Availability and each prepared
request's exposure are stored separately; whole-block `full` / `absent` results
stay at request level and are not extrapolated to per-sentence `partial` or
`unknown`. Episode-level conformance and causal effect stay `unknown`.

Behaviour judgments and candidate rationales remain agent-authored drafts unless
a real human calibration updates the annotation. A pair index and a two-sided
integrity check are not human calibration, a global conformance proof, or a
causal conclusion. The diagnosis command does not persist candidates; see
[API](api.md) for candidate, version, and decision records.
