# Secretary Schedule Backend

FastAPI + PostgreSQL backend for the **Secretary Schedule Assistant** — a multi-user scheduling API with UUID primary keys, optimistic concurrency control, AI-assisted schedule proposals (SSE streaming), and an automated email reminder worker. Paired with [Secretary Schedule Frontend](https://github.com/Minhhai3105/secretary-schedule-frontend).

## Features

- **Authentication, Profile & Session Security:** Argon2 password hashing, short-lived JWT access tokens, rotating HTTP-only refresh token cookies, replay-attack session revocation, in-app profile update & password change (`PATCH /api/auth/me`, `POST /api/auth/change-password`), and token-based password reset via SMTP.
- **Schedule Management, Conflict Detection & `.ics` Export:** Full schedule CRUD with a monotonically increasing `version` column to prevent lost updates on concurrent edits, overlap checks (`GET /api/schedules/conflicts`), and RFC 5545 `.ics` export (single schedule or date range).
- **AI Schedule Assistant (Official Google Gemini API + SSE):** OpenAI-compatible `POST /v1/chat/completions` endpoint calling Google's official Gemini OpenAI-compatible API (`https://generativelanguage.googleapis.com/v1beta/openai`, default `gemini-2.5-flash`) with strict JSON Schema output, server-side validation, persistent account-scoped chat history, and explicit confirm/cancel workflow for AI proposals.
- **Email Reminders & Delivery Audit:** Configurable per-user reminder lead times, HTML + plain-text email templates, concurrent-safe (`FOR UPDATE SKIP LOCKED`) worker (`scripts/reminder_worker.py`, optional embedded FastAPI worker, and cron-triggered `POST /internal/reminders/run`), plus full delivery/attempt audit logs.
- **Reliability & Protection:** In-memory sliding-window rate limiting on auth & chat endpoints (`429` + `Retry-After`), `X-Request-ID` access logging middleware, and PostgreSQL database readiness probe (`GET /health/ready`).
- **Schema Migrations & Testing:** Reproducible PostgreSQL migrations via Alembic (`001` → `002` → `003`), PostgreSQL-backed integration tests (`80` cases), and a 10-concurrent-user load test (`scripts/load_test.py`).

## Tech Stack

| Layer | Technology |
| --- | --- |
| API Framework | FastAPI, Uvicorn, Pydantic v2 (Python 3.14) |
| Database | PostgreSQL 18, SQLAlchemy 2, `psycopg` 3, Alembic |
| Auth & Security | PyJWT, Argon2 (`pwdlib`), HTTP-only rotating refresh cookies |
| AI Integration | Official Google Gemini API (OpenAI-compatible `v1beta/openai`, default `gemini-2.5-flash`) |
| Email Worker | Python `smtplib` + background polling worker |
| Containerization | Docker & Docker Compose (`compose.yaml`) |

## Architecture Overview

```mermaid
flowchart LR
  FE["Vue 3 Frontend (:5173)"] -->|"JWT + Refresh Cookie"| API["FastAPI App (:8000)"]
  API --> PG["PostgreSQL 18"]
  API -->|"POST /v1/chat/completions"| AI["Google Gemini API (v1beta/openai)"]
  Worker["Reminder Worker (scripts/reminder_worker.py)"] --> PG
  Worker -->|"SMTP"| Mail["SMTP Mail Server"]
  API -->|"Password Reset Email"| Mail
```

## Project Structure

```text
secretary-schedule-backend/
├── app/
│   ├── api/            # Route handlers (auth, schedules, chat, chat_completions, reminders, audit, internal)
│   ├── core/           # JWT, refresh tokens, password hashing, reset tokens, sliding-window rate limiter
│   ├── db/             # SQLAlchemy engine, session dependency, Base
│   ├── models/         # ORM models (users, schedules, chat_messages, chat_proposals, reminders, email audit)
│   ├── schemas/        # Pydantic request/response schemas & JSON Schema chat contract
│   └── services/       # Gemini AI client, SSE streaming, RFC 5545 .ics export, HTML email templates, mailer, reminders
├── docker/
│   └── init-db.sql     # PostgreSQL role/database bootstrap
├── docs/               # Docker guide, API status, chat-completions contract, SSE verification
├── migrations/         # Alembic migrations (001_initial_schema → 002_related_person_me → 003_chat_messages)
├── scripts/
│   ├── load_test.py        # 10-concurrent-user multi-flow load test
│   ├── reminder_worker.py  # One-shot or continuous email reminder worker
│   └── verify_sse.py       # Real-HTTP SSE streaming verification probe
├── tests/              # PostgreSQL-backed integration & migration test suite
├── Dockerfile
└── compose.yaml
```

## API Overview

Interactive Swagger documentation is available at `/docs`, process liveness at `/health`, and PostgreSQL readiness at `/health/ready`.

| Area | Key Endpoints |
| --- | --- |
| Auth & Account | `POST /api/auth/register`, `POST /api/auth/login`, `POST /api/auth/refresh`, `POST /api/auth/logout`, `GET /api/auth/me`, `PATCH /api/auth/me`, `POST /api/auth/change-password` |
| Password Reset | `POST /api/auth/forgot-password`, `POST /api/auth/reset-password` |
| Schedules | `GET/POST /api/schedules`, `GET /api/schedules/history`, `GET /api/schedules/conflicts`, `GET /api/schedules/export.ics`, `GET/PATCH /api/schedules/{id}`, `POST /api/schedules/{id}/cancel`, `GET /api/schedules/{id}/ics` |
| AI Chat & Proposals | `GET /v1/models`, `POST /v1/chat/completions` (SSE), `GET/POST /api/chat/messages`, `POST /api/chat/proposals/{id}/confirm`, `.../cancel` |
| Reminders & Audit | `GET/PUT/PATCH /api/reminder-settings`, `GET /api/email-deliveries`, `GET /api/email-deliveries/{id}` |
| Ops / Health | `GET /health`, `GET /health/ready`, `POST /internal/reminders/run` (`X-Cron-Secret`) |

See [docs/backend_status.md](docs/backend_status.md) for the complete API status and known limits.

## Quick Start

### Option A: Docker Compose (Recommended)

See [docs/docker.md](docs/docker.md) for running PostgreSQL 18 and FastAPI together in Docker.

### Option B: Local Setup (Python 3.14 + PostgreSQL 18)

1. Copy `.env.example` to `.env` and fill in your local PostgreSQL URL, a random `JWT_SECRET` (at least 32 characters), and optional AI/SMTP settings. Never commit `.env`.
2. Export `.env` into your shell (the app reads OS environment variables directly) and start the server:

```sh
python3.14 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt

set -a; . ./.env; set +a
./.venv/bin/python -m alembic upgrade head
./.venv/bin/python -m uvicorn app.main:app --reload
```

> **Deployment note:** Keep `AUTH_COOKIE_SECURE=1` behind HTTPS in production. Set `AUTH_COOKIE_SECURE=0` only for local HTTP development.

## Email Reminder Worker

Run once (manual check or external cron) or continuously alongside FastAPI:

```sh
./.venv/bin/python -m scripts.reminder_worker --once
./.venv/bin/python -m scripts.reminder_worker --interval 30
```

> Multi-worker concurrency is protected by PostgreSQL row locks (`FOR UPDATE SKIP LOCKED`) and idempotent `event_key`s. On single-container free-tier hosts (like Render), enable `EMBEDDED_REMINDER_WORKER=1` (polls inside FastAPI lifespan) and/or trigger `POST /internal/reminders/run` with `X-Cron-Secret: $REMINDER_CRON_SECRET` from an external cron job.

## Database Migrations

The Alembic migration chain is `001_initial_schema.py` → `002_related_person_me.py` → `003_chat_messages.py` (single head `003`):

- Fresh databases: run `alembic upgrade head`.
- Legacy development databases that previously had duplicate `002` revisions: revision `003` handles both legacy states safely without resetting data—simply run `alembic upgrade head`.
- Uvicorn startup and `/health` do not automatically execute migrations.

## Testing

Ensure `DATABASE_URL` points to a PostgreSQL database where the application role can create and drop temporary test schemas:

```sh
# Full test suite
./.venv/bin/python -m unittest discover -s tests -v

# Individual test modules
./.venv/bin/python -m unittest tests.test_auth -v
./.venv/bin/python -m unittest tests.test_schedules -v
./.venv/bin/python -m unittest tests.test_ics_export -v
./.venv/bin/python -m unittest tests.test_chat_ai -v
./.venv/bin/python -m unittest tests.test_chat_proposals -v
./.venv/bin/python -m unittest tests.test_chat_history -v
./.venv/bin/python -m unittest tests.test_chat_completions -v
./.venv/bin/python -m unittest tests.test_chat_stream -v
./.venv/bin/python -m unittest tests.test_reminders -v
./.venv/bin/python -m unittest tests.test_reminder_schedule_changes -v
./.venv/bin/python -m unittest tests.test_reminder_concurrency -v
./.venv/bin/python -m unittest tests.test_reminder_settings_patch -v
./.venv/bin/python -m unittest tests.test_email_deliveries -v
./.venv/bin/python -m unittest tests.test_mailer -v
./.venv/bin/python -m unittest tests.test_password_reset -v
./.venv/bin/python -m unittest tests.test_rate_limit -v
./.venv/bin/python -m unittest tests.test_health_and_internal -v
./.venv/bin/python -m unittest tests.test_migrations -v

# 10-concurrent-user load test (disposable PostgreSQL schema + local Uvicorn)
./.venv/bin/python -m scripts.load_test --embedded --users 10 --iterations 2
```

Run a single test case by dotted path, e.g.:

```sh
./.venv/bin/python -m unittest tests.test_schedules.ScheduleTests.test_stale_version_cannot_update_schedule -v
```

## External Services Configuration

- **AI Chat (Official Google Gemini API):** Set `AI_API_KEY` (or `GEMINI_API_KEY`) from [Google AI Studio](https://aistudio.google.com/apikey). Defaults to `AI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai`, `AI_MODEL=gemini-2.5-flash`, and `AI_TIMEOUT_SECONDS=120`. Any other OpenAI-compatible provider supporting `json_schema` can also be used by overriding `AI_BASE_URL` and `AI_MODEL`. If no key is set, chat returns `503` while all other APIs continue working. See [docs/chat-completions.md](docs/chat-completions.md) and [docs/sse-verification.md](docs/sse-verification.md).
- **SMTP (Password Reset & Reminders):** Set `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD` (optional `SMTP_PORT=465`, `SMTP_FROM`, `SMTP_TIMEOUT_SECONDS=30`), plus `APP_FRONTEND_URL` for reset links.
- **CORS:** Set `CORS_ORIGINS` to a comma-separated list of exact frontend origins (e.g. `http://localhost:5173,http://127.0.0.1:5173`).
- **Rate Limiting:** Enabled by default (`RATE_LIMIT_ENABLED=1`) with sliding-window limits: `RATE_LIMIT_AUTH_PER_MINUTE=20`, `RATE_LIMIT_RESET_PER_MINUTE=10`, `RATE_LIMIT_CHAT_PER_MINUTE=30`.

### Troubleshooting Chat `502` / `503` Errors

Verify upstream connectivity with `.env` loaded (without printing secrets):

```sh
curl --max-time 10 -sS -o /dev/null -w 'HTTP %{http_code}\n' \
  -H "Authorization: Bearer ${AI_API_KEY:-$GEMINI_API_KEY}" \
  "${AI_BASE_URL:-https://generativelanguage.googleapis.com/v1beta/openai}/models"
```

- `HTTP 200`: Provider auth succeeded (test an actual chat request to verify model + JSON Schema support).
- `HTTP 401/403`: Check `AI_API_KEY` / `GEMINI_API_KEY`.
- `HTTP 429`: Free-tier Gemini quota reached (backend normalizes upstream `429`/`503` to a safe `503`).
- `HTTP 404` / connection failure: Check `AI_BASE_URL` and `AI_MODEL`.

## Cloud Deployment (Neon + Render + Vercel)

This repository includes a production-ready `Dockerfile` (auto-runs `alembic upgrade head`, honors `$PORT`) and a `render.yaml` Blueprint for free-tier cloud deployment:

1. **PostgreSQL (Neon):** Create a free Neon project and copy its pooled `DATABASE_URL` (`postgresql://...` is automatically normalized to `postgresql+psycopg://` with `pool_pre_ping=True`).
2. **Backend (Render):** Create a new **Blueprint** or **Web Service (Docker)** connected to this repo and configure:
   - `DATABASE_URL` = Neon connection string
   - `JWT_SECRET` = random 32+ char secret (auto-generated by `render.yaml`)
   - `AUTH_COOKIE_SECURE=1` and `AUTH_COOKIE_SAMESITE=none` (required for cross-site HTTPS refresh cookies between Vercel and Render)
   - `CORS_ORIGINS` & `APP_FRONTEND_URL` = your Vercel URL (e.g. `https://secretary-schedule.vercel.app`)
   - `AI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai`, `AI_MODEL=gemini-2.5-flash`, `AI_API_KEY` = your Google AI Studio Gemini API key
   - `EMBEDDED_REMINDER_WORKER=1` + `REMINDER_CRON_SECRET` (auto-generated by `render.yaml`) so reminders run both while awake and via external cron pings (`POST /internal/reminders/run` with `X-Cron-Secret`)
   - Optional: `SMTP_*` (reminders & password reset)
3. **Frontend (Vercel):** Deploy `secretary-schedule-frontend` with `VITE_API_BASE_URL` set to your Render URL (`https://<service>.onrender.com`).

## Related Repository

- Web Client: [Minhhai3105/secretary-schedule-frontend](https://github.com/Minhhai3105/secretary-schedule-frontend)
