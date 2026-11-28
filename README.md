# SITARA — Merged Engineering Workspace

## Migration workspace note

This workspace uses the clean starter as the technical foundation and preserves legacy prototype entities separately for analysis. It is **not yet a full merge of the old prototype UI/API**. See `PROJECT_CONTEXT.md` and `docs/MIGRATION_PLAN.md` before implementing features. Do not use `backend/app/models/legacy_prototype.py` as production schema.

## Original starter guide

SITARA (Sistem Informasi Tindak Lanjut Rapat dan Arahan) — clean starter repository for a new implementation.
   
> **Important:** This is not a production-ready system. The current Rapim flow supports structured minutes, linked Decision Briefs, searchable meeting selection, and role-aware meeting/task screens. The expected core roster is Rektor, four Wareks, Secretariat, and Manager Legal. The local development Manager Legal account uses a synthetic `users.sitara.test` address; production provisioning requires an official work email. SITARA does not record or upload meeting audio and has no ChatGPT integration; prepared meeting points are entered into the structured minutes table for human review. Production migration/rollout, browser E2E, and backup/restore readiness remain unverified.

## Stack

- Frontend: React + TypeScript + Vite, ESLint, Prettier, Vitest, React Testing Library.
- Backend: FastAPI, Pydantic Settings, SQLAlchemy, Alembic, pytest, Ruff, mypy.
- Database: PostgreSQL through Docker Compose.
- Guardrails: Gitleaks, pre-commit, Semgrep, npm audit, pip-audit, GitHub Actions.

## Requirements

- Git
- Docker Desktop (or Docker Engine with Compose)
- Python 3.12+
- Node.js 22+ and npm
- Gitleaks
- Optional: pre-commit

## First-time setup (Windows PowerShell)

> `frontend/package-lock.json` is committed for reproducible installs. Use `npm ci` for local and CI setup; update the lockfile whenever `frontend/package.json` changes.

### PostgreSQL connection profiles

The main Compose configuration does not publish PostgreSQL to the host. Start
the container stack with:

```powershell
docker compose up -d
```

The API and evidence scanner connect to PostgreSQL over their internal Compose
networks using the service hostname `postgres` and port `5432`.

For local development with the backend running directly on the host, opt in to
the development-only override:

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

This publishes PostgreSQL only on `127.0.0.1` through a development-only TCP
proxy; `POSTGRES_PORT` selects that host-side development port. The database
stays on its internal networks. Host-run backend processes use `DATABASE_URL` with
hostname `localhost`. If you change `POSTGRES_PORT` from its default of `5432`,
also update the port in the host-run `DATABASE_URL` to match. Containerized API
and worker processes use `DATABASE_URL_CONTAINER` with hostname `postgres`. Do
not use the development override for production.

When Vite runs on the host and the API runs in Docker, use the same override:
it attaches the API to a development-only host-publish network with IP
masquerading disabled, while keeping its database connection on the internal
`api-db` network. The API remains bound to `127.0.0.1`; do not use this override
for production.

1. Copy `.env.example` to `.env`. The values are local development placeholders only.
   Generate a private limiter key with `python -c "import secrets; print(secrets.token_urlsafe(32))"`
   and set `LOGIN_RATE_LIMIT_HMAC_KEY` in `.env`. Login returns `503` until this key is set.
2. Start PostgreSQL:
   ```powershell
   docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres-port-proxy
   docker compose ps
   ```
3. Backend setup from the repository root:
   ```powershell
   py -3.12 -m venv backend\.venv
   backend\.venv\Scripts\Activate.ps1
   python -m pip install --upgrade pip
   python -m pip install -e "./backend[dev]"
   ```
4. Run backend checks:
   ```powershell
   cd backend
   ruff check .
   ruff format --check .
   mypy app
   pytest
   pip-audit --skip-editable
   cd ..
   ```
5. Start the API from the repository root (settings read `.env` from current directory):
   ```powershell
   $env:PYTHONPATH = "backend"
   python -m uvicorn app.main:app --reload --app-dir backend --no-proxy-headers
   ```
   Health endpoint: `http://127.0.0.1:8000/api/v1/health`. Interactive docs are development-only at `http://127.0.0.1:8000/docs`.
