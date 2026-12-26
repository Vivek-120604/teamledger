"""Typed expense models, deterministic splits and user-scoped Data API access."""

import re
from datetime import date, datetime
from typing import Literal, TypeVar
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from teamledger.auth import AuthRejected, AuthSettings, valid_token

Role = Literal["owner", "approver", "member", "viewer"]
ExpenseStatus = Literal["pending", "approved", "rejected", "reimbursed"]
AuditEntity = Literal[
    "teams", "team_memberships", "team_budgets", "expenses", "expense_splits", "reimbursements"
]
WRITERS = {"owner", "approver", "member"}
APPROVERS = {"owner", "approver"}
Decision = Literal["approve", "reject"]
MAX_AMOUNT = 2**63 - 1
MAX_SPLITS = 100
PAGE_SIZE = 50
EXPORT_LIMIT = 1000
EXPENSE_COLUMNS = "id,team_id,submitted_by,amount_minor,description,expense_date,status"
T = TypeVar("T")


class Team(BaseModel):
    id: UUID
    name: str
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class Membership(BaseModel):
    team_id: UUID
    user_id: UUID
    role: Role
    teams: Team


class Member(BaseModel):
    user_id: UUID
    role: Role


class Expense(BaseModel):
    id: UUID
    team_id: UUID
    submitted_by: UUID
    amount_minor: int = Field(gt=0, le=MAX_AMOUNT)
    description: str
    expense_date: date
    status: ExpenseStatus
    decided_by: UUID | None = None
    decided_at: datetime | None = None


class Budget(BaseModel):
    team_id: UUID
    available_minor: int = Field(ge=0, le=MAX_AMOUNT)


class AuditEntry(BaseModel):
    id: UUID
    team_id: UUID
    actor_id: UUID | None
    entity_type: AuditEntity
    entity_id: UUID
    entity_key: dict[str, UUID] | None
    action: Literal["INSERT", "UPDATE", "DELETE"]
    occurred_at: datetime


class Split(BaseModel):
    user_id: UUID
    amount_minor: int = Field(gt=0, le=MAX_AMOUNT)


class ExpenseDetail(Expense):
    expense_splits: list[Split]


class ExpenseInput(BaseModel):
    amount_minor: int = Field(gt=0, le=MAX_AMOUNT)
    description: str = Field(min_length=1, max_length=500)
    expense_date: date
    splits: list[Split] = Field(min_length=1, max_length=MAX_SPLITS)


class ExpenseError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message


def parse_minor(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,19}", value) or not 0 < int(value) <= MAX_AMOUNT:
        raise ExpenseError(400, "Enter a positive whole number of minor currency units.")
    return int(value)


def parse_delta(value: str) -> int:
    if not re.fullmatch(r"[+-]?[0-9]{1,19}", value):
        raise ExpenseError(400, "Enter a signed whole number of minor currency units.")
    delta = int(value)
    if not -(MAX_AMOUNT + 1) <= delta <= MAX_AMOUNT or delta == 0:
        raise ExpenseError(400, "Enter a nonzero adjustment within the supported range.")
    return delta


def make_splits(
    amount: int, mode: str, participants: list[UUID], allocations: dict[UUID, str]
) -> list[Split]:
    if not 1 <= len(participants) <= MAX_SPLITS or len(set(participants)) != len(participants):
        raise ExpenseError(400, "Select between 1 and 100 distinct participants.")
    # Stable UUID order decides who receives any indivisible remainder.
    people = sorted(participants)
    if mode == "equal":
        quotient, remainder = divmod(amount, len(people))
        if quotient < 1:
            raise ExpenseError(400, "The amount is too small to split among these participants.")
        return [
            Split(user_id=user, amount_minor=quotient + int(i < remainder))
            for i, user in enumerate(people)
        ]
    if mode != "custom":
        raise ExpenseError(400, "Choose equal or custom splits.")
    splits = [
        Split(user_id=user, amount_minor=parse_minor(allocations.get(user, ""))) for user in people
    ]
    if sum(split.amount_minor for split in splits) != amount:
        raise ExpenseError(400, "Custom allocations must add up exactly to the expense amount.")
    return splits


def expense_input(form: dict[str, str], members: list[Member]) -> ExpenseInput:
    amount = parse_minor(form["amount_minor"])
    description = form["description"].strip()
    if not 1 <= len(description) <= 500:
        raise ExpenseError(400, "Description must contain between 1 and 500 characters.")
    try:
        expense_date = date.fromisoformat(form["expense_date"])
    except ValueError:
        raise ExpenseError(400, "Choose a valid expense date.") from None
    participants = [
        member.user_id for member in members if form.get(f"include_{member.user_id}") == "1"
    ]
    allocations = {
        member.user_id: form.get(f"split_{member.user_id}", "") for member in members
    }
    return ExpenseInput(
        amount_minor=amount, description=description, expense_date=expense_date,
        splits=make_splits(amount, form["split_mode"], participants, allocations),
    )


