# Architecture

The repository has three layers that share one evidence store.

```mermaid
flowchart LR
  R[Runtime adapter<br/>AgentLab / BrowserGym] --> E[Evidence store<br/>files + SQLite index]
  E --> G[Governance<br/>versions, candidates, decisions]
  G --> C[Console / API<br/>FastAPI + React]
  C --> G
  E --> C
```

## Runtime and evidence

A run freezes its selected knowledge version, task configuration, model settings,
and selection record before execution. The adapter records the prepared model
requests, public responses, observations, actions, budget events, and the exact
knowledge block exposed after prompt budgeting. Records are linked by run, step,
and request IDs; referenced files carry SHA-256 hashes.

The evidence store keeps raw run files outside the repository and a SQLite index
for lookup. Availability, exposure, behavioural conformance, and causal effect
are separate fields. A valid read-back only proves file integrity; it does not
prove task success or a causal effect.

## Governance

Knowledge versions are immutable and keyed by `(oku_id, version)`. A version has a
content hash, purpose, task scope, placement (`language`, `guard`, or `model`),
and lifecycle (`active` or `retired`). Registration never changes the active
pointer.

A candidate is a proposed edit bound to a source version and evidence. It moves
through `pending`, `rejected`, `activated`, or `retired`; its draft remains
`draft_unvalidated` until a human decision. `activate` and `retire` create a new
version, append a decision record, and update the active pointer in one
transaction. `reject` does not change the pointer; `rollback` restores a version
that was active before. Decisions require an `operation_id`, an actor, a reason,
and the expected revision, which makes retries idempotent and stale writes
detectable.

## Presentation

The FastAPI app exposes read and decision endpoints under `/api/v1` and can serve
the built React console from `web/dist`. The console reads the run index, a pair
result, knowledge versions, candidates, and decisions. It does not start models,
workers, or WorkArena runs from the page.

The contract source of truth is the OpenAPI schema exported by
`wkg export-openapi`; `web/src/api/generated.ts` is generated from it.

## Design boundaries

- One worker executes engineering presets; real WorkArena runs are explicit CLI
  invocations, not page actions.
- Raw traces stay outside the repository. The public evidence file is a derived
  pair result, not a replayable episode.
- A pair result marked `WATCH` with `causal_effect=unknown` is descriptive. It
  must not be reported as a knowledge gain, non-inferiority, or DELEGATE effect.