6. Frontend setup:
   ```powershell
   cd frontend
   npm ci
   npm run dev
   ```
   The Vite development server proxies `/api/v1` to `http://127.0.0.1:8000`. The API's CSRF cookie is readable by the SPA at `/`; keep the frontend and API same-origin through this proxy locally and through the production reverse proxy.
7. Frontend quality checks:
   ```powershell
   npm run lint
   npm run format:check
   npm run test:coverage
   npm run build
   npm audit --audit-level=high
   ```

## Install the pre-commit hook

Install Gitleaks first from its official release/instructions: https://github.com/gitleaks/gitleaks

PowerShell:
```powershell
.\scripts\install-hooks.ps1
```

Git Bash / Linux / macOS:
```sh
sh scripts/install-hooks.sh
```

The hook blocks staged commits if Gitleaks reports findings or if the binary is unavailable. Hooks can be bypassed by a determined user, so CI scans remain mandatory. Do not commit credentials even if a scan passes.

Optional pre-commit checks (the installed `.githooks/pre-commit` runs them automatically if `pre-commit` is installed):
```sh
python -m pip install pre-commit
pre-commit run --all-files
```

## Branch and review policy

- Use a branch per feature; do not work directly on `main`.
- Open a pull request for each feature or meaningful change.
- Do not merge until CI passes and a human has reviewed security-sensitive changes.
- Do not give coding agents production credentials, unrestricted production SSH access, or real confidential meeting records.
- Never put real secrets in `.env.example`, documentation, fixtures, screenshots, prompts, or logs.

## Testing policy

- Use TDD: write a meaningful failing test, implement the smallest correct change, then refactor.
- Tests must check observable outcomes and negative cases, not only that a function was called.
- Review assertions and test data; a green result does not by itself prove useful coverage.
- Run integration tests against a dedicated test database, never production.
- The coverage thresholds are initial guardrails, not a replacement for test review.

## Database and migrations

- PostgreSQL is local development infrastructure only at this stage.
- Use Alembic migrations for schema changes; do not make untracked schema changes manually.
- Create a separate disposable test database for integration tests.
- Before production, add and test authorization policies/triggers for official status changes, audit history, and document access.

### Initial local/test accounts

`backend/app/seed_initial_users.py` creates the seven initial core-user accounts: Rektor, four Wareks, Secretariat, and Manager Legal. The local Manager Legal account uses the synthetic address `herry.zulkarnaen@users.sitara.test`; production provisioning requires an official work email. Run `python -m app.seed_initial_users` from `backend` only after independently creating and migrating a separate local PostgreSQL database. Set `APP_ENV` to `development` or `testing` and `SITARA_SEED_DATABASE_URL` to that local database; the command verifies the database name and migration head (`0033_break_glass_recovery`) before writing. It refuses non-PostgreSQL, non-local, production-named, and unversioned targets. The default seed does not create Super Admin. Passwords are written once to a restricted file outside the repository. Never commit or share that file. If upgrading a local database that already has the original six accounts and their credential file, pass a new `--credentials-file` path when adding Manager Legal; existing credential files are never overwritten.

