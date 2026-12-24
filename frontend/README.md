# Nuri-Quant Frontend

The Nuri-Quant dashboard: Next.js 16, React 19, Tailwind CSS 4 and shadcn/ui,
with a dark-only theme. Architecture and contribution rules are in
[`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md) and [`CONTRIBUTING.md`](../CONTRIBUTING.md).

## Setup

```bash
npm ci
```

The dashboard reads data from the FastAPI backend. Start it from the
repository root with `make api`, or start both with `make start`.
Open `http://localhost:3000` for the dashboard and check `http://localhost:8001/api/health`
for API liveness. [Fresh-clone walkthrough](../docs/FRESH_CLONE_SETUP.md)

| Variable | Purpose |
|----------|---------|
| `NEXT_PUBLIC_API_URL` | Backend URL for the `/api/*` rewrite (default `http://localhost:8001`). A host name other than `localhost` must be listed in the API's `NURI_API_ALLOWED_HOSTS` |
| `DASHBOARD_PASSWORD` | Enables cookie authentication when set. When unset, `next dev` serves the dashboard without sign-in and `next start` answers 503 on every request. Changing it signs out every device. Read from `frontend/.env.local`, not the repository-root `.env` |
| `API_KEY` | Server-side only. Needed when the API runs with `API_AUTH_ENABLED=true`: the same value as `API_KEY` in the repository-root `.env`. `src/proxy.ts` adds it as `Authorization: Bearer` to `/api/*` requests that carry a valid login cookie, and Server Components send it on their direct API calls (`src/lib/backend-auth.ts`). It is sent only while `DASHBOARD_PASSWORD` is set and never reaches the browser. Do not prefix it with `NEXT_PUBLIC_` |
| `AUTH_SECRET` | Optional secret mixed into the cookie signing key; changing it also signs out every device. Use a long random value, for example `openssl rand -hex 32`. See [Sign-in cookie](#sign-in-cookie) |

### Sign-in cookie

The login cookie carries its issue time and a signature. `src/proxy.ts` checks both
on every request and refuses a cookie 7 days after login; using the dashboard does
not extend it. The signing key is derived from `DASHBOARD_PASSWORD` and `AUTH_SECRET`
(`src/lib/auth-token.ts`). Restart the server after changing either value. There is no
server-side session list, so going back to an earlier pair of values makes its unexpired
cookies valid again.

The cookie is `HttpOnly`, `SameSite=Strict`, `Path=/` and lasts 7 days. It is `Secure`
only when the login request arrived over https or carries `X-Forwarded-Proto: https`
from a TLS-terminating proxy. Browsers drop a `Secure` cookie set over plain http on any
host other than `localhost`, so a plain-http address gets a cookie without `Secure`.

Without `AUTH_SECRET`, or with a guessable one, the password is the only secret behind the signature. Someone
who obtains a cookie can then test password guesses offline. The slow key derivation
makes each guess expensive but does not protect a weak password, so set
a random `AUTH_SECRET` or use a long random password.

## Architecture

![Dashboard page requests and API routes through Next.js to FastAPI and SQLite](../.github/assets/frontend-architecture.svg)

The production API binds to loopback. Browser API calls use relative URLs through Next.js. [Production processes](../docs/ARCHITECTURE.md#processes-and-deployment)

## Commands

```bash
npm run dev            # development server on :3000
npm run build          # production build
npm run start          # serve the production build
npm run lint           # eslint + oxlint
npm test               # vitest
npm run test:coverage  # vitest with coverage
npm run test:e2e       # Playwright
```

`npm run test:e2e` starts the backend from the repository-root `.venv` and the
Next.js dev server, or reuses them if they are already running
(`playwright.config.ts`). Run `make setup` first.
CI seeds a database before running the browser suite. For a manual check of a
production build, run `npm run build` and then `npm run start` with the backend
running. [CI and testing](../docs/ARCHITECTURE.md#cicd-pipeline-main-ci-cdyml)

[Vitest 5.1.2 with jest-dom 8](https://github.com/testing-library/jest-dom/releases/tag/v8.0.0) backs the unit suite. Test counts and the latest CI results are in [ARCHITECTURE: Testing](../docs/ARCHITECTURE.md#testing).

## Structure

- Data pages generally use Server Components with `force-dynamic` and fetch
  through `fetchAPI()` in `src/lib/api.ts`. Interactive pages, including `/login`
  and `/portfolio`, use Client Components.
- Next.js rewrites `/api/*` to the FastAPI backend (`next.config.ts`).
- The live indicator (`src/lib/use-stream.ts`) keeps one `/api/stream` connection across pages. It does not
  connect on `/login`, and it closes when an expired session returns there. A successful sign-in opens `/` as a
  new document, because the client router can still hold the redirect to `/login` it prefetched before sign-in (#2265).
- `formatMoney()` in `src/lib/format.ts` picks KRW or USD from the ticker or currency.
- Signs and colors on the Strategy page and in the shared tables (`src/components/ui/client-table.tsx`,
  `src/components/ui/excess-win-rate.tsx`) follow these rules (#2271, #2276, #2283):
  - Returns and differences (drift, excess win rate) carry a sign. Gains are green, losses are red and zero is neutral.
  - A win rate is a level, not a return: `60.0%`, without a sign or gain/loss color. The bars of
    `src/components/evidence/signal-performance-chart.tsx` are colored by drift status, not by the win rate.
  - Maximum drawdown is always neutral.
  - In the Strategy page's crisis table, the sign shows the strategy's own return and the color compares it with SPY; a tie is neutral.
- The Strategy page shows only results the API returns. It makes no fixed significance claim (#2287).
- UI strings are Korean constants in `src/lib/strings.ts`.
- Tests live in `src/__tests__/`, next to the code they cover, and in `e2e/`.
