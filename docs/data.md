# Data

## Included

- `docs/evidence/asset-sort-pair-result.json`: one derived pair result for the
  Asset sort task.
- `docs/evidence/asset-sort-pair-provenance.json`: run IDs, hashes, source phase,
  integrity status, and the explicit limitations of that pair.
- `configs/`: task, model-budget, and experiment configuration examples.
- `tests/fixtures/`: small offline fixtures used by the test suite.

The pair file contains no raw requests, observations, browser screenshots,
ServiceNow records, or account identifiers. It is a derived result, not a
replayable episode, and cannot be used to reconstruct the original trace.

## Not included

- Raw episodes and run directories.
- The SQLite index (`index.sqlite3`) and its write-ahead log.
- Browser screenshots, HTML dumps, and model request/response bodies.
- WorkArena instance state, user records, or credentials.
- The private development repository and its history.

`execution_commit` in the provenance points to the private development
repository. It does not resolve in this repository; use the artifact hashes and
the paper for provenance.

## Running with your own data

Real runs require an approved WorkArena instance and a model key. Put credentials
in `.env` (never commit it), run `wkg workarena-check`, then `wkg workarena-run`.
Raw output stays in a local data root, by default
`~/.local/share/web-agent-knowledge-governance/`. Copy only reviewed, derived
results into the repository.

## Licensing

Code is Apache-2.0. Documentation and the derived JSON files under `docs/` are
CC BY 4.0; see `LICENSE` and `LICENSE-docs`. Third-party projects keep their own
licenses; see `NOTICE`.

The derived pair is provided for research verification. It does not grant rights
to any ServiceNow instance, dataset, or third-party model output.
