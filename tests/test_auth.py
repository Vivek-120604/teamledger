"""Test the browser-facing auth flow without network access."""

import base64
import json
from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from teamledger.auth import AuthSettings
from teamledger.main import create_app

SESSION_COOKIE = "__Host-teamledger-session"
CSRF_COOKIE = "__Host-teamledger-csrf"
TOKEN = "header.payload.signature"
PUBLIC_KEY = "sb_publishable_test_only"
EMAIL = "synthetic@example.invalid"
USER = {
    "id": "00000000-0000-4000-8000-000000000001",
    "email": EMAIL,
    "role": "authenticated",
    "is_anonymous": False,
}


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> TestClient:
    settings = AuthSettings("https://auth.example.invalid", SecretStr(PUBLIC_KEY))
    app = create_app(settings, auth_transport=httpx.MockTransport(handler))
    return TestClient(app, base_url="https://teamledger.example.invalid", follow_redirects=False)


def login_form(client: TestClient) -> dict[str, str]:
    page = client.get("/")
    assert page.status_code == 200
    csrf = client.cookies[CSRF_COOKIE]
    assert f'value="{csrf}"' in page.text
    return {"email": EMAIL, "password": "test-only-password", "csrf": csrf}


def auth_success(request: httpx.Request) -> httpx.Response:
    assert request.headers["apikey"] == PUBLIC_KEY
    if request.url.path == "/auth/v1/token":
        assert request.method == "POST"
        assert request.url.params["grant_type"] == "password"
        assert json.loads(request.content) == {
            "email": EMAIL, "password": "test-only-password"
        }
        return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200, "user": USER})
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    if request.url.path == "/auth/v1/user":
        assert request.method == "GET"
        return httpx.Response(200, json=USER)
    if request.url.path == "/auth/v1/logout":
        assert request.method == "POST"
        assert request.url.params["scope"] == "local"
        return httpx.Response(204)
    raise AssertionError("Unexpected Auth API call")


def no_calls(request: httpx.Request) -> httpx.Response:
    raise AssertionError("Auth API must not be called")


def test_sign_in_validates_identity_each_time_and_signs_out() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return auth_success(request)

    with make_client(handler) as client:
        assert client.get("/workspace").headers["location"] == "/"
        form = login_form(client)
        reply = client.post("/signin", data=form)
        assert reply.status_code == 303
        assert reply.headers["location"] == "/workspace"
        assert TOKEN not in reply.text
        assert client.cookies[SESSION_COOKIE] == TOKEN
        assert client.cookies[CSRF_COOKIE] != form["csrf"]
        access_cookie = next(
            value for value in reply.headers.get_list("set-cookie") if SESSION_COOKIE in value
        )
        for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=3600"):
            assert attribute in access_cookie
        assert "Domain=" not in access_cookie
        assert reply.headers["cache-control"] == "no-store"
        for _ in range(2):
            page = client.get("/workspace")
            assert page.status_code == 200
            assert EMAIL in page.text
            assert TOKEN not in page.text
            assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert client.get("/signout").status_code == 405
        assert client.post("/signout", data={"csrf": form["csrf"]}).status_code == 403
        reply = client.post("/signout", data={"csrf": client.cookies[CSRF_COOKIE]})
        assert reply.status_code == 303
        assert SESSION_COOKIE not in client.cookies
        assert CSRF_COOKIE not in client.cookies
        assert client.get("/workspace").headers["location"] == "/"
        assert paths == [
            "/auth/v1/token", "/auth/v1/user", "/auth/v1/user", "/auth/v1/logout"
        ]


@pytest.mark.parametrize("csrf", ["missing", "wrong", "non-ascii"])
def test_sign_in_rejects_invalid_csrf(csrf: str) -> None:
    with make_client(no_calls) as client:
        form = login_form(client)
        if csrf == "missing":
            del client.cookies[CSRF_COOKIE]
        else:
            form["csrf"] = "é" * 43 if csrf == "non-ascii" else "x" * 43
        assert client.post("/signin", data=form).status_code == 403
        assert SESSION_COOKIE not in client.cookies


@pytest.mark.parametrize("content,content_type,expected", [
    ("email=x&email=y&password=z&csrf=q", "application/x-www-form-urlencoded", 400),
    ("email=x&password=z", "application/x-www-form-urlencoded", 400),
    ("x" * 16_385, "application/x-www-form-urlencoded", 413),
    ("{}", "application/json", 415),
])
def test_malformed_forms_are_rejected(content: str, content_type: str, expected: int) -> None:
    with make_client(no_calls) as client:
        response = client.post("/signin", content=content, headers={"Content-Type": content_type})
        assert response.status_code == expected


