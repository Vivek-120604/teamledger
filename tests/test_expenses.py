"""Expense calculation, permissions and server-rendered route tests."""

import json
from collections.abc import Callable
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from teamledger.auth import AuthSettings
from teamledger.expenses import ExpenseError, literal_search, make_splits, parse_delta, parse_minor
from teamledger.main import create_app

TEAM = UUID("10000000-0000-4000-8000-000000000001")
OTHER_TEAM = UUID("10000000-0000-4000-8000-000000000002")
ACTOR = UUID("00000000-0000-4000-8000-000000000003")
OTHER = UUID("00000000-0000-4000-8000-000000000001")
EXPENSE = UUID("20000000-0000-4000-8000-000000000001")
TOKEN = "mock.header.signature"
ROOT = f"/teams/{TEAM}/expenses"


def test_equal_splits_distribute_remainder_in_stable_order() -> None:
    splits = make_splits(101, "equal", [ACTOR, OTHER], {})
    assert [(x.user_id, x.amount_minor) for x in splits] == [(OTHER, 51), (ACTOR, 50)]
    assert make_splits(101, "equal", [OTHER, ACTOR], {}) == splits


def test_custom_splits_require_exact_total() -> None:
    splits = make_splits(100, "custom", [ACTOR, OTHER], {ACTOR: "70", OTHER: "30"})
    assert sum(x.amount_minor for x in splits) == 100
    with pytest.raises(ExpenseError, match="add up exactly"):
        make_splits(101, "custom", [ACTOR, OTHER], {ACTOR: "70", OTHER: "30"})


@pytest.mark.parametrize("amount", ["", "0", "-10", "1.25", "1e3", "9223372036854775808", "１"])
def test_invalid_minor_units(amount: str) -> None:
    with pytest.raises(ExpenseError):
        parse_minor(amount)


def test_split_requires_positive_unique_participants() -> None:
    for people in ([], [ACTOR, ACTOR], [ACTOR, OTHER]):
        with pytest.raises(ExpenseError):
            make_splits(1, "equal", people, {})


def test_search_special_characters_are_literal() -> None:
    assert literal_search("a.*(b)") == r"imatch.a\.\*\(b\)"


def auth_api(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/auth/v1/user"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    return httpx.Response(200, json={
        "id": str(ACTOR), "email": "member@example.invalid",
        "role": "authenticated", "is_anonymous": False,
    })


class MockData:
    def __init__(
        self, *, role: str = "member", status: str = "pending",
        submitter: UUID = ACTOR,
    ) -> None:
        self.role = role
        self.status = status
        self.submitter = submitter
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        assert request.headers["apikey"] == "sb_publishable_test"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        params = request.url.params
        if request.url.path == "/rest/v1/team_memberships":
            if "user_id" in params:
                assert params["user_id"] == f"eq.{ACTOR}"
                if params.get("team_id") == f"eq.{OTHER_TEAM}":
                    return httpx.Response(200, json=[])
                return httpx.Response(200, json=[{
                    "team_id": str(TEAM), "user_id": str(ACTOR), "role": self.role,
                    "teams": {"id": str(TEAM), "name": "Northwind Studio", "currency": "USD"},
                }])
            assert params["team_id"] == f"eq.{TEAM}"
            return httpx.Response(200, json=[
                {"user_id": str(ACTOR), "role": self.role},
                {"user_id": str(OTHER), "role": "owner"},
            ])
        if request.url.path == "/rest/v1/expenses":
            assert params["team_id"] == f"eq.{TEAM}"
            return httpx.Response(200, json=[{
                "id": str(EXPENSE), "team_id": str(TEAM), "submitted_by": str(self.submitter),
                "amount_minor": 101, "description": "<script>Lunch</script>",
                "expense_date": "2026-01-15", "status": self.status,
                "expense_splits": [{"user_id": str(ACTOR), "amount_minor": 101}],
            }])
        if request.url.path == "/rest/v1/team_budgets":
            assert params["team_id"] == f"eq.{TEAM}"
            return httpx.Response(200, json=[{"team_id": str(TEAM), "available_minor": 500}])
        if request.url.path == "/rest/v1/rpc/adjust_team_budget":
            assert request.method == "POST"
            return httpx.Response(200, json=600)
        if request.url.path in {
            "/rest/v1/rpc/submit_expense", "/rest/v1/rpc/edit_pending_expense",
            "/rest/v1/rpc/decide_expense", "/rest/v1/rpc/reimburse_expense",
        }:
            assert request.method == "POST"
            return httpx.Response(200, json=str(EXPENSE))
        raise AssertionError("Unexpected Data API request")

    def mutations(self) -> list[httpx.Request]:
        return [call for call in self.calls if call.method == "POST"]


def client_for(
    database: Callable[[httpx.Request], httpx.Response], *, signed_in: bool = True,
) -> TestClient:
    settings = AuthSettings("https://auth.example.invalid", SecretStr("sb_publishable_test"))
    app = create_app(
        settings, auth_transport=httpx.MockTransport(auth_api),
        data_transport=httpx.MockTransport(database),
    )
    client = TestClient(app, base_url="https://teamledger.example.invalid", follow_redirects=False)
    if signed_in:
        client.cookies.set("__Host-teamledger-session", TOKEN)
    return client


