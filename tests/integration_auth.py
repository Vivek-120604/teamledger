"""Explicit integration test against a disposable local Supabase stack.

Run via pytest tests/integration_auth.py after supabase start. Never point
this test at a hosted project; the admin key is used only to create and
remove one synthetic account on the disposable instance.
"""

import json
import secrets
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from pydantic import SecretStr

from teamledger.auth import AuthSettings
from teamledger.main import create_app


def test_real_supabase_password_auth_and_tenant_isolation() -> None:
    status: dict[str, str] = json.loads(subprocess.run(
        ["supabase", "status", "-o", "json"],
        capture_output=True, text=True, check=True,
    ).stdout)
    origin = status["API_URL"].rstrip("/")
    parsed = urlsplit(origin)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError("Integration tests require a local disposable Supabase instance")
    if parsed.port != 54321:
        raise RuntimeError("Unexpected local Supabase API port")
    public = status.get("PUBLISHABLE_KEY") or status["ANON_KEY"]
    admin = status.get("SERVICE_ROLE_KEY") or status["SECRET_KEY"]
    admin_headers = {"apikey": admin}
    if not admin.startswith("sb_secret_"):
        admin_headers["Authorization"] = f"Bearer {admin}"

    email = f"auth-{uuid4().hex}@example.com"
    password = secrets.token_urlsafe(32) + "Aa1!"
    with httpx.Client(base_url=origin, timeout=15, trust_env=False) as api:
        created = api.post("/auth/v1/admin/users", headers=admin_headers, json={
            "email": email, "password": password, "email_confirm": True,
        })
        assert created.status_code in {200, 201}
        user_id = created.json()["id"]
        try:
            settings = AuthSettings(origin, SecretStr(public))
            with TestClient(
                create_app(settings), base_url="https://teamledger.example.invalid",
                follow_redirects=False,
            ) as browser:
                assert browser.get("/workspace").status_code == 303
                assert browser.get("/").status_code == 200
                csrf = browser.cookies["__Host-teamledger-csrf"]
                wrong = browser.post("/signin", data={
                    "csrf": csrf, "email": email, "password": "incorrect-password",
                })
                assert wrong.status_code == 401
                reply = browser.post("/signin", data={
                    "csrf": csrf, "email": email, "password": password,
                })
                assert reply.status_code == 303
                token = browser.cookies["__Host-teamledger-session"]
                assert browser.get("/workspace").status_code == 200
                page = browser.get("/workspace")
                assert email in page.text
                if token in page.text:
                    raise AssertionError("Access token was exposed in rendered HTML")
                # A real signed-in user without memberships cannot read any team.
                teams = api.get("/rest/v1/teams", headers={
                    "apikey": public, "Authorization": f"Bearer {token}",
                })
                assert teams.status_code == 200
                assert teams.json() == []
                logout = browser.post("/signout", data={
                    "csrf": browser.cookies["__Host-teamledger-csrf"],
                })
                assert logout.status_code == 303
                assert "__Host-teamledger-session" not in browser.cookies
                assert browser.get("/workspace").status_code == 303
        finally:
            removed = api.delete(f"/auth/v1/admin/users/{user_id}", headers=admin_headers)
            assert removed.status_code in {200, 204}
