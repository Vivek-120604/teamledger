"""Supabase Auth client. Application requests use only a public API key."""

import base64
import binascii
import json
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, SecretStr, ValidationError

JWT_PATTERN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
MAX_TOKEN_LENGTH = 3600
MAX_SESSION_SECONDS = 3600


def valid_token(token: str) -> bool:
    return len(token) <= MAX_TOKEN_LENGTH and JWT_PATTERN.fullmatch(token) is not None


def public_key(key: str) -> bool:
    """Accept publishable keys and legacy anon JWTs, never privileged keys."""
    if re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]+", key):
        return True
    if not valid_token(key):
        return False
    try:
        payload = key.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return isinstance(claims, dict) and claims.get("role") == "anon"
    except (ValueError, binascii.Error, UnicodeError):
        return False


@dataclass(frozen=True)
class AuthSettings:
    url: str
    publishable_key: SecretStr
    secure_cookies: bool = True

    def __post_init__(self) -> None:
        try:
            parsed = urlsplit(self.url)
            permitted = parsed.scheme == "https" or (
                parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            )
            valid = (
                permitted and parsed.hostname and not parsed.username and not parsed.password
                and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("SUPABASE_URL must be an HTTPS project origin or local HTTP origin")
        if not public_key(self.publishable_key.get_secret_value()):
            raise ValueError("SUPABASE_PUBLISHABLE_KEY must be a publishable or legacy anon key")

    @classmethod
    def from_environment(cls) -> "AuthSettings | None":
        url = os.environ.get("SUPABASE_URL", "").strip()
        key = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "").strip()
        if not url and not key:
            return None
        if not url or not key:
            raise ValueError("Both Supabase settings are required")
        secure = os.environ.get("TEAMLEDGER_SECURE_COOKIES", "true").lower()
        if secure not in {"true", "false"}:
            raise ValueError("TEAMLEDGER_SECURE_COOKIES must be true or false")
        return cls(url, SecretStr(key), secure_cookies=secure == "true")


class AuthUser(BaseModel):
    id: UUID
    email: str = Field(min_length=1, max_length=254)
    role: str
    is_anonymous: bool = False


class TokenResponse(BaseModel):
    access_token: SecretStr
    expires_in: int = Field(gt=0)
    user: AuthUser


class AuthRejected(Exception):
    """Credentials or the user access token were not accepted."""


class AuthUnavailable(Exception):
    """Supabase Auth could not complete the request."""


class SupabaseAuth:
    def __init__(
        self, settings: AuthSettings, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.settings = settings
        self.transport = transport

    def _request(
        self, method: str, path: str, *, token: str | None = None,
        params: dict[str, str] | None = None, data: dict[str, str] | None = None
    ) -> httpx.Response:
        headers = {"apikey": self.settings.publishable_key.get_secret_value()}
        if token is not None:
            if not valid_token(token):
                raise AuthRejected
            headers["Authorization"] = f"Bearer {token}"
        try:
            with httpx.Client(
                base_url=self.settings.url.rstrip("/") + "/auth/v1/",
                transport=self.transport, timeout=10, follow_redirects=False, trust_env=False,
            ) as client:
                response = client.request(method, path, headers=headers, params=params, json=data)
        except httpx.HTTPError:
            raise AuthUnavailable from None
        if response.status_code in {400, 401, 403, 404, 422}:
            raise AuthRejected
        if not response.is_success:
            raise AuthUnavailable
        return response

    @staticmethod
    def _validate_user(user: AuthUser) -> AuthUser:
        if user.role != "authenticated" or user.is_anonymous:
            raise AuthRejected
        return user

    def sign_in(self, email: str, password: str) -> TokenResponse:
        response = self._request(
            "POST", "token", params={"grant_type": "password"},
            data={"email": email, "password": password}
        )
        try:
            session = TokenResponse.model_validate_json(response.content)
        except ValidationError:
            raise AuthUnavailable from None
        self._validate_user(session.user)
        if not valid_token(session.access_token.get_secret_value()):
            raise AuthUnavailable
        return session

    def user(self, token: str) -> AuthUser:
        response = self._request("GET", "user", token=token)
        try:
            user = AuthUser.model_validate_json(response.content)
        except ValidationError:
            raise AuthUnavailable from None
        return self._validate_user(user)

    def sign_out(self, token: str) -> None:
        self._request("POST", "logout", token=token, params={"scope": "local"})