def form(client: TestClient, *, mode: str = "equal") -> dict[str, str]:
    return {
        "csrf": client.cookies["__Host-teamledger-csrf"], "description": "Lunch",
        "amount_minor": "101", "expense_date": "2026-01-15", "split_mode": mode,
        f"include_{ACTOR}": "1", f"include_{OTHER}": "1",
        f"split_{ACTOR}": "50", f"split_{OTHER}": "51",
    }


def test_team_list_search_and_detail_are_scoped_and_escaped() -> None:
    data = MockData()
    with client_for(data) as client:
        assert "Northwind Studio" in client.get("/teams").text
        response = client.get(ROOT, params={"q": "a.*(b)", "page": "2"})
        assert response.status_code == 200
        assert "&lt;script&gt;Lunch&lt;/script&gt;" in response.text
        assert "<script>" not in response.text
        request = data.calls[-1]
        assert request.url.params["description"] == literal_search("a.*(b)")
        assert request.url.params["offset"] == "50"
        detail = client.get(f"{ROOT}/{EXPENSE}")
        assert detail.status_code == 200
        assert "expense_splits(user_id,amount_minor)" in data.calls[-1].url.params["select"]
        assert not any(call.url.path.endswith("/expense_splits") for call in data.calls)
        assert client.get(f"/teams/{OTHER_TEAM}/expenses").status_code == 404
        # Membership denial happens before attempting to fetch any expense rows.
        assert data.calls[-1].url.path.endswith("/team_memberships")


def test_unauthenticated_requests_are_redirected() -> None:
    data = MockData()
    with client_for(data, signed_in=False) as client:
        assert client.get(ROOT).headers["location"] == "/"
        assert not data.calls


def test_create_passes_only_validated_data_and_uses_equal_minor_units() -> None:
    data = MockData()
    with client_for(data) as client:
        assert client.get(f"{ROOT}/new").status_code == 200
        response = client.post(f"{ROOT}/new", data=form(client))
        assert response.status_code == 303
        assert response.headers["location"] == f"{ROOT}/{EXPENSE}"
    payload = json.loads(data.mutations()[0].content)
    assert payload == {
        "p_team_id": str(TEAM), "p_amount_minor": 101, "p_description": "Lunch",
        "p_expense_date": "2026-01-15", "p_splits": [
            {"user_id": str(OTHER), "amount_minor": 51},
            {"user_id": str(ACTOR), "amount_minor": 50},
        ],
    }


def test_edit_own_pending_with_custom_splits() -> None:
    data = MockData()
    with client_for(data) as client:
        assert client.get(f"{ROOT}/{EXPENSE}/edit").status_code == 200
        response = client.post(f"{ROOT}/{EXPENSE}/edit", data=form(client, mode="custom"))
        assert response.status_code == 303
        assert data.mutations()[0].url.path.endswith("edit_pending_expense")
        payload = json.loads(data.mutations()[0].content)
        assert payload["p_expense_id"] == str(EXPENSE)
        assert payload["p_splits"][0]["amount_minor"] == 51


@pytest.mark.parametrize("role,status,submitter,expected", [
    ("viewer", "pending", ACTOR, 403),
    ("owner", "pending", OTHER, 403),
    ("member", "approved", ACTOR, 409),
    ("member", "rejected", ACTOR, 409),
    ("member", "reimbursed", ACTOR, 409),
])
def test_edit_denied_for_viewer_other_author_or_terminal(
    role: str, status: str, submitter: UUID, expected: int,
) -> None:
    data = MockData(role=role, status=status, submitter=submitter)
    with client_for(data) as client:
        client.get(ROOT)
        assert client.get(f"{ROOT}/{EXPENSE}/edit").status_code == expected
        assert client.post(f"{ROOT}/{EXPENSE}/edit", data=form(client)).status_code == expected
        assert not data.mutations()


def test_viewer_cannot_create() -> None:
    data = MockData(role="viewer")
    with client_for(data) as client:
        assert "Submit expense" not in client.get(ROOT).text
        assert client.get(f"{ROOT}/new").status_code == 403
        assert client.post(f"{ROOT}/new", data=form(client)).status_code == 403
        assert not data.mutations()


@pytest.mark.parametrize("bad_field,bad_value,expected", [
    ("csrf", "invalid", 403), ("amount_minor", "-1", 400),
    (f"split_{ACTOR}", "99", 400), ("submitted_by", str(OTHER), 400),
    ("team_id", str(OTHER_TEAM), 400),
    ("include_00000000-0000-4000-8000-000000000005", "1", 400),
])
def test_invalid_or_forged_submission_never_reaches_rpc(
    bad_field: str, bad_value: str, expected: int,
) -> None:
    data = MockData()
    with client_for(data) as client:
        client.get(f"{ROOT}/new")
        fields = form(client, mode="custom")
        fields[bad_field] = bad_value
        assert client.post(f"{ROOT}/new", data=fields).status_code == expected
        assert not data.mutations()


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_owner_or_approver_decides_other_pending_expense(action: str) -> None:
    data = MockData(role="approver", submitter=OTHER)
    with client_for(data) as client:
        page = client.get(f"{ROOT}/{EXPENSE}")
        assert "Approve expense" in page.text and "Reject expense" in page.text
        response = client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "action": action,
        })
        assert response.status_code == 303
    assert data.mutations()[0].url.path.endswith("decide_expense")
    assert json.loads(data.mutations()[0].content) == {
        "p_team_id": str(TEAM), "p_expense_id": str(EXPENSE), "p_decision": action,
    }