def can_edit(membership: Membership, actor: UUID, expense: Expense) -> bool:
    return (
        membership.role in WRITERS and expense.team_id == membership.team_id
        and expense.submitted_by == actor and expense.status == "pending"
    )


def can_decide(membership: Membership, actor: UUID, expense: Expense) -> bool:
    return (
        membership.role in APPROVERS and expense.team_id == membership.team_id
        and expense.submitted_by != actor and expense.status == "pending"
    )


def can_reimburse(membership: Membership, expense: Expense) -> bool:
    return (
        membership.role in APPROVERS and expense.team_id == membership.team_id
        and expense.status == "approved"
    )


def literal_search(query: str) -> str:
    """Escape PostgreSQL regex metacharacters; PostgREST receives a literal substring."""
    return "imatch." + re.sub(r"([\\.\^\$\*\+\?\(\)\[\]\{\}\|])", r"\\\1", query)


class ExpenseStore:
    def __init__(
        self, settings: AuthSettings, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.settings = settings
        self.transport = transport

    def _request(
        self, method: str, path: str, token: str, result: TypeAdapter[T],
        *, params: dict[str, str] | None = None, data: dict[str, object] | None = None,
        complete_collection: bool = False,
    ) -> T:
        if not valid_token(token):
            raise AuthRejected
        try:
            with httpx.Client(
                base_url=self.settings.url.rstrip("/") + "/rest/v1/",
                transport=self.transport, timeout=10, follow_redirects=False, trust_env=False,
            ) as client:
                headers = {
                    "apikey": self.settings.publishable_key.get_secret_value(),
                    "Authorization": f"Bearer {token}",
                }
                if complete_collection:
                    headers["Prefer"] = "count=exact"
                response = client.request(method, path, params=params, json=data, headers=headers)
        except httpx.HTTPError:
            raise ExpenseError(503, "Expense data is temporarily unavailable.") from None
        if response.status_code == 401:
            raise AuthRejected
        if response.status_code in {403, 404}:
            raise ExpenseError(404, "Team or expense not found.")
        if response.status_code == 409:
            message = (
                "This expense can no longer be edited." if path == "rpc/edit_pending_expense"
                else "Expense state has changed or the requested action is no longer available."
            )
            raise ExpenseError(409, message)
        if response.status_code == 422 and path in {"rpc/decide_expense", "rpc/adjust_team_budget"}:
            raise ExpenseError(422, "The team budget cannot cover this change.")
        if response.status_code == 400 and method == "POST":
            raise ExpenseError(400, "The expense or split allocations are invalid.")
        if not response.is_success:
            raise ExpenseError(503, "Expense data is temporarily unavailable.")
        try:
            value = result.validate_json(response.content)
        except ValidationError:
            raise ExpenseError(503, "Expense data is temporarily unavailable.") from None
        if complete_collection:
            match = re.fullmatch(r"(?:\*|0-([0-9]+))/([0-9]+)",
                                 response.headers.get("Content-Range", ""))
            if not isinstance(value, list) or match is None:
                raise ExpenseError(503, "Could not verify that the export is complete.")
            returned = int(match[1]) + 1 if match[1] is not None else 0
            total = int(match[2])
            if returned != len(value) or returned > total:
                raise ExpenseError(503, "Could not verify that the export is complete.")
            if total > EXPORT_LIMIT or total > len(value):
                raise ExpenseError(422, "Too many matching expenses to export. Narrow your search.")
        return value

    def memberships(self, token: str, actor: UUID, team: UUID | None = None) -> list[Membership]:
        params = {
            "select": "team_id,user_id,role,teams(id,name,currency)",
            "user_id": f"eq.{actor}", "order": "team_id", "limit": "1001",
        }
        if team is not None:
            params["team_id"] = f"eq.{team}"
        rows = self._request("GET", "team_memberships", token, TypeAdapter(list[Membership]),
                             params=params)
        if len(rows) >= 1000:
            raise ExpenseError(409, "Too many teams to display.")
        if any(row.user_id != actor or row.teams.id != row.team_id
               or (team is not None and row.team_id != team) for row in rows):
            raise ExpenseError(503, "Invalid team membership response.")
        return rows

    def membership(self, token: str, actor: UUID, team: UUID) -> Membership:
        rows = self.memberships(token, actor, team)
        if len(rows) != 1:
            raise ExpenseError(404, "Team or expense not found.")
        return rows[0]

    def members(self, token: str, team: UUID) -> list[Member]:
        rows = self._request("GET", "team_memberships", token, TypeAdapter(list[Member]), params={
            "select": "user_id,role", "team_id": f"eq.{team}", "order": "user_id",
            "limit": "1000",
        })
        if len(rows) >= 1000:
            raise ExpenseError(409, "This team is too large for the expense form.")
        return rows

    def list_expenses(self, token: str, team: UUID, query: str, page: int) -> list[Expense]:
        params = {
            "select": EXPENSE_COLUMNS,
            "team_id": f"eq.{team}", "order": "expense_date.desc,id.desc",
            "limit": str(PAGE_SIZE + 1), "offset": str((page - 1) * PAGE_SIZE),
        }
        if query:
            params["description"] = literal_search(query)
        rows = self._request("GET", "expenses", token, TypeAdapter(list[Expense]), params=params)
        if any(row.team_id != team for row in rows):
            raise ExpenseError(503, "Invalid expense response.")
        return rows

    def export_expenses(self, token: str, team: UUID, query: str) -> list[Expense]:
        # Read the rows and exact count in one request, avoiding inconsistent
        # snapshots across multiple export pages and silently truncated files.
        params = {
            "select": EXPENSE_COLUMNS, "team_id": f"eq.{team}",
            "order": "expense_date.desc,id.desc", "limit": str(EXPORT_LIMIT),
        }
        if query:
            params["description"] = literal_search(query)
        rows = self._request(
            "GET", "expenses", token, TypeAdapter(list[Expense]), params=params,
            complete_collection=True,
        )
        if any(row.team_id != team for row in rows):
            raise ExpenseError(503, "Invalid expense response.")
        return rows

    def audit_entries(self, token: str, team: UUID, page: int) -> list[AuditEntry]:
        rows = self._request("GET", "audit_entries", token, TypeAdapter(list[AuditEntry]), params={
            "select": "id,team_id,actor_id,entity_type,entity_id,entity_key,action,occurred_at",
            "team_id": f"eq.{team}", "order": "occurred_at.desc,id.desc",
            "limit": str(PAGE_SIZE + 1), "offset": str((page - 1) * PAGE_SIZE),
        })
        if any(row.team_id != team for row in rows):
            raise ExpenseError(503, "Invalid audit response.")
        return rows

    def expense(self, token: str, team: UUID, expense_id: UUID) -> ExpenseDetail:
        # Embedded allocations are read in the same Postgres snapshot as the parent.
        rows = self._request("GET", "expenses", token, TypeAdapter(list[ExpenseDetail]), params={
            "select": (
                "id,team_id,submitted_by,amount_minor,description,expense_date,status,"
                "decided_by,decided_at,expense_splits(user_id,amount_minor)"
            ),
            "team_id": f"eq.{team}", "id": f"eq.{expense_id}", "limit": "2",
        })
        if len(rows) != 1 or rows[0].team_id != team or rows[0].id != expense_id:
            raise ExpenseError(404, "Team or expense not found.")
        return rows[0]

    def save(
        self, token: str, team: UUID, expense: ExpenseInput, expense_id: UUID | None = None
    ) -> UUID:
        payload: dict[str, object] = {
            "p_team_id": str(team), "p_amount_minor": expense.amount_minor,
            "p_description": expense.description,
            "p_expense_date": expense.expense_date.isoformat(),
            "p_splits": [split.model_dump(mode="json") for split in expense.splits],
        }
        endpoint = "rpc/submit_expense"
        if expense_id is not None:
            endpoint = "rpc/edit_pending_expense"
            payload["p_expense_id"] = str(expense_id)
        result = self._request("POST", endpoint, token, TypeAdapter(UUID), data=payload)
        if expense_id is not None and result != expense_id:
            raise ExpenseError(503, "Invalid expense response.")
        return result

    def budget(self, token: str, team: UUID) -> Budget:
        rows = self._request("GET", "team_budgets", token, TypeAdapter(list[Budget]), params={
            "select": "team_id,available_minor", "team_id": f"eq.{team}", "limit": "2",
        })
        if len(rows) != 1 or rows[0].team_id != team:
            raise ExpenseError(404, "Team budget not found.")
        return rows[0]

    def decide(self, token: str, team: UUID, expense_id: UUID, decision: Decision) -> None:
        self._transition(token, team, expense_id, "rpc/decide_expense", {"p_decision": decision})

    def reimburse(self, token: str, team: UUID, expense_id: UUID) -> None:
        self._transition(token, team, expense_id, "rpc/reimburse_expense", {})

    def _transition(
        self, token: str, team: UUID, expense_id: UUID, path: str, extra: dict[str, object]
    ) -> None:
        payload: dict[str, object] = {
            "p_team_id": str(team), "p_expense_id": str(expense_id), **extra,
        }
        result = self._request("POST", path, token, TypeAdapter(UUID), data=payload)
        if result != expense_id:
            raise ExpenseError(503, "Invalid expense response.")

    def adjust_budget(self, token: str, team: UUID, delta: int) -> int:
        balance = self._request(
            "POST", "rpc/adjust_team_budget", token, TypeAdapter(int),
            data={"p_team_id": str(team), "p_delta_minor": delta},
        )
        if not 0 <= balance <= MAX_AMOUNT:
            raise ExpenseError(503, "Invalid budget response.")
        return balance
