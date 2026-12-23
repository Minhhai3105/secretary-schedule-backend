# Backend status — 2026-12-23

## Database

Alembic migrations (`001_initial_schema` → `002_related_person_me` → `003_chat_messages`, head `003`) create **ten tables**: `users`, `schedules`, `auth_sessions`, `refresh_tokens`, `reminder_settings`, `password_resets`, `email_deliveries`, `email_attempts`, `chat_proposals`, and `chat_messages`. Primary keys and foreign keys are UUID; `alembic check` reports no pending model changes.

## API

- **Auth & Account:** `POST /api/auth/register`, `POST /api/auth/login`, `POST /api/auth/refresh`, `POST /api/auth/logout`, `GET /api/auth/me`, `PATCH /api/auth/me`, `POST /api/auth/change-password`, `POST /api/auth/forgot-password`, `POST /api/auth/reset-password`.
- **Schedules:** `GET/POST /api/schedules`, `GET /api/schedules/history`, `GET /api/schedules/conflicts`, `GET /api/schedules/export.ics`, `GET/PATCH /api/schedules/{schedule_id}`, `POST /api/schedules/{schedule_id}/cancel`, `GET /api/schedules/{schedule_id}/ics`.
- **Reminder settings:** `GET/PUT/PATCH /api/reminder-settings`.
- **Email audit:** `GET /api/email-deliveries`, `GET /api/email-deliveries/{delivery_id}`.
- **AI Chat & Proposals:** `GET /v1/models`, `POST /v1/chat/completions` (SSE + strict JSON Schema), `GET/POST /api/chat/messages`, `POST /api/chat/proposals/{proposal_id}/confirm`, `POST /api/chat/proposals/{proposal_id}/cancel`.
- **Operations & Health:** `GET /health` (liveness), `GET /health/ready` (PostgreSQL `SELECT 1` readiness), `POST /internal/reminders/run` (`X-Cron-Secret` protected reminder cycle trigger).

Every schedule, audit entry, chat message, and chat proposal is scoped to the authenticated user's UUID from a verified access token. The access token is a 15-minute JWT; refresh tokens are stored as SHA-256 hashes, rotated on each refresh, and replay detection revokes the entire session. Auth sessions expire after **30 days**. Sliding-window rate limiting (`429` + `Retry-After`) protects auth, password reset, and chat endpoints.

Chat calls the official Google Gemini OpenAI-compatible API (`https://generativelanguage.googleapis.com/v1beta/openai`, default model `gemini-2.5-flash`, configured via `AI_API_KEY` or `GEMINI_API_KEY`), loading the last 5 persisted turns and up to 200 user schedules from PostgreSQL. AI output is validated against a strict JSON Schema before a proposal is saved, and schedules are mutated only after an explicit confirm call.

## Verified locally (2026-12-23)

- **Schema & Migrations:** `alembic check` clean at head `003`; `tests/test_migrations.py` verifies clean upgrades from `001` → `002` → `003` (including legacy duplicate-`002` recovery).
- **Automated Backend Suite (`unittest`):** **80 / 80 tests passed** in ~1.6s against PostgreSQL 18 across 18 test modules (`test_auth`, `test_schedules`, `test_ics_export`, `test_chat_ai`, `test_chat_proposals`, `test_chat_history`, `test_chat_completions`, `test_chat_stream`, `test_reminders`, `test_reminder_schedule_changes`, `test_reminder_concurrency`, `test_reminder_settings_patch`, `test_email_deliveries`, `test_mailer`, `test_password_reset`, `test_rate_limit`, `test_health_and_internal`, `test_migrations`).
- **Concurrency & Reminder Worker:** `app/services/reminders.py` uses `FOR UPDATE SKIP LOCKED` and idempotent `event_key`s, supports HTML + plain-text templates, cancels obsolete `near`/`update` deliveries on schedule edit/cancel, retries up to 4 `EmailAttempt`s, and is runnable as a standalone process (`scripts/reminder_worker.py`), an optional embedded FastAPI lifespan worker (`EMBEDDED_REMINDER_WORKER=1`), or an external cron trigger (`POST /internal/reminders/run`).
- **10-Concurrent-User Load Test (`scripts/load_test.py --embedded --users 10 --iterations 2`):** 10 concurrent users executed 130 full-lifecycle HTTP requests (register, login, conflict check, create, optimistic-lock update, `.ics` export, list, logout) against a fresh migrated PostgreSQL schema and live Uvicorn server with **100% success rate (0 errors)**, **120.5 req/s**, p50 `16.8 ms`, p95 `206.3 ms` (dominated by Argon2 hashing on register/login), max `252.8 ms`.
- **Frontend Integration (`secretary-schedule-frontend`):** 29 / 29 Node unit/contract tests pass and `vue-tsc -b && vite build` succeeds cleanly, including floating AI SSE chat, conflict detection, `.ics` export, account profile/password management, Light/Dark theme, and EN/VI i18n.
- **CI & Containerization:** GitHub Actions CI (`.github/workflows/ci.yml`), Docker Compose (`compose.yaml`, `compose.fullstack.yaml`), non-root `Dockerfile`, and Neon + Render + Vercel deployment configuration (`render.yaml`, `vercel.json`) are in place.

## Known operational notes

- The password-reset email task runs via FastAPI `BackgroundTasks` (in-process) rather than an external durable queue.
- Rate limiting is in-memory per API instance (`app/core/rate_limit.py`); multi-replica horizontal scaling would require moving rate-limit counters to Redis or PostgreSQL.
- Live Google Gemini API and SMTP delivery depend on valid production credentials (`AI_API_KEY`/`GEMINI_API_KEY` and `SMTP_*`) configured in the target deployment environment.