The local-only Super Admin recovery CLI is not a seed or HTTP endpoint. It requires a separate authorized operator, an interactive terminal, `APP_ENV=testing`, and the exact verified Stage 4.4 PostgreSQL fingerprint; other databases are rejected. Follow [docs/LOCAL_DEMO_GUIDE.md](docs/LOCAL_DEMO_GUIDE.md#pemulihan-super-admin-break-glass) and do not run it as part of routine setup.

For an isolated, disposable **testing** database only, `python -m app.seed_initial_users --include-demo-pics` additionally creates synthetic PIC A/B/C accounts in the `SITARA-DEMO` unit and reporting lines from every seeded Rektor/Warek to each PIC. This option requires `APP_ENV=testing` and a local database name ending in `_test` or `_testing`; it is rejected for development databases. If the seven initial accounts were seeded earlier and their credential file already exists, provide a new `--credentials-file` path for the PIC passwords; existing credential files are never overwritten. Do not use demo personas in shared development or production.

## Backup and rollback (before deployment)

- Back up PostgreSQL and private document storage as separate but coordinated assets.
- Encrypt backup files and store a copy outside the VPS/account hosting production.
- Obtain institutional approval for the proposed recovery point objective
  (RPO) and recovery time objective (RTO) below before production.
- Restore backups into an isolated environment and verify the data, files, and permissions.
- Test a release rollback and a database recovery procedure before the first production deployment.
- Never test destructive migrations or restores on production data.
- **Draft targets, not approved:** Proposed RPO <=24 hours and RTO <=2 business
  days, measured against ITPLN's official work calendar. The RPO requires a
  complete, consistent PostgreSQL and private-file recovery point no older than
  24 hours. Protect documents and evidence through scheduled backup or
  versioning, with a cadence that can recover the file state corresponding to
  each daily database point; a weekly full recovery point alone does not
  demonstrate the target. For RTO, the clock starts when the responsible IT
  officer receives an incident report during official work hours; reports
  received outside work hours are handled starting the next workday, when the
  RTO clock begins. Do not assume unapproved daily work hours. Recovery is
  complete when core service is usable and basic validation passes; root-cause
  investigation may follow. Prove the target in a timed rehearsal.
- **Draft retention, not approved:** Proposed retention is 14 daily database
  points, 8 weekly full recovery points, and 12 monthly points. Retention of
  operational source documents and evidence (separate from backup copies)
  follows the policy still to be approved. Do not enable automatic pruning
  before written approval of retention and legal-hold requirements. The
  contents and alignment of monthly points with weekly full recovery points
  remain to be defined and approved.
- If the institution requires RPO <=1 hour, add PostgreSQL WAL/PITR and coordinated
  private-file snapshots; the current database backup script alone does not
  provide that recovery point.
- Current backup/restore scripts and their limits are documented in
  [`docs/MIGRATION_PLAN.md`](docs/MIGRATION_PLAN.md). They do not yet establish a
  coordinated production recovery of PostgreSQL and private files.

## Security review before production

- Complete authentication and server-side RBAC/object-level authorization.
- Confirm PIC cannot access full minutes/Decision Brief using direct URL, API, search, exports, or changed IDs.
- Enforce that authorized Secretariat and Manager Legal users can change official task status, at the API and database boundary where appropriate; deny PIC and Super Admin roles.
- Add secure cookies/CSRF controls if cookie authentication is used, rate limiting, safe upload validation, and private file serving.
- Configure TLS, least-privilege DB credentials, firewall rules, secret rotation, security headers, and log redaction.
- Review every scanner finding; document any accepted exception. Do not automatically suppress findings to get a green build.

## Product and engineering documents

Read these before implementing a feature:

- [`docs/LOCAL_DEMO_GUIDE.md`](docs/LOCAL_DEMO_GUIDE.md) — local synthetic-data demo steps and safety limits.
- [`docs/PRD.md`](docs/PRD.md) — problem statement, actors, business flows, functional requirements, business rules, and acceptance criteria.
- [`docs/system_design.md`](docs/system_design.md) — visual direction, color/typography tokens, role-aware navigation, UI components, page states, and document-export guidance.
- [`docs/architecture.md`](docs/architecture.md) — stack, module boundaries, data model, auth/security, API conventions, deployment, and recovery.
- [`docs/CLAMAV_EVIDENCE_SCANNING.md`](docs/CLAMAV_EVIDENCE_SCANNING.md) — private evidence scanning runtime, ClamAV image security decision, and operational verification.
- [`docs/agents.md`](docs/agents.md) — detailed AI coding-agent workflow, tools, security, test, and reporting rules. The root [`AGENTS.md`](AGENTS.md) is the mandatory concise entrypoint.

These are draft v1.0 documents. Review explicit open decisions in each document before implementing policy-sensitive behavior.

## Current scope

Included: role-scoped Rapim and Action Item screens; meeting status and task verification controls for Secretariat and Manager Legal; searchable meeting lists; structured minutes/Decision Brief linkage; in-app notifications; and named or user-based PIC assignments. SITARA does not capture or play meeting audio and has no ChatGPT integration. Production migration and rollout remain unverified.

Production roster provisioning, migration rollout verification, real-time collaboration, formal Decision Brief publication, OCR, final document templates, production deployment, and backup/restore automation remain incomplete. Meeting and Decision Brief records remain revision-bound. Secretariat, Manager Legal, and Warek may edit LIVE minutes; Rektor may read but not mutate meeting setup or minutes. An optional notetaker is recorded for attribution only. PIC and Super Admin remain denied full minutes access.
 