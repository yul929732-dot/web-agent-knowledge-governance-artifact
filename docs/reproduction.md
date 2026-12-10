# Reproduction

## Offline checks

```sh
uv sync --locked --extra server --no-editable
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy
uv run --no-sync pytest -q tests/unit tests/api
```

These checks do not call a model or a WorkArena instance. Integration and browser
tests are opt-in with `WKG_TEST_RUNTIME=1` and `WKG_BROWSER_TESTS=1`.

## Sample-data console

The bundled sample data is used only when the API is unreachable.

```sh
cd web
npm ci
npm run dev
```

Open `http://127.0.0.1:5173/` and confirm the header shows `sample data`. Do not
start `wkg serve` while checking this path: a reachable `/health` switches the
console to API-backed data and the sample data disappears.

## API-backed console

```sh
uv run --no-sync wkg serve
```

Keep the frontend on `5173` and refresh; Vite proxies `/api` to `8000`. To serve
the built console from `8000`, run `npm run build` first and then start (or
restart) `wkg serve`; it mounts `web/dist` at startup.

The API reads `~/.local/share/web-agent-knowledge-governance` by default. With no
runs, the console shows an empty state.

## Import the included pair

```sh
uv run --no-sync wkg import-pair docs/evidence/asset-sort-pair-result.json \
  --provenance docs/evidence/asset-sort-pair-provenance.json
```

The pair is imported into the default data root. Read it back with:

```sh
curl http://127.0.0.1:8000/api/v1/pairs
```

Expected result: `WATCH` / `unknown`. The file is a derived result and does not
contain raw requests, observations, accounts, or a replayable episode.

## Optional: real WorkArena runs

Real runs need your own approved WorkArena instance, an explicit instance
allow-flag, and a model key in `.env`. Start with `wkg workarena-check`; only then
run the task. Read `configs/README.md` before editing a historical config. The
repository does not include credentials, instance state, or raw traces.
