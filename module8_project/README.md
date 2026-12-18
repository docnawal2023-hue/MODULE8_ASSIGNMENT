# Orbit Docs AI API — Module 8 Production-Style AI Backend

**Author:** NAWAL FATIMA · **TRN-ID:** TRN-2026-000854
 · **Repo:** _https://github.com/you/module8_project_

A secure, reliable FastAPI backend. Users upload documents, ask questions that are answered **only from those documents**, manage their history and start background report jobs. It runs fully offline by default (mock AI provider) and can switch to Azure OpenAI with one setting.

## Features (mapped to the grading rubric)

| Area | Where / how |
|---|---|
| FastAPI architecture | `aiapi/routers/*` (HTTP only) → `services.py` (business logic) → `repo.py` (all DB access); Pydantic models in `schemas.py`; versioned under `/v1` |
| Database | SQLModel + SQLite (`models.py`, `db.py`); parameterized queries; swap to PostgreSQL via `DATABASE_URL` |
| Authentication | `X-API-Key` (constant-time `hmac.compare_digest`) **or** `Authorization: Bearer <JWT>` (HS256, expiring); `POST /v1/auth/token` |
| Authorization | Roles **reader / editor / admin** via `require_role_limited(...)` → 403 |
| Rate limiting | Per-caller sliding window (`RateLimiter`), HTTP **429** + `Retry-After` header |
| AI integration | Retrieval (`retrieval.py`) feeds passages to a `Provider`; the prompt says "answer only from context"; sources are returned |
| Provider reliability | Worker thread + timeout, **retries on timeout** with backoff, crash → **502** (no retry, no details), exhausted → **504** |
| Document upload | Extension allow-list (415), size cap (413), empty (422), UTF-8 check, path parts stripped, **random stored name** |
| Background jobs | `POST /v1/reports` → 202 + job id, `BackgroundTasks`, status `queued→running→complete/failed`, **Idempotency-Key**, stale jobs failed at start-up |
| Error handling | One JSON shape `{"error":{"code","message","request_id"}}`; `X-Request-ID` header; unexpected errors → safe 500 |
| Testing | 64 pytest tests; dependency overrides inject fake providers; in-memory DB per test |

## Setup

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                 # edit JWT_SECRET (Windows: copy .env.example .env)
uvicorn aiapi.main:app --reload
```

* Swagger UI: http://127.0.0.1:8000/docs · ReDoc: http://127.0.0.1:8000/redoc
* In Swagger, use *Try it out* and send the `X-API-Key` header, or call `/v1/auth/token` first and use the Bearer token.

### Demo credentials (learning only — override with `API_KEYS` / `API_ROLES` in `.env`)

| Role | X-API-Key |
|---|---|
| reader | `demo-key-123` |
| editor | `demo-key-456` |
| admin | `demo-key-789` |

## Endpoints

| Method | Endpoint | Roles | Purpose |
|---|---|---|---|
| GET | `/health` | public | Liveness (no DB, no model) |
| GET | `/ready` | public | Readiness: DB check → 200 or **503** |
| POST | `/v1/auth/token` | any valid key | Exchange API key for a JWT |
| GET | `/v1/me` | any | Caller name and role |
| POST | `/v1/questions` | all | Ask a question (grounded answer, stored) |
| GET | `/v1/questions` | all | History (own only; admin sees all) |
| GET | `/v1/questions/{id}` | all | One question (others' look like 404) |
| DELETE | `/v1/questions/{id}` | admin | Delete |
| POST | `/v1/ask/stream` | all | Server-sent events, word by word |
| POST | `/v1/documents` | editor, admin | Upload `.md` / `.txt` |
| GET | `/v1/documents` | all | List documents |
| POST | `/v1/reports` | editor, admin | Start a report job (202); optional `Idempotency-Key` |
| GET | `/v1/jobs/{id}` | all | Poll job status |
| POST | `/v1/admin/cleanup` | admin | Delete finished jobs |

## Try it

```bash
# 1. get a JWT
curl -X POST localhost:8000/v1/auth/token -H "X-API-Key: demo-key-456"

# 2. ask a question
curl -X POST localhost:8000/v1/questions -H "X-API-Key: demo-key-123" \
     -H "Content-Type: application/json" -d '{"text":"How many days of annual leave?"}'

# 3. upload a document (editor)
curl -X POST localhost:8000/v1/documents -H "X-API-Key: demo-key-456" -F "file=@notes.md"

# 4. idempotent report: run this twice, you get the SAME job id
curl -X POST localhost:8000/v1/reports -H "X-API-Key: demo-key-456" \
     -H "Idempotency-Key: report-1" -H "Content-Type: application/json" -d '{"topic":"leave policy"}'
curl localhost:8000/v1/jobs/1 -H "X-API-Key: demo-key-123"

# 5. smoke test against the running server
python smoke_test.py
```

## Tests

```bash
python -m pytest            # expected: 64 passed
python -m pytest -v         # one line per test
```

* `tests/test_api.py` – the original 30 starter tests, **unmodified**.
* `tests/test_extra.py` – 34 additional tests: retry counting (fail twice → succeed on 3rd), crash not retried, forged and `alg=none` JWTs, per-caller rate limits and window sliding, `Retry-After`, upload path-traversal and double extensions, idempotency conflicts, safe 500, data surviving a restart, stale jobs, readiness 503.
* Tests are offline: `dependency_overrides[get_provider]` injects slow/crashing/flaky providers; each test gets a fresh in-memory SQLite DB.
* Saved output: `docs/pytest_results.txt`.

## Design decisions

* **Services raise `AppError`, never HTTP errors**; one handler turns every failure into the standard JSON with the request id. Internals go to the log only.
* **Provider calls run in a worker thread** so a hung model can't hang a request. Timeouts are retried (transient); crashes are not (retrying a bug wastes time) and return a generic 502.
* **Uploads never trust the client:** the stored name is a random UUID, the display name has any folder part removed, the type is allow-listed and the content must be UTF-8.
* **Idempotency** is enforced twice: a lookup before creating, and a database unique index to settle true races. Re-using a key for a *different* topic or by a *different* caller returns **409**, so one caller can never read another's job.
* **Least privilege:** unknown roles default to `reader`; non-admins can only see their own questions.

## Known limitations (honest notes)

* The rate limiter is in-memory, so it is per-process. Use Redis for several workers/servers.
* `BackgroundTasks` jobs die with the process (they are marked failed on restart). Use Celery/RQ for durable queues.
* Tables are created with `create_all`; a real deployment would use Alembic migrations.
* Demo API keys are for learning; use real secrets from the environment in production.

## Docker

```bash
docker build -t aiapi .
docker run -p 8000:8000 --env-file .env aiapi
python smoke_test.py
```

## Project structure

```text
module8_project/
├── aiapi/
│   ├── routers/ (auth, deps, documents, health, jobs, questions)
│   ├── main.py  config.py  schemas.py  models.py  repo.py
│   ├── services.py  providers.py  retrieval.py  security.py  errors.py  db.py  logging_setup.py
├── tests/ (test_api.py, test_extra.py)
├── data/docs/   docs/ (pytest_results.txt, screenshots/)
├── requirements.txt  .env.example  Dockerfile  smoke_test.py  README.md
```
