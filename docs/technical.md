# 1177.pdhc — Technical specification

1177.pdhc is the platform's **patient-facing form host**: it ingests a FHIR
questionnaire targeted at a patient (pushed by `request.pdhc`), renders it in
a 1177-style web UI, collects the answers, produces a FHIR R5
**QuestionnaireResponse**, and dispatches it to `gateway.pdhc`. Internal DB
name `forms_1177`; branding "1177 Forms".

- Stack: Flask 3.1 + Flask-SQLAlchemy + psycopg, PostgreSQL 16, gunicorn
  (2 workers), Flask-CORS. Web UI in Jinja2; shared `pdhc_keyauth` module for
  login.
- Ports: **9036** app (`127.0.0.1`, behind nginx TLS at `1177.pdhc.se`),
  **9037** Postgres (`forms_1177_db`). App runs bare-metal under gunicorn
  (only the DB is containerised).

## 1. Data flow

```
plan.pdhc (Questionnaire) → request.pdhc (ServiceRequest Bundle)
        │  POST /api/webhook/inbound  (X-API-Key)
        ▼
   Assignment (one per Questionnaire, status=pending)
        │  operator/patient fills + submits (UI or API)
        ▼
   QuestionnaireResponse (FHIR R5, stored)  ──►  gateway.pdhc
        POST {GATEWAY_URL}/api/v1/provider/report/<request_guid>
        headers: X-Provider-Token; body {patient_guid, grant_token,
                 status:"completed", report_payload:<QuestionnaireResponse>}
```

## 2. HTTP API

**Health** (`routes/health.py`) — `GET /api/health`, no auth; runs `SELECT 1`,
returns `{status, database}`; CORS `Access-Control-Allow-Origin:
https://www.pdhc.se` (so services.html can read it).

**Webhook** (`routes/webhook.py`, `@require_api_key`) —
`POST /api/webhook/inbound`: parse the FHIR Bundle, read delivery `meta.tag`
(system `https://pdhc.se/delivery`: `grant_token`, `contract_guid`,
`organisation_guid`, `expires_at`), unwrap the `ServiceRequest` + contained
`Patient` + each `Questionnaire`, strip the `questionnaire-` id prefix, and
create **one Assignment per Questionnaire** (`pending`). 201 with the created
assignments; 400 if no Questionnaire is inlined (request.pdhc must resolve it
from plan.pdhc first). **Idempotent** on (`request_guid`, `form_guid`) (DEBT-53):
a redelivery creates nothing and returns 200 with the existing assignments
(`assignments_created: 0`, `assignments_existing: n`); a partial redelivery
creates only the new forms (201). App-level check, no DB unique constraint
yet (two truly concurrent deliveries could still race).

**Assignments REST** (`routes/assignments.py`, `@require_api_key`):

| Method | Path | Notes |
|---|---|---|
| GET | `/api/assignments?patient_guid=&status=&limit=&offset=` | paginated summaries (`patient_guid` required) |
| GET | `/api/assignments/<guid>` | full assignment |
| POST | `/api/assignments/<guid>/submit` | body `{items:[{linkId,text,answer:[…]}]}` → builds QR, dispatches; 409 if already completed/cancelled/expired |
| POST | `/api/assignments/<guid>/cancel` | pending/opened → cancelled |

**Admin web UI** (`routes/admin.py`, `@login_required`): `/dashboard`,
`/assignments` (paginated, archive-aware), `/assignments/<guid>` (renders the
form; auto pending→opened; read-only once terminal), `/assignments/<guid>/submit`,
`/assignments/<guid>/archive`, `/settings`, `/settings/api-keys*`,
`/settings/cleanup*` (bulk delete guarded by `confirm=DELETE`). Login/keys via
`pdhc_keyauth` (`/login`, `/logout`, `/keyauth/*`).

Every admin `POST` is **CSRF-checked** (DEBT-51) by a blueprint
`before_request` calling `pdhc_keyauth.security.validate_csrf`: forms carry
the hidden field `keyauth_csrf_token` (or header `X-CSRF-Token`); missing or
wrong token → 400. The archive action redirects back only to a same-origin
relative path (no open redirect). A newly created webhook API key is rendered
once in the response (`Cache-Control: no-store`), never put in `flash()`.

The dead, unregistered `routes/inbound.py` (`/inbound/push`) was removed
2026-12-29 (DEBT-53).

## 3. Data model (`app/models/`)

| Table | Purpose | Key columns |
|---|---|---|
| `assignments` | one questionnaire assigned to a patient | `assignment_guid`, `patient_guid`, `form_guid`, `form_version`, `questionnaire_fhir` (JSON, verbatim), `request_guid`, `grant_token`, `contract_guid`, `organisation_guid`, `grant_expires_at`, `status` (pending\|opened\|completed\|expired\|cancelled), `response_guid`, `archived` |
| `questionnaire_responses` | submitted answers | `response_guid`, `form_guid`, `form_version`, `patient_guid`, `assignment_guid`, `fhir_json` (JSON QR), `submitted_at` |
| `api_keys` | service/webhook keys (sha256, scoped, revocable) | `key_hash`, `name`, `scope`, `is_active`, `expires_at` |

Plus the shared `pdhc_keyauth` tables: `keyauth_users`, `keyauth_keys`,
`keyauth_access_log` (patient-data access audit). Schema via
`app/scripts/init_db.py` (`db.create_all()`); ad-hoc migrations:
`flask migrate-assignments`, `flask migrate-archived`.

## 4. FHIR