@pytest.mark.parametrize("role,status,submitter,expected", [
    ("viewer", "pending", OTHER, 403),
    ("member", "pending", OTHER, 403),
    ("owner", "pending", ACTOR, 403),
    ("approver", "approved", OTHER, 409),
    ("owner", "rejected", OTHER, 409),
    ("owner", "reimbursed", OTHER, 409),
])
def test_forbidden_decisions_are_denied_before_rpc(
    role: str, status: str, submitter: UUID, expected: int,
) -> None:
    data = MockData(role=role, status=status, submitter=submitter)
    with client_for(data) as client:
        page = client.get(f"{ROOT}/{EXPENSE}")
        assert "Approve expense" not in page.text
        response = client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "action": "approve",
        })
        assert response.status_code == expected
        assert not data.mutations()


def test_decision_csrf_and_unknown_action_rejected() -> None:
    data = MockData(role="owner", submitter=OTHER)
    with client_for(data) as client:
        client.get(f"{ROOT}/{EXPENSE}")
        csrf = client.cookies["__Host-teamledger-csrf"]
        assert client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": "forged", "action": "approve",
        }).status_code == 403
        assert client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": csrf, "action": "reimburse",
        }).status_code == 400
        assert not data.mutations()


def test_reimbursement_sends_only_team_and_expense_identity() -> None:
    data = MockData(role="owner", submitter=OTHER, status="approved")
    with client_for(data) as client:
        page = client.get(f"{ROOT}/{EXPENSE}")
        assert "Mark reimbursed" in page.text
        response = client.post(f"{ROOT}/{EXPENSE}/reimburse", data={
            "csrf": client.cookies["__Host-teamledger-csrf"],
        })
        assert response.status_code == 303
    assert data.mutations()[0].url.path.endswith("reimburse_expense")
    assert json.loads(data.mutations()[0].content) == {
        "p_team_id": str(TEAM), "p_expense_id": str(EXPENSE),
    }


@pytest.mark.parametrize("role,status,expected", [
    ("member", "approved", 403), ("viewer", "approved", 403),
    ("owner", "pending", 409), ("owner", "rejected", 409),
    ("approver", "reimbursed", 409),
])
def test_reimbursement_requires_approver_and_approved_state(
    role: str, status: str, expected: int,
) -> None:
    data = MockData(role=role, status=status)
    with client_for(data) as client:
        page = client.get(f"{ROOT}/{EXPENSE}")
        assert "Mark reimbursed" not in page.text
        response = client.post(f"{ROOT}/{EXPENSE}/reimburse", data={
            "csrf": client.cookies["__Host-teamledger-csrf"],
        })
        assert response.status_code == expected
        assert not data.mutations()


def test_owner_adjusts_budget_with_signed_delta() -> None:
    data = MockData(role="owner")
    url = f"/teams/{TEAM}/budget"
    with client_for(data) as client:
        page = client.get(url)
        assert "500 USD minor units" in page.text
        assert "Adjust budget" in page.text
        response = client.post(url, data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "delta_minor": "-100",
        })
        assert response.status_code == 303
    assert json.loads(data.mutations()[0].content) == {
        "p_team_id": str(TEAM), "p_delta_minor": -100,
    }


@pytest.mark.parametrize("role", ["approver", "member", "viewer"])
def test_non_owner_can_read_but_not_adjust_budget(role: str) -> None:
    data = MockData(role=role)
    url = f"/teams/{TEAM}/budget"
    with client_for(data) as client:
        page = client.get(url)
        assert "500 USD minor units" in page.text and "Adjust budget" not in page.text
        response = client.post(url, data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "delta_minor": "100",
        })
        assert response.status_code == 403
        assert not data.mutations()
        assert client.get(f"/teams/{OTHER_TEAM}/budget").status_code == 404


@pytest.mark.parametrize("value", ["0", "1.5", "-9223372036854775809", "9223372036854775808", "x"])
def test_bad_budget_delta(value: str) -> None:
    with pytest.raises(ExpenseError):
        parse_delta(value)


def test_insufficient_budget_is_a_safe_error() -> None:
    data = MockData(role="approver", submitter=OTHER)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/decide_expense"):
            return httpx.Response(422, json={"message": "private database error"})
        return data(request)

    with client_for(handler) as client:
        client.get(f"{ROOT}/{EXPENSE}")
        response = client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "action": "approve",
        })
        assert response.status_code == 422
        assert "team budget cannot cover" in response.text
        assert "private database error" not in response.text
