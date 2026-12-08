# Contributing

Thanks for helping. Multi-Agent Hub is a Windows desktop app; you need Windows 10 or 11 to run it.

## Setup

- Python via [uv](https://docs.astral.sh/uv/) (the Python version is pinned in `backend/.python-version`;
  uv installs it).
- Node.js 22 for the UI, and Rust (stable) only if you build the desktop shell.
- The Claude Code CLI, the Codex CLI and/or Ollama, signed in with **your own** accounts, only to use
  the app or run the live tests. The normal test suite needs none of them.

```powershell
cd backend; uv sync; uv run pytest          # backend tests (fake Claude, Codex and Ollama)
cd backend; uv run pytest --cov --cov-report=term:skip-covered   # the same with the coverage report CI prints
cd backend; uv run ruff check --fix; uv run ruff format   # backend lint and format
cd backend; uv run mypy                     # backend type check
cd frontend; npm ci; npm run typecheck; npm run build
cd frontend; npx biome check --write .     # UI lint, format and import order
cd frontend; npm run tauri dev              # the desktop app from source
```

[`docs/architecture/`](docs/architecture/README.md) describes how each part works; `AGENTS.md` (read by Claude Code through `CLAUDE.md`) has the rules for AI agents.

## Pull requests

- Branch off `staging` and open your pull request into **`staging`** (not `main`). CI runs ruff, mypy and the backend
  tests on Windows (with a coverage report on the run's summary page, no minimum), Biome, the UI typecheck and
  build, and the version check; it must pass before merging.
  Passing commits on `staging` reach `main` automatically. See `RELEASING.md`.
- Add a line under **Unreleased** in `CHANGELOG.md` for anything a user would notice.
- Schema changes need an Alembic migration (`uv run alembic revision --autogenerate -m "..."`) that only
  adds; `tests/core/test_release_upgrades.py` checks that released databases still upgrade without losing rows.
- Never add code that reads, stores or sends the Claude or Codex login tokens. The app drives the official
  CLIs under the user's own sign-in and must stay that way.
- Live tests (`HUB_LIVE_CLAUDE=1`, `HUB_LIVE_CODEX=1`, `HUB_LIVE_OLLAMA=1`) use your own accounts and run
  only on your machine; CI never has credentials.
