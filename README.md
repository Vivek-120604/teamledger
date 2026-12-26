# Teamledger

Teamledger is a team expense management application built with Python, FastAPI,
Jinja2 and PostgreSQL (via Supabase).

## Product

Teamledger supports password sign-in, team selection, expense listing and
description search, expense submission, editing your own pending expenses and
equal or custom member splits, approvals and rejections, reimbursement recording,
owner-managed team budgets, read-only audit history and team expense CSV export.

The database uses tenant-scoped RLS and append-only audit triggers. Direct
client table writes are disabled. Submission and editing go through
transactional, role-checked Postgres functions; splits must be positive,
unique, belong to the same team, and total the exact expense amount.
Equal splits distribute indivisible remainder units in stable member UUID
order. Amounts are entered and stored as integer minor currency units; a
submission supports up to 100 participants. The form currently identifies
other members by their account UUIDs.

Only an owner or approver can approve or reject another person's pending
expense. Approval reserves its exact amount with an atomic conditional budget
update. Rejection does not debit funds. Reimbursement requires an approved
expense, locks the expense row, and records exactly one reimbursement without
another debit; it does not initiate an external payment. Only owners can adjust
available funds, using a signed minor-unit delta. Budget adjustments and
approvals share the same database row lock and cannot result in a negative
balance.

All four team roles can read audit history and download expenses. The audit
log shows database-record changes with timestamps, actor UUIDs and record
keys, newest first. It does not infer a missing historical actor or show
before-and-after values. CSV downloads include all expenses matching the
current description search (not just the visible page), with exact integer
minor units and a currency column. To keep downloads bounded and consistent,
exports of more than 1,000 rows, or incomplete API responses, are rejected
rather than silently truncated. Narrow the search if necessary. Formula-like
descriptions receive a leading apostrophe in the CSV without changing stored
data. Import descriptions as text in spreadsheets; CSV escaping is not a
guarantee against formula execution if a spreadsheet is saved and reopened.

## Business rules

1. Users can access and change only data belonging to their own teams.
2. Team roles are owner, approver, member and viewer. Viewers cannot write.
3. Only an owner or approver can approve an expense, never their own submission.
4. Approved, rejected and reimbursed expense content cannot be edited.
5. A team budget cannot fall below zero, including under concurrent requests.
6. Each expense may be reimbursed at most once.
7. Successful changes create append-only audit entries.

Expense dates are restricted to January 1, year 1 through December 31,
year 9999 in both the application and the database.

## Development

Use Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --locked --python 3.12
cp .env.example .env
# Set the local or development project URL and publishable key in .env.
uv run --env-file .env uvicorn teamledger.main:app --reload
```

Visit `http://127.0.0.1:8000/`. The `/health` endpoint checks that the
application process is responding; it does not check database readiness.
A Supabase project is required to sign in, but the home page and health check
work without one. For local HTTP only, set `TEAMLEDGER_SECURE_COOKIES=false`;
leave secure cookies enabled for HTTPS environments.

Use a pre-created Supabase Auth account. Registration and password reset are
not exposed by the application yet. No service-role key is needed. Sessions
use HttpOnly, Secure (by default), SameSite cookies, a maximum cookie lifetime
of one hour, CSRF-protected forms and server-side identity retrieval from
Supabase. No refresh token is stored by Teamledger; sign in again when the
access token expires. Sign-out removes both cookies and requests local-session
revocation; Supabase access tokens may remain valid until their JWT expiry.
Teams, memberships and initial budgets are provisioned by a trusted database
administrator. Team creation, membership invitations and role management are
not exposed as application actions.

### Local database

Install the Supabase CLI and a Docker-compatible runtime. From this directory,
start a disposable local database and load the migrations and synthetic seed:

```sh
supabase start
supabase db reset --local
```

These commands are for local development only. The seed uses synthetic users
without login credentials; it must not be loaded into a customer database.
Create a separate synthetic login through local Supabase Studio when needed.
New audit entries identify the changed record by its complete key, including
both expense and member identifiers for expense splits. Older audit entries
without the structured key remain unchanged.

## Checks

```sh
uv run ruff check .
uv run mypy .
uv run pytest
```

CI covers linting, type checking, application smoke and authentication tests,
tenant isolation, database constraints and audit integrity against disposable
Supabase infrastructure. With the local stack running, run the real Auth
integration check explicitly:

```sh
uv run --locked pytest tests/integration_auth.py
uv run --locked pytest tests/integration_concurrency.py
uv run --locked playwright install chromium
uv run --locked pytest tests/integration_browser.py
```

The integration checks create synthetic logins using only the disposable
local stack's admin key; they refuse hosted API origins. The expense test
leaves its synthetic account and immutable audit records until the next
local reset. Ordinary application requests use only the public key and the
signed-in user's access token.
The SQL checks in `supabase/checks/` run in rollback-only transactions, using
the local database connection from `supabase status`. Run each with
`psql -X -v ON_ERROR_STOP=1 -f path/to/check.sql` and the local connection.
Concurrency tests hold one transaction open, observe a second transaction
waiting on its PostgreSQL lock, then commit the first and verify the final
balance, states, reimbursements and audit entries. They use a disposable
local database with synthetic fixtures; reset it between integration runs.
The Chromium test starts the real FastAPI app on an ephemeral loopback port,
provisions synthetic member and owner accounts in the disposable database,
and drives sign-in, submission, editing, search, approval, reimbursement,
budget adjustment, audit history, CSV download and sign-out through the UI.
It also checks cross-team access denial. CI installs Chromium and its Linux
system dependencies with `playwright install --with-deps chromium`.
The browser test uses HTTP-only loopback configuration; HTTPS deployments
must keep the default Secure cookies enabled.
Store local credentials in ignored environment files;
never expose service-role credentials to browsers or commit secrets.
