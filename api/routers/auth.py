#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Authentication API router for user registration, login, and profile management.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from api.middleware.auth import require_auth
from api.services.account_emails import send_password_reset_email, send_verification_email
from api.services.auth_service import AuthService, EmailNotVerifiedError
from api.services.usage_service import usage_summary
from api.utils.logger import setup_logger

logger = setup_logger(__name__)
router = APIRouter(prefix="/auth", tags=["authentication"])
auth_service = AuthService()


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------


class RegisterRequest(BaseModel):
    """Payload for user registration."""

    username: str = Field(..., min_length=3, description="Unique username")
    email: str = Field(..., description="Email address")
    password: str = Field(..., min_length=8, description="Password (min 8 chars)")
    display_name: str = Field("", description="Optional display name")


class LoginRequest(BaseModel):
    """Payload for user login."""

    username: str = Field(..., description="Username")
    password: str = Field(..., description="Password")


class TokenResponse(BaseModel):
    """JWT token pair returned after login or refresh."""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class UserResponse(BaseModel):
    """Public user profile."""

    id: str
    username: str
    email: str
    display_name: str
    role: str
    created_at: str
    email_verified: bool = False


class ChangePasswordRequest(BaseModel):
    """Payload for changing a password."""

    old_password: str = Field(..., description="Current password")
    new_password: str = Field(..., min_length=8, description="New password (min 8 chars)")


class RefreshRequest(BaseModel):
    """Payload for refreshing an access token."""

    refresh_token: str = Field(..., description="Valid refresh token")


class VerifyEmailRequest(BaseModel):
    """Payload for confirming an email address."""

    token: str = Field(..., description="Token from the confirmation link")


class PasswordResetRequest(BaseModel):
    """Payload for asking for a password reset email."""

    email: str = Field(..., description="The account's email address")


class PasswordResetConfirm(BaseModel):
    """Payload for setting a new password from a reset link."""

    token: str = Field(..., description="Token from the reset link")
    new_password: str = Field(..., min_length=8, description="New password (min 8 chars)")


class UpdateProfileRequest(BaseModel):
    """Payload for updating a user profile."""

    display_name: str | None = None
    email: str | None = None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _issue_tokens(user: dict) -> TokenResponse:
    return TokenResponse(
        access_token=auth_service.create_access_token(
            user_id=user["id"], username=user["username"], role=user.get("role", "user")
        ),
        refresh_token=auth_service.create_refresh_token(user_id=user["id"]),
    )


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(request: RegisterRequest) -> UserResponse:
    """Register a new user account."""
    try:
        user = auth_service.register(
            username=request.username,
            email=request.email,
            password=request.password,
            display_name=request.display_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    send_verification_email(auth_service, user)
    return UserResponse(**user)


@router.post("/login", response_model=TokenResponse)
async def login(request: LoginRequest) -> TokenResponse:
    """Authenticate and receive a JWT token pair."""
    try:
        user = auth_service.authenticate(request.username, request.password)
    except EmailNotVerifiedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return _issue_tokens(user)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(request: RefreshRequest) -> TokenResponse:
    """Exchange a valid refresh token for a new access token."""
    user = auth_service.user_for_token(request.refresh_token, "refresh")
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return _issue_tokens(user)


@router.get("/me", response_model=UserResponse)
async def get_profile(user: dict = Depends(require_auth)) -> UserResponse:
    """Return the current user's profile."""
    return UserResponse(**user)


@router.get("/me/usage")
async def get_usage(user: dict = Depends(require_auth)) -> dict:
    """The current user's AI token usage this month, and their limits."""
    return usage_summary(user["id"])


@router.put("/me", response_model=UserResponse)
async def update_profile(
    request: UpdateProfileRequest,
    user: dict = Depends(require_auth),
) -> UserResponse:
    """Update the current user's profile."""
    updates = {k: v for k, v in request.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields to update",
        )

    try:
        updated_user = auth_service.update_user(user["id"], updates)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if updated_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if updated_user["email"] != user["email"]:
        send_verification_email(auth_service, updated_user)

    return UserResponse(**updated_user)


@router.post("/change-password")
async def change_password(
    request: ChangePasswordRequest,
    user: dict = Depends(require_auth),
) -> dict:
    """Change the current user's password.

    Every existing session is signed out; the response carries a fresh token
    pair so the caller stays signed in.
    """
    try:
        success = auth_service.change_password(
            user_id=user["id"],
            old_password=request.old_password,
            new_password=request.new_password,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )

    return {"message": "Password changed successfully", **_issue_tokens(user).model_dump()}


@router.post("/verify-email", response_model=UserResponse)
async def verify_email(request: VerifyEmailRequest) -> UserResponse:
    """Confirm an email address with the token from the confirmation link."""
    try:
        user = auth_service.verify_email(request.token)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return UserResponse(**user)


@router.post("/verify-email/resend", status_code=status.HTTP_202_ACCEPTED)
async def resend_verification(user: dict = Depends(require_auth)) -> dict:
    """Send the signed-in user a new confirmation link."""
    if user.get("email_verified"):
        return {"message": "Your email address is already confirmed"}
    send_verification_email(auth_service, user)
    return {"message": "A new confirmation link is on its way"}


_RESET_REQUESTED = {"message": "If an account uses that address, a reset link is on its way"}


@router.post("/password-reset/request", status_code=status.HTTP_202_ACCEPTED)
async def request_password_reset(request: PasswordResetRequest) -> dict:
    """Email a password reset link.

    Always answers the same way, so the endpoint doesn't reveal which
    addresses have accounts.
    """
    found = auth_service.password_reset_token(request.email)
    if found is not None:
        user, token = found
        send_password_reset_email(user, token)
    return _RESET_REQUESTED


@router.post("/password-reset")
async def reset_password(request: PasswordResetConfirm) -> dict:
    """Set a new password with the token from the reset link. Signs out every existing session."""
    try:
        auth_service.reset_password(request.token, request.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"message": "Your password has been changed. Sign in with the new password."}
