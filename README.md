# Teamledger

Teamledger is a team expense management application built with Python, FastAPI,
Jinja2 and PostgreSQL (via Supabase).

## Product

The planned application supports sign-in, team expense search and submission,
member splits, approvals and rejections, reimbursements, team budgets, audit
history and CSV export. The current application provides password sign-in, sign-out, an authenticated
workspace and a health endpoint. Expense workflows are not implemented yet.
The database schema, read-only tenant policies and append-only audit triggers
are available via migrations. Client writes remain disabled until the
authorized expense workflows are implemented.

## Business rules

1. Users can access and change only data belonging to their own teams.
2. Team roles are owner, approver, member and viewer. Viewers cannot write.
3. Only an owner or approver can approve an expense, never their own submission.
4. Approved, rejected and reimbursed expense content cannot be edited.
5. A team budget cannot fall below zero, including under concurrent requests.
6. Each expense may be reimbursed at most once.
7. Successful changes create append-only audit entries.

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
```

It creates and removes one synthetic login using the local stack's admin key;
it refuses hosted API origins. Ordinary application requests use only the
public key and the signed-in user's access token.
The SQL checks in `supabase/checks/` run in rollback-only transactions, using
the local database connection from `supabase status`. Run each with
`psql -X -v ON_ERROR_STOP=1 -f path/to/check.sql` and the local connection.
Concurrency and browser tests will be added alongside their respective features.
Store local credentials in ignored environment files;
never expose service-role credentials to browsers or commit secrets.