@pytest.mark.parametrize("status,app_status", [(400, 401), (401, 401), (429, 503), (500, 503)])
def test_login_failure_is_generic(status: int, app_status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": "private upstream error detail"})

    with make_client(handler) as client:
        response = client.post("/signin", data=login_form(client))
        assert response.status_code == app_status
        assert "private upstream error detail" not in response.text
        assert "test-only-password" not in response.text
        assert SESSION_COOKIE not in client.cookies


def test_login_transport_failure_does_not_log_provider_details() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("private upstream error detail", request=request)

    with make_client(handler) as client:
        response = client.post("/signin", data=login_form(client))
        assert response.status_code == 503
        assert "private upstream error detail" not in response.text
        assert SESSION_COOKIE not in client.cookies


@pytest.mark.parametrize("user_patch", [{"is_anonymous": True}, {"role": "anon"}])
def test_anonymous_or_non_user_token_is_rejected(user_patch: dict[str, bool | str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "access_token": TOKEN, "expires_in": 60, "user": {**USER, **user_patch}
        })

    with make_client(handler) as client:
        assert client.post("/signin", data=login_form(client)).status_code == 401
        assert SESSION_COOKIE not in client.cookies


def test_unexpected_provider_response_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "invalid"})

    with make_client(handler) as client:
        assert client.post("/signin", data=login_form(client)).status_code == 503
        assert SESSION_COOKIE not in client.cookies


def test_expired_session_is_cleared() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/auth/v1/user"
        return httpx.Response(401)

    with make_client(handler) as client:
        client.cookies.set(SESSION_COOKIE, TOKEN)
        response = client.get("/workspace")
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert "Max-Age=0" in response.headers["set-cookie"]


def test_forged_cookie_is_rejected_before_network_call() -> None:
    with make_client(no_calls) as client:
        client.cookies.set(SESSION_COOKIE, "not-a-jwt")
        assert client.get("/workspace").headers["location"] == "/"


def test_workspace_fails_closed_when_auth_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    with make_client(handler) as client:
        client.cookies.set(SESSION_COOKIE, TOKEN)
        response = client.get("/workspace")
        assert response.status_code == 503
        assert "Signed in as" not in response.text


def test_sign_out_clears_browser_session_even_if_provider_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/v1/logout":
            return httpx.Response(503)
        return auth_success(request)

    with make_client(handler) as client:
        assert client.post("/signin", data=login_form(client)).status_code == 303
        response = client.post("/signout", data={"csrf": client.cookies[CSRF_COOKIE]})
        assert response.status_code == 503
        assert SESSION_COOKIE not in client.cookies
        assert CSRF_COOKIE not in client.cookies


def test_workspace_escapes_identity_from_provider() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/v1/user":
            return httpx.Response(200, json={**USER, "email": "<script>bad()</script>"})
        return auth_success(request)

    with make_client(handler) as client:
        assert client.post("/signin", data=login_form(client)).status_code == 303
        page = client.get("/workspace")
        assert "&lt;script&gt;bad()&lt;/script&gt;" in page.text
        assert "<script>" not in page.text


def legacy_key(role: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"role": role}).encode()).decode().rstrip("=")
    return f"test.{payload}.signature"


@pytest.mark.parametrize("key", ["sb_secret_test_only", legacy_key("service_role"), "bad"])
def test_privileged_or_malformed_api_keys_are_rejected(key: str) -> None:
    with pytest.raises(ValueError, match="publishable or legacy anon"):
        AuthSettings("https://auth.example.invalid", SecretStr(key))


def test_legacy_anon_key_is_accepted() -> None:
    assert AuthSettings("http://127.0.0.1:54321", SecretStr(legacy_key("anon")))


@pytest.mark.parametrize("url", [
    "http://auth.example.invalid", "https://user:pass@auth.example.invalid",
    "https://auth.example.invalid/path", "https://auth.example.invalid?x=1",
])
def test_unsafe_supabase_url_rejected(url: str) -> None:
    with pytest.raises(ValueError, match="HTTPS project origin"):
        AuthSettings(url, SecretStr(PUBLIC_KEY))


def test_local_http_development_cookie_opt_in() -> None:
    settings = AuthSettings(
        "http://127.0.0.1:54321", SecretStr(PUBLIC_KEY), secure_cookies=False
    )
    with TestClient(create_app(settings, auth_transport=httpx.MockTransport(auth_success)),
                    follow_redirects=False) as client:
        client.get("/")
        response = client.post("/signin", data={
            "email": EMAIL, "password": "test-only-password",
            "csrf": client.cookies["teamledger-csrf"],
        })
        assert response.status_code == 303
        assert client.cookies["teamledger-session"] == TOKEN
        assert "Secure" not in response.headers["set-cookie"]
