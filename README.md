# Teamledger

Teamledger is a team expense management application built with Python, FastAPI,
Jinja2 and PostgreSQL (via Supabase).

## Product

The planned application supports sign-in, team expense search and submission,
member splits, approvals and rejections, reimbursements, team budgets, audit
history and CSV export. The current foundation provides a home page and a health
endpoint; expense and authentication workflows are not implemented yet.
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
uv sync --python 3.12
uv run uvicorn teamledger.main:app --reload
```

Visit `http://127.0.0.1:8000/`. The `/health` endpoint checks that the
application process is responding; it does not check database readiness.
A Supabase project is not required to run the current application foundation.

### Local database

Install the Supabase CLI and a Docker-compatible runtime. From this directory,
start a disposable local database and load the migrations and synthetic seed:

```sh
supabase db start
supabase db reset --local
```

These commands are for local development only. The seed uses synthetic users
without login credentials; it must not be loaded into a customer database.
New audit entries identify the changed record by its complete key, including
both expense and member identifiers for expense splits. Older audit entries
without the structured key remain unchanged.

## Checks

```sh
uv run ruff check .
uv run mypy .
uv run pytest
```

CI covers linting, type checking, application smoke tests, tenant isolation,
database constraints and audit integrity against a disposable Supabase database.
The SQL checks in `supabase/checks/` run in rollback-only transactions, using
the local database connection from `supabase status`. Run each with
`psql -X -v ON_ERROR_STOP=1 -f path/to/check.sql` and the local connection.
Concurrency and browser tests will be added alongside their respective features.
Store local credentials in ignored environment files;
never expose service-role credentials to browsers or commit secrets.
