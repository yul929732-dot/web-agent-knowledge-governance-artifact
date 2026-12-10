# Console

Node 24 is required. From this directory:

```sh
npm ci
npm run dev      # http://127.0.0.1:5173, proxies /api to :8000
npm run build    # outputs dist/
npm run test:e2e # Playwright, opt in with a local browser
```

The console reads the API at `/api/v1`. To see bundled sample data, run only the
frontend and leave the API down.
