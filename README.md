# Teamledger

Teamledger is a team expense management application built with Python, FastAPI,
Jinja2 and PostgreSQL (via Supabase).

## Product

The planned application supports sign-in, team expense search and submission,
member splits, approvals and rejections, reimbursements, team budgets, audit
history and CSV export. The current foundation provides a home page and a health
endpoint; expense and authentication workflows are not implemented yet.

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
A Supabase project is not required to run the current foundation.

## Checks

```sh
uv run ruff check .
uv run mypy .
uv run pytest
```

The foundation's CI covers linting, type checking and application smoke tests.
Database policy, concurrency and browser tests will be added alongside their
respective features. Store local credentials in ignored environment files;
never expose service-role credentials to browsers or commit secrets.