- **Consumes** a `Bundle` → `ServiceRequest` with contained `Patient` +
  `Questionnaire` (R5). Item extensions parsed for rendering:
  `questionnaire-unit`, `minValue`/`maxValue`,
  `questionnaire-sliderStepValue`, `questionnaire-itemControl` (slider),
  item `code[]` (LOINC/SNOMED), `repeats`.
- **Produces** a FHIR R5 `QuestionnaireResponse`: `questionnaire=form_guid`,
  `status=completed`, `subject`/`author = Patient/<patient_guid>`, `authored`,
  `item[]`, and `basedOn=[ServiceRequest/<request_guid>]` when present. Answer
  typing: choice→`valueCoding`, string/text→`valueString`,
  integer→`valueInteger`, decimal→`valueDecimal`, boolean→`valueBoolean`,
  date→`valueDate`, dateTime→`valueDateTime`; empty optional items omitted.
- The Questionnaire's FHIR `id` (minus the `questionnaire-` prefix) is the
  Assignment `form_guid`, tracing back to the `plan.pdhc` form.

## 5. Auth

- **Web UI** — key-based login via the shared **`pdhc_keyauth`** module
  (username + access key; roles; per-user keys; access log). **Not** OIDC/SSO.
  First admin bootstrapped from `BOOTSTRAP_ADMIN_USER` /
  `BOOTSTRAP_ADMIN_PASSWORD`.
- **Service-to-service** (webhook + REST) — `X-API-Key`, checked against the
  config `API_KEY` in constant time (`hmac.compare_digest`, UTF-8; empty key
  never matches) then hashed `api_keys` records (scoped, revocable).
- **`pdhc_keyauth` version** — requires commit `723b396` or later
  (`pdhc_keyauth/security.py`). Dev/test: `requirements-keyauth.txt` (private
  repo, needs GitHub credentials). Docker: vendored `./pdhc_keyauth` directory
  in the build context; the Dockerfile fails the build if it is older.
- **Outbound to gateway** — `X-Provider-Token` (PAT) + the carried
  `grant_token`. Org/contract are no longer sent on the report; the gateway
  derives org from the PAT and contract from the grant.
- **Expiry** — `grant_expires_at`; expired grants rejected downstream, status
  can move to `expired`.

## 6. Config & deployment

`.env` (see `.env.example`; mode 600, never committed):

```
DATABASE_URL=postgresql+psycopg://forms_user:…@localhost:9037/forms_1177
API_KEY=<service webhook key>
SECRET_KEY / ALLOWED_ORIGINS
GATEWAY_URL=https://gateway.pdhc.se   GATEWAY_PROVIDER_TOKEN=<PAT>
BOOTSTRAP_ADMIN_USER / BOOTSTRAP_ADMIN_PASSWORD
KEYAUTH_INTERNAL_SERVICE_KEY=<>= 16 chars, else keyauth internal API is 503>
APP_ENV=production   (development relaxes the boot guards; FLASK_ENV does not)
```

**Fail-closed boot (INV-04, DEBT-50):** `create_app()` raises unless
`TESTING` or `APP_ENV=development`, if `SECRET_KEY`, `API_KEY` or
`BOOTSTRAP_ADMIN_PASSWORD` is empty or a known placeholder (`dev-secret-key`,
`dev-api-key`, `change-me*`, …) or `DATABASE_URL` is unset/the default. The
app is wrapped in `ProxyFix(x_for=1, x_proto=1, x_host=1)` (one proxy hop).

Deploy (DEBT-52, committed from the live mac-mini copy 2026-12-29):
`docker-compose.yml` runs `forms_1177_db` (Postgres 16, volume
`forms_1177_data`, `127.0.0.1:9037`, `pg_isready` healthcheck) and
`forms_1177_app` (`build: .`, `env_file: .env`, `127.0.0.1:9036`). Both read
`${DB_PASSWORD:?DB_PASSWORD must be set}`, so compose refuses to start without
it. `Dockerfile`: `python:3.12-slim`, gunicorn `0.0.0.0:9036` inside the
container, 2 workers, timeout 120. `.dockerignore` keeps `.env*`, backups,
`tests/`, `.git/` and local state out of the image. The older bare-metal path
(`start.sh` / `safe_restart.sh`, gunicorn on the host, timeout 30, PID file,
`OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES`) is no longer how production runs
(unverified whether anything still uses it). `safe_restart.sh`
`pg_dumpall`s to `db_backups/` (keeps last 10) before restarting and runs a
5-attempt `/api/health` check. nginx (`server_configs/…_ssl`) terminates TLS
on `1177.pdhc.se` and proxies to `127.0.0.1:9036`.

## 7. Tests

`tests/test_{webhook,routes,models,assignment_form,qc_1177_hardening}.py`
(116 passing 2026-12-29) — webhook bundle parsing and idempotency, REST +
admin routes, models, type-aware form rendering/submission, boot guards,
constant-time `X-API-Key`, CSRF on every admin form, safe redirect, one-time
key display, and the committed Docker/compose/ignore files. `TestConfig` sets
`KEYAUTH_CSRF_ENABLED = False`; CSRF tests switch it on with the `csrf_on`
fixture. Install: `pip install -r requirements.txt -r requirements-keyauth.txt pytest`
(Python 3.12).

## Port Allocation

All ports bind to `127.0.0.1` (loopback only); external traffic arrives
via the reverse proxy.

| Port | Service |
|------|---------|
| 9036 | Flask application (Gunicorn) |
| 9037 | PostgreSQL database |
