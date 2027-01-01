#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
FastAPI dependency functions for authentication and authorization.
"""

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from api.services.api_key_service import API_KEY_PREFIX, APIKeyService
from api.services.auth_service import AuthService
from api.services.usage_service import set_current_user
from config.settings import settings

security = HTTPBearer(auto_error=False)
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
auth_service = AuthService()
api_key_service = APIKeyService()

_READ_METHODS = {"GET", "HEAD", "OPTIONS"}
# Account and key management need a real login, so a leaked key can't mint
# more keys or change its owner's profile.
_LOGIN_ONLY_PREFIXES = ("/auth/", "/integrations/api-keys")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"}
    )


def _user_for_api_key(raw_key: str, request: Request) -> dict:
    """The user an API key acts for, limited to the key's scopes."""
    key = api_key_service.verify_key(raw_key)
    user = auth_service.get_user(key["user_id"]) if key else None
    if user is None or not user["is_active"]:
        raise _unauthorized("Invalid or revoked API key")
    if request.url.path.startswith(_LOGIN_ONLY_PREFIXES):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="API keys cannot manage accounts or keys")
    scopes = set(key["scopes"])
    if request.method not in _READ_METHODS and not scopes & {"write", "admin"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This API key is read-only")
    if "admin" not in scopes:
        # An admin's ordinary key must not carry admin rights.
        user = {**user, "role": "user"}
    return user


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    api_key: str | None = Depends(api_key_header),
) -> dict | None:
    """
    Resolve the current user from a Bearer access token or an API key.

    API keys are accepted in ``X-API-Key`` or as the Bearer credential.

    Returns None when ``settings.require_auth`` is False (auth disabled).
    Raises 401 when auth is required but the token is missing or invalid.
    """
    set_current_user(None)
    if not settings.require_auth:
        return None

    bearer = credentials.credentials if credentials else None
    if bearer and not bearer.startswith(API_KEY_PREFIX):
        user = auth_service.user_for_token(bearer, "access")
        if user is None:
            raise _unauthorized("Invalid or expired token")
    else:
        raw_key = bearer or api_key
        if raw_key is None:
            raise _unauthorized("Authentication required")
        user = _user_for_api_key(raw_key, request)
    # AI calls made while serving this request are recorded against this user.
    set_current_user(user["id"], request.headers)
    return user


async def require_auth(
    user: dict | None = Depends(get_current_user),
) -> dict:
    """Ensure a valid user is present. Raises 401 if user is None."""
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def require_admin(
    user: dict | None = Depends(get_current_user),
) -> dict | None:
    """Authorize admin-only endpoints (e.g. destructive settings operations).

    When ``settings.require_auth`` is enabled, requires an authenticated user
    with the ``admin`` role. When auth is disabled (local/dev), access is
    allowed — production must set ``REQUIRE_AUTH=true`` (which also enforces a
    real ``JWT_SECRET_KEY``; see config.settings), at which point these
    endpoints become admin-only.
    """
    if not settings.require_auth:
        return None
    if user is None or user.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required",
        )
    return user


def require_role(required_role: str):
    """Return a dependency that checks whether the user has the required role."""

    async def _check_role(user: dict = Depends(require_auth)) -> dict:
        user_role = user.get("role", "")
        if user_role == "admin" or user_role == required_role:
            return user
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role '{required_role}' is required",
        )

    return _check_role


@dataclass(frozen=True)
class Caller:
    """Who is making a request, for per-record ownership checks.

    With authentication disabled (local/dev mode) there is no identity:
    ``user_id`` is None and every record is accessible, matching that mode's
    single-trusted-user model. With authentication enabled, a record is
    accessible to its owner and to admins only; records without an owner
    (created before ownership existed, or while auth was off) are admin-only.
    """

    user_id: str | None = None
    username: str | None = None
    display_name: str | None = None
    is_admin: bool = False

    @property
    def unrestricted(self) -> bool:
        """True when this caller may access every record (auth off, or admin)."""
        return self.user_id is None or self.is_admin

    def owns(self, owner_id: str | None) -> bool:
        """True when the caller may read and change a record owned by ``owner_id``."""
        return self.unrestricted or (owner_id is not None and owner_id == self.user_id)


async def get_caller(user: dict | None = Depends(get_current_user)) -> Caller:
    """Dependency returning the :class:`Caller` for the current request."""
    if user is None:
        return Caller()
    return Caller(
        user_id=user["id"],
        username=user.get("username"),
        display_name=user.get("display_name") or user.get("username"),
        is_admin=user.get("role") == "admin",
    )
