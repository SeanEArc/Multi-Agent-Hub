# Multi-Agent Hub frontend

React + TypeScript UI (Vite). Runs in the browser for now; the desktop shell comes later.

## Run (development)

Start the backend first (`uv run python -m app.main` in `backend/`), then:

```powershell
cd frontend
npm install   # first time only
npm run dev
```

Open http://localhost:5173. Vite forwards `/api` to the backend at `http://127.0.0.1:8765`
(override with the `HUB_API_URL` shell environment variable before starting Vite):

```powershell
$env:HUB_API_URL="http://127.0.0.1:8765"
npm run dev
```

The current Vite config reads this from the process environment, not from a
frontend `.env` file. It controls the development proxy only. The browser uses
relative `/api` URLs, including for event streaming. No frontend secrets are needed.

The proxy also adds the backend's API token to every request. It reads the token from
`../backend/data/token` (or `HUB_TOKEN_FILE`) on each request, so start the backend at
least once first. Requests get 401 until that file exists.

## Check and build

```powershell
npm run typecheck
npm run build      # output in dist/
```

## Layout

- `src/api/`: backend types and calls, one file per area; `index.ts` builds the `api` object
- `src/features/`: one folder per part of the UI: `session/` (with `transcript/` and `useSessionStream.ts`, live session updates over server-sent events), `settings/`, `dashboard/`, `preview/`, `history/`
- `src/components/`: UI parts more than one feature uses (agent badges, model picker, composer controls)
- `src/lib/`: helpers more than one feature uses (connection, formatting, attachments, progress, theme)
- `src/styles/`: the stylesheet in ordered slices imported by `index.css`; theme tokens (dark default, light via system setting) are in `01-theme.css`
