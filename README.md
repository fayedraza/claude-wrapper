# Claude Wrapper

A web app that replaces the terminal for AI agent orchestration and hand-off.
See `_bmad-output/planning-artifacts/` for the PRD, Architecture spine, and
UX design specs that govern this build.

## Prerequisites

- Node.js (for `frontend/`)
- Python 3.12+ and [`uv`](https://docs.astral.sh/uv/) (for `backend/`)
- Docker + Docker Compose (for local Redis)

## Quick start

`scripts/dev.sh` starts Redis (best-effort), the backend, and the frontend
together, checking `ANTHROPIC_API_KEY` up front so a missing key fails fast
with a clear message instead of a 502 from the Settings feature:

```bash
scripts/dev.sh            # start everything
scripts/dev.sh --status   # check what's up
scripts/dev.sh --stop     # stop what it started
```

Logs land in `.dev/logs/`. See below for what it's doing step by step, or to
run pieces individually.

## 1. Start Redis

Redis will be used at runtime as the LangGraph checkpoint store (AD-9) once
that wiring lands in a later story — this story only provisions the local
service. Start it via Docker Compose before running the backend:

```bash
docker compose up -d redis
```

Verify it's up (if `redis-cli` isn't installed locally, run it inside the
container instead):

```bash
redis-cli -h localhost -p 6379 ping
# or: docker compose exec redis redis-cli ping
# -> PONG
```

To stop it:

```bash
docker compose down
```

## 2. Backend (FastAPI)

Install dependencies and run the dev server from `backend/`:

```bash
cd backend
uv sync
uv run uvicorn gateway.main:app --reload --timeout-graceful-shutdown 2 --port 8000
```

Verify it's up:

```bash
curl -sf localhost:8000/health
# -> {"status":"ok"}
```

### Signing in to hosted MCP servers (`CLAUDE_WRAPPER_BACKEND_PORT`)

When an agent needs a company's own hosted MCP server that signs you in
(Slack, Notion, ...), the browser comes back to
`http://localhost:<port>/api/oauth/callback`. The port comes from
`CLAUDE_WRAPPER_BACKEND_PORT` (default `8000`), never from the request.
If you run the backend on another port, set it to match, and add that
redirect URL to any app you create for a server that needs your own client
ID. The backend logs the redirect URL at start, and warns when `--port`
differs from it.

```bash
CLAUDE_WRAPPER_BACKEND_PORT=8010 uv run uvicorn gateway.main:app --port 8010
```

### Settings Router (`/api/settings/propose`)

The Settings feature classifies natural-language requests via Claude
(`anthropic.Anthropic()`, env-based auth) and needs credentials to work
locally. Export `ANTHROPIC_API_KEY` before starting the backend (see
`backend/.env.example` for the variable name), or run `ant auth login`
instead. Without either, a Settings request fails with a `502
settings.llm_error` response — the gateway still surfaces the app's error
envelope, not a crash, it just has no credentials to call Claude with.

## 3. Frontend (Next.js)

Install dependencies and run the dev server from `frontend/`:

```bash
cd frontend
npm install
npm run dev
```

Then open [http://localhost:3000](http://localhost:3000).

## Project layout

See the Architecture spine's Source Tree
(`_bmad-output/planning-artifacts/architecture/architecture-claude-wrapper-2026-08-30/ARCHITECTURE-SPINE.md`)
for the full, authoritative directory map. At a glance:

- `frontend/` — Next.js 16 app (TypeScript, App Router, Tailwind CSS)
- `backend/gateway/` — FastAPI app, WebSocket/SSE handlers
- `backend/brain/` — Settings Router + Meta-Planner (later stories)
- `backend/engine/` — LangGraph orchestrator/workers/checkpoint (later stories)
- `backend/dynamic_tools/` — FastMCP bridge synthesis (later stories)
- `backend/telemetry/` — opt-in usage telemetry emission (deferred to v2)
- `docker-compose.yml` — local Redis 8.x service
