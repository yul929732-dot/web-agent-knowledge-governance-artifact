# API

All paths start with `/api/v1`. Responses use JSON; errors use `ErrorView` with
`code`, `message`, and `request_id`. The API is intended for a local console:
`actor` is a declared human identifier, not an authentication or calibration
proof.

The source of truth is the OpenAPI schema:

```sh
uv run --no-sync wkg export-openapi --output /tmp/wkg-openapi.json
```

## Runs, pairs, and artifacts

| Method / path | Purpose |
| --- | --- |
| `GET /health` | Health and worker view |
| `GET /catalog` | Available run catalog |
| `POST /jobs` | Enqueue an engineering preset |
| `GET /jobs` | Job summaries, paginated |
| `GET /jobs/{run_id}` | Job detail |
| `GET /pairs` | Derived pair results |
| `GET /pairs/{pair_id}` | Pair detail |
| `GET /runs/{run_id}/episode` | Episode view |
| `GET /runs/{run_id}/events` | Event page |
| `GET /runs/{run_id}/steps` | Step page |
| `GET /runs/{run_id}/artifacts/{artifact_id}` | Verified public artifact |

A pair result is descriptive unless task-scoped isolation and validation records
say otherwise. `GET /pairs` can be served without raw traces; full run links are
returned only when local integrity checks pass. Pairs are imported with
`wkg import-pair`, not through a POST endpoint.

## Knowledge versions

| Method / path | Purpose |
| --- | --- |
| `POST /knowledge/versions` | Register an immutable version |
| `GET /knowledge/{oku_id}/versions` | Page through versions |
| `GET /knowledge/{oku_id}/versions/{version}` | Version content and hash |
| `GET /knowledge/{oku_id}/active` | Active pointer, version, and decision record |
| `POST /knowledge/{oku_id}/decisions` | Append a human decision |
| `GET /knowledge/{oku_id}/decisions` | Page through decisions |

Version keys are `(oku_id, version)`. Content, SHA-256, purpose, scope, placement,
and lifecycle are immutable after registration. Re-registering the same content
returns the existing record and never changes the active pointer.

## Candidates

| Method / path | Purpose |
| --- | --- |
| `POST /candidates` | Submit a candidate draft |
| `GET /candidates` | List candidates, optionally by `oku_id` |
| `GET /candidates/{candidate_id}` | Candidate, evidence, status, decision |

A candidate binds a source version, a target content hash, optional pair or
research evidence, and its generation source. Its draft stays
`draft_unvalidated`; the target version is allocated only when a decision
activates or retires it.

## Decisions

Every decision carries `operation_id`, `actor`, a non-empty `reason`, and the
strict integer `expected_revision`. `operation_id` is globally unique inside one
store; replaying the same request returns the first record, while reusing the ID
with a different body returns `409`.

| Action | Basis | Reference | Effect |
| --- | --- | --- | --- |
| `initialize` | `baseline_selection` | `target_version` | Select an active baseline when no pointer exists |
| `reject` | `withhold` | `candidate_id` | Reject a pending candidate; pointer unchanged |
| `activate` | `engineering_only` or `research_validation` | `candidate_id`; research also needs `validation_id` | Create and select an active version |
| `retire` | `engineering_only` or `research_validation` | `candidate_id`; research also needs `validation_id` | Create and select a retired version |
| `rollback` | `restore` | `target_version` | Restore a version that was active before |

`candidate_id` and `target_version` are mutually exclusive. Research activation
or retirement requires a passing validation record that matches the candidate,
its content, and its comparison source; otherwise the API returns
`research_validation_required`. `engineering_only` is limited to engineering
smoke candidates.

Activation, retirement, and registration are sorted by `MAX(version) + 1` inside
a write lock. A stale candidate cannot become active after the pointer moved. A
failed decision leaves no new version or accepted record.

## Pagination and concurrency

List endpoints accept `limit` (1–50) and a cursor; `next_cursor` is absent on the
last page. Mutations check the expected revision before writing. The active
pointer, version, and decision record are read in one transaction; do not infer
the pointer from the largest version or from a candidate's status.

Common errors:

- `404`: `version_not_found`, `candidate_not_found`, `active_not_found`
- `409`: stale revision, immutable version conflict, scope mismatch, operation ID conflict, candidate already decided, missing or mismatched research validation
- `422`: invalid request or an unchanged candidate
