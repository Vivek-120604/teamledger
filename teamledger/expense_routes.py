"""Authenticated team expense screens and validated form submissions."""

from dataclasses import dataclass
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from teamledger.auth import AuthRejected, AuthUser, SupabaseAuth
from teamledger.expenses import (
    APPROVERS,
    PAGE_SIZE,
    WRITERS,
    Decision,
    Expense,
    ExpenseDetail,
    ExpenseError,
    ExpenseStore,
    Member,
    Membership,
    Split,
    can_decide,
    can_edit,
    can_reimburse,
    expense_input,
    parse_delta,
)
from teamledger.reports import expenses_csv
from teamledger.session import SessionCookies, read_form


@dataclass(frozen=True)
class TeamContext:
    token: str
    user: AuthUser
    membership: Membership
    store: ExpenseStore


def expense_router(
    auth: SupabaseAuth | None, store: ExpenseStore | None,
    cookies: SessionCookies, templates: Jinja2Templates,
) -> APIRouter:
    router = APIRouter()

    def identity(request: Request) -> tuple[str, AuthUser, ExpenseStore]:
        token = request.cookies.get(cookies.access)
        if auth is None or store is None or not token:
            raise AuthRejected
        return token, auth.user(token), store

    def team_context(request: Request, team_id: UUID) -> TeamContext:
        token, user, database = identity(request)
        membership = database.membership(token, user.id, team_id)
        return TeamContext(token, user, membership, database)

    def page(
        request: Request, name: str, context: dict[str, object], status: int = 200,
    ) -> Response:
        csrf = cookies.csrf_token(request)
        response = templates.TemplateResponse(
            request=request, name=name, context={**context, "csrf": csrf}, status_code=status,
        )
        cookies.set_csrf(response, csrf)
        return response

    def require_writer(ctx: TeamContext) -> None:
        if ctx.membership.role not in WRITERS:
            raise ExpenseError(403, "Viewers cannot submit or edit expenses.")

    def editable_expense(ctx: TeamContext, expense_id: UUID) -> ExpenseDetail:
        expense = ctx.store.expense(ctx.token, ctx.membership.team_id, expense_id)
        if expense.submitted_by != ctx.user.id:
            raise ExpenseError(403, "Only the submitter can edit a pending expense.")
        if expense.status != "pending":
            raise ExpenseError(409, "This expense can no longer be edited.")
        return expense

    def form_page(
        request: Request, ctx: TeamContext, members: list[Member],
        expense: Expense | None = None, splits: list[Split] | None = None,
        submitted: dict[str, str] | None = None, error: str | None = None,
    ) -> Response:
        values = {
            "amount_minor": str(expense.amount_minor) if expense else "",
            "description": expense.description if expense else "",
            "expense_date": (
                expense.expense_date.isoformat() if expense else date.today().isoformat()
            ),
            "split_mode": "custom" if expense else "equal",
        }
        if expense:
            for split in splits or []:
                values[f"include_{split.user_id}"] = "1"
                values[f"split_{split.user_id}"] = str(split.amount_minor)
        else:
            values[f"include_{ctx.user.id}"] = "1"
        if submitted is not None:
            values = submitted
        return page(request, "expense_form.html", {
            "membership": ctx.membership, "user": ctx.user, "members": members,
            "expense": expense, "values": values, "error": error,
        }, status=400 if error else 200)

    @router.get("/teams")
    def teams(request: Request) -> Response:
        token, user, database = identity(request)
        return page(request, "teams.html", {
            "memberships": database.memberships(token, user.id), "user": user,
        })

    @router.get("/teams/{team_id}/expenses")
    def expenses(
        request: Request, team_id: UUID,
        q: Annotated[str, Query(max_length=100)] = "",
        page_number: Annotated[int, Query(alias="page", ge=1, le=10000)] = 1,
    ) -> Response:
        ctx = team_context(request, team_id)
        query = q.strip()
        rows = ctx.store.list_expenses(ctx.token, team_id, query, page_number)
        return page(request, "expenses.html", {
            "membership": ctx.membership, "expenses": rows[:PAGE_SIZE], "query": query,
            "page_number": page_number, "has_next": len(rows) > PAGE_SIZE,
            "can_write": ctx.membership.role in WRITERS,
        })

    @router.get("/teams/{team_id}/expenses/export.csv")
    def export(request: Request, team_id: UUID,
               q: Annotated[str, Query(max_length=100)] = "") -> Response:
        ctx = team_context(request, team_id)
        rows = ctx.store.export_expenses(ctx.token, team_id, q.strip())
        return Response(
            content=expenses_csv(rows, ctx.membership.teams.currency),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="expenses-{team_id}.csv"'},
        )

    @router.get("/teams/{team_id}/audit")
    def audit(request: Request, team_id: UUID,
              page_number: Annotated[int, Query(alias="page", ge=1, le=10000)] = 1) -> Response:
        ctx = team_context(request, team_id)
        rows = ctx.store.audit_entries(ctx.token, team_id, page_number)
        return page(request, "audit.html", {
            "membership": ctx.membership, "entries": rows[:PAGE_SIZE],
            "page_number": page_number, "has_next": len(rows) > PAGE_SIZE,
        })

    @router.get("/teams/{team_id}/expenses/new")
    def new_form(request: Request, team_id: UUID) -> Response:
        ctx = team_context(request, team_id)
        require_writer(ctx)
        return form_page(request, ctx, ctx.store.members(ctx.token, team_id))

    async def save(
        request: Request, team_id: UUID, expense_id: UUID | None = None,
    ) -> Response:
        ctx = await run_in_threadpool(team_context, request, team_id)
        require_writer(ctx)
        expense = (
            await run_in_threadpool(editable_expense, ctx, expense_id) if expense_id else None
        )
        members = await run_in_threadpool(ctx.store.members, ctx.token, team_id)
        fields = {"csrf", "amount_minor", "description", "expense_date", "split_mode"}
        optional = {
            field for member in members
            for field in (f"include_{member.user_id}", f"split_{member.user_id}")
        }
        form = await read_form(request, fields, optional, max_bytes=131_072)
        cookies.validate_csrf(request, form["csrf"])
        try:
            payload = expense_input(form, members)
            result = await run_in_threadpool(
                ctx.store.save, ctx.token, team_id, payload, expense_id
            )
        except ExpenseError as exc:
            if exc.status != 400:
                raise
            return form_page(request, ctx, members, expense, submitted=form, error=exc.message)
        return RedirectResponse(f"/teams/{team_id}/expenses/{result}", status_code=303)

    @router.post("/teams/{team_id}/expenses/new")
    async def create_expense(request: Request, team_id: UUID) -> Response:
        return await save(request, team_id)

    @router.get("/teams/{team_id}/expenses/{expense_id}")
    def detail(request: Request, team_id: UUID, expense_id: UUID) -> Response:
        ctx = team_context(request, team_id)
        expense = ctx.store.expense(ctx.token, team_id, expense_id)
        return page(request, "expense_detail.html", {
            "membership": ctx.membership, "expense": expense, "splits": expense.expense_splits,
            "can_edit": can_edit(ctx.membership, ctx.user.id, expense),
            "can_decide": can_decide(ctx.membership, ctx.user.id, expense),
            "can_reimburse": can_reimburse(ctx.membership, expense),
        })

    @router.get("/teams/{team_id}/expenses/{expense_id}/edit")
    def edit_form(request: Request, team_id: UUID, expense_id: UUID) -> Response:
        ctx = team_context(request, team_id)
        require_writer(ctx)
        expense = editable_expense(ctx, expense_id)
        return form_page(
            request, ctx, ctx.store.members(ctx.token, team_id), expense,
            expense.expense_splits,
        )

    @router.post("/teams/{team_id}/expenses/{expense_id}/edit")
    async def edit_expense(request: Request, team_id: UUID, expense_id: UUID) -> Response:
        return await save(request, team_id, expense_id)


    def require_approver(ctx: TeamContext) -> None:
        if ctx.membership.role not in APPROVERS:
            raise ExpenseError(403, "Only an owner or approver can perform this action.")

    @router.post("/teams/{team_id}/expenses/{expense_id}/decision")
    async def decide_expense(request: Request, team_id: UUID, expense_id: UUID) -> Response:
        ctx = await run_in_threadpool(team_context, request, team_id)
        require_approver(ctx)
        form = await read_form(request, {"csrf", "action"})
        cookies.validate_csrf(request, form["csrf"])
        decision: Decision
        if form["action"] == "approve":
            decision = "approve"
        elif form["action"] == "reject":
            decision = "reject"
        else:
            raise ExpenseError(400, "Choose approve or reject.")
        expense = await run_in_threadpool(ctx.store.expense, ctx.token, team_id, expense_id)
        if expense.submitted_by == ctx.user.id:
            raise ExpenseError(403, "You cannot decide your own expense.")
        if expense.status != "pending":
            raise ExpenseError(409, "Only pending expenses can be approved or rejected.")
        await run_in_threadpool(ctx.store.decide, ctx.token, team_id, expense_id, decision)
        return RedirectResponse(f"/teams/{team_id}/expenses/{expense_id}", status_code=303)

    @router.post("/teams/{team_id}/expenses/{expense_id}/reimburse")
    async def reimburse_expense(request: Request, team_id: UUID, expense_id: UUID) -> Response:
        ctx = await run_in_threadpool(team_context, request, team_id)
        require_approver(ctx)
        form = await read_form(request, {"csrf"})
        cookies.validate_csrf(request, form["csrf"])
        expense = await run_in_threadpool(ctx.store.expense, ctx.token, team_id, expense_id)
        if expense.status != "approved":
            raise ExpenseError(409, "Only approved expenses can be reimbursed.")
        await run_in_threadpool(ctx.store.reimburse, ctx.token, team_id, expense_id)
        return RedirectResponse(f"/teams/{team_id}/expenses/{expense_id}", status_code=303)

    @router.get("/teams/{team_id}/budget")
    def budget(request: Request, team_id: UUID) -> Response:
        ctx = team_context(request, team_id)
        return page(request, "budget.html", {
            "membership": ctx.membership, "budget": ctx.store.budget(ctx.token, team_id),
        })

    @router.post("/teams/{team_id}/budget")
    async def adjust_budget(request: Request, team_id: UUID) -> Response:
        ctx = await run_in_threadpool(team_context, request, team_id)
        if ctx.membership.role != "owner":
            raise ExpenseError(403, "Only the team owner can adjust the budget.")
        form = await read_form(request, {"csrf", "delta_minor"})
        cookies.validate_csrf(request, form["csrf"])
        delta = parse_delta(form["delta_minor"])
        await run_in_threadpool(ctx.store.adjust_budget, ctx.token, team_id, delta)
        return RedirectResponse(f"/teams/{team_id}/budget", status_code=303)

    return router
