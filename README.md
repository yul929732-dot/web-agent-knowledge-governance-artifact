# GuideKeeper

Evidence-Grounded Knowledge Governance for Web Agents

Repository: `guidekeeper`

https://github.com/yul929732-dot/guidekeeper

GuideKeeper is a local console for tracing how a web agent's operational knowledge is diagnosed,
revised, and reactivated. It records the requests, observations, actions, and
knowledge exposure behind each run; keeps knowledge versions immutable; and
requires comparison, validation, and a human decision before a candidate becomes
active.

This repository is the artifact for the accompanying demo paper.

## What it does

- Replay a run and inspect requests, observations, actions, budget, and knowledge exposure.
- Compare a knowledge-on/off pair without reporting a descriptive difference as a causal gain.
- Draft a candidate revision and record why it has not passed validation.
- Review the candidate, its evidence, and the human decision, then see which version the next run will use.

## Quick start (offline sample data)

Python 3.12, `uv`, and Node 24 are required. Versions are pinned in `uv.lock` and
`web/package-lock.json`.

```sh
uv sync --locked --extra server --no-editable

cd web
npm ci
npm run dev
```

Open `http://127.0.0.1:5173/`. This path needs no API, model key, or WorkArena
instance: when `/health` is unreachable, the console reads the bundled sample
data and shows `sample data` in the header. Do not start `wkg serve` at the same
time, or the console will switch to API-backed data.

The command-line entry point is `wkg` (Python package
`web_agent_knowledge_governance`).

## Use the API with real or imported data

In a second terminal:

```sh
uv run --no-sync wkg serve
```

With the frontend still on `http://127.0.0.1:5173/`, Vite proxies `/api` to
`8000`; refresh to read API data. The API reads
`~/.local/share/web-agent-knowledge-governance` by default. With no runs, the
console shows an empty state.

To serve the built console from `8000` instead, build it first:

```sh
cd web
npm run build
```

Then start (or restart) `wkg serve`; it mounts `web/dist` at startup.

Import the included derived pair:

```sh
uv run --no-sync wkg import-pair docs/evidence/asset-sort-pair-result.json \
  --provenance docs/evidence/asset-sort-pair-provenance.json
```

Its result is `WATCH` / `unknown`. This is a descriptive result and contains no
raw trace.

## What is in the box

- `src/web_agent_governance/`: contracts, evidence store, governance, runtime adapters, API, and CLI.
- `web/`: React console; English by default, with a Chinese toggle in the header.
- `tests/`: offline unit and API tests; integration and browser tests are explicit opt-ins.
- `docs/evidence/`: the WorkArena pair used as the CLI `import-pair` example; the bundled UI sample is the autocomplete record in `web/src/next/demo.ts`.
- `docs/`: architecture, reproduction, API, data boundaries, and limitations.

## Data boundaries

- The repository does not contain raw episodes, SQLite databases, browser screenshots, ServiceNow records, or account credentials.
- `execution_commit` in the provenance points to the our private development repository and does not resolve here; use the artifact hashes and the paper instead.
- Running real WorkArena tasks requires your own instance and model key in `.env`. No credentials are included.

## Known limitations

- One diagnostic K-on/K-off pair for the autocomplete case; K-on failed and K-off succeeded on the same seed and initial state. The comparison is `failed` / `causal_effect=not_supported`; it is a record, not a causal claim.
- Zero verified golden cases; we do not report a knowledge gain, non-inferiority, or a DELEGATE effect.
- Model identifiers are runtime aliases, not frozen weights.
- The bundled sample data is for interface demonstration only, not a research result.

## Development and checks

```sh
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy
uv run --no-sync pytest -q tests/unit tests/api

cd web
npm run typecheck
npm run lint
npm run format
npm run build
```

Real-run and browser tests are explicit opt-ins: `WKG_TEST_RUNTIME=1`,
`WKG_BROWSER_TESTS=1`. They need a local browser or a WorkArena instance.

## Citation and license

- Citation metadata is in `CITATION.cff`.
- Code (`src/`, `web/`, `tests/`, `configs/`, `scripts/`) is Apache-2.0; see `LICENSE`.
- Documentation (`docs/`, README text) and the derived `docs/evidence/*.json` are CC BY 4.0; see `LICENSE-docs`. Keep the authors, title, and repository link when reusing them.
- Third-party dependencies and upstream projects are listed in `NOTICE`; each keeps its own license.
