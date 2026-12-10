# Contributing

## Environment

- Python 3.12, `uv`, and the `src/` layout. Dependencies are locked in `uv.lock`.
- Node 24 for the frontend; dependencies are locked in `web/package-lock.json`.
- Do not modify upstream packages or bypass dependency resolution.

```sh
uv sync --locked --extra server --no-editable
cd web && npm ci && cd ..
```

## Code conventions

- Type public interfaces. Pydantic models reject unknown fields.
- English identifiers; comments explain the constraint and its reason.
- Ruff uses line length 100 with E/F/I/UP. Mypy checks first-party code.
- New dependencies or architectural changes need a PR note with the trade-off
  and interface impact.

## Checks

Run the checks that match the change. The default set needs no model or
WorkArena instance.

```sh
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy
uv run --no-sync pytest -q tests/unit tests/api
```

Frontend:

```sh
cd web
npm run typecheck
npm run lint
npm run format
npm run build
```

If the OpenAPI contract changes, export it and regenerate the TypeScript types;
see the README.

## Pull requests

The public repository keeps a single `main` branch. Open a pull request against
`main`; do not create long-lived stream branches here. State the purpose, the
checks you actually ran, and any interface or data effect. Leave unrun checks
explicit rather than implying they passed.

## Data and credentials

- Keep keys and instance credentials in the ignored local `.env`. Never commit
  them, print them, or write them into experiments.
- Raw run files, SQLite indexes, screenshots, and ServiceNow records stay outside
  the repository. Public evidence is a reviewed, derived result.
- Report availability, exposure, conformance, and causal effect separately.
  A descriptive pair or a valid read-back is not a causal result.
- Record infrastructure failures, task failures, and budget exhaustion
  separately. Engineering smoke runs are not WorkArena performance results.
- Label agent-authored annotations and human calibrations honestly.
