#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Authentication service for user management with Argon2id password hashing
and JWT token generation/verification. Backed by the application database.
"""

import re
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from api.db import UserRow, init_db, session_scope
from api.utils.logger import setup_logger
from config.settings import settings

logger = setup_logger(__name__)


# Deliberately simple: a real address is proven by a confirmation email, not a regex.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")
MAX_EMAIL_CHARS = 320


def _normalize_email(email: str) -> str:
    """Lower-case and validate an email address (raises ValueError)."""
    email = (email or "").strip().lower()
    if len(email) > MAX_EMAIL_CHARS or not _EMAIL_RE.match(email):
        raise ValueError("A valid email address is required")
    return email


class EmailNotVerifiedError(Exception):
    """The password was right, but the account's email address is not confirmed yet."""


def _safe(user: dict) -> dict:
    """Return a user dict without the password hash."""
    return {k: v for k, v in user.items() if k != "hashed_password"}


class AuthService:
    """Handles user authentication, registration, and token management."""

    def __init__(self) -> None:
        """Initialize auth service with database-backed user storage."""
        init_db()
        self.hasher = PasswordHasher()
        self.algorithm = settings.jwt_algorithm
        self.access_token_expire_minutes = settings.jwt_access_token_expire_minutes
        self.refresh_token_expire_days = settings.jwt_refresh_token_expire_days

    @property
    def secret_key(self) -> str:
        """Signing key, read from settings on each use so every instance shares it."""
        return settings.jwt_secret_key

    def register(
        self,
        username: str,
        email: str,
        password: str,
        display_name: str = "",
    ) -> dict:
        """
        Register a new user.

        Args:
            username: Unique username.
            email: User email address.
            password: Plain-text password to hash.
            display_name: Optional display name.

        Returns:
            User dict without hashed_password.

        Raises:
            ValueError: If validation fails or username/email already exists.
        """
        if not username or len(username) < 3:
            raise ValueError("Username must be at least 3 characters")
        if not re.match(r"^[a-zA-Z0-9_-]+$", username):
            raise ValueError("Username may only contain letters, numbers, hyphens, and underscores")
        email = _normalize_email(email)
        if not password or len(password) < 8:
            raise ValueError("Password must be at least 8 characters")

        user_id = str(uuid.uuid4())
        row = UserRow(
            id=user_id,
            username=username,
            email=email,
            display_name=display_name or username,
            hashed_password=self._hash_password(password),
            created_at=datetime.now(UTC).isoformat(),
            role="user",
            is_active=True,
        )

        try:
            with session_scope() as db:
                if db.scalar(select(UserRow).where(UserRow.username == username)) is not None:
                    raise ValueError(f"Username '{username}' is already taken")
                if db.scalar(select(UserRow).where(func.lower(UserRow.email) == email)) is not None:
                    raise ValueError(f"Email '{email}' is already registered")
                db.add(row)
                db.flush()
                result = _safe(row.to_dict())
        except IntegrityError:
            # Lost a race with another registration for the same name or email.
            raise ValueError("Username or email is already registered") from None

        logger.info("Registered new user: %s (id=%s)", username, user_id)
        return result

    def authenticate(self, username: str, password: str) -> dict | None:
        """
        Authenticate a user by username and password.

        Args:
            username: The username to look up.
            password: The plain-text password to verify.

        Returns:
            User dict without hashed_password, or None if authentication fails.
        """
        with session_scope() as db:
            row = db.scalar(select(UserRow).where(UserRow.username == username))
            if row is None:
                return None

            if not self._verify_password(password, row.hashed_password):
                logger.warning("Failed login attempt for user: %s", username)
                return None

            if not row.is_active:
                logger.warning("Login attempt for inactive user: %s", username)
                return None

            if settings.require_email_verification and not row.email_verified:
                raise EmailNotVerifiedError("Confirm your email address before signing in")

            result = _safe(row.to_dict())

        logger.info("User authenticated: %s", username)
        return result

    def create_access_token(self, user_id: str, username: str, role: str = "user") -> str:
        """
        Create a JWT access token.

        Args:
            user_id: The user's unique ID.
            username: The user's username.
            role: The user's role.

        Returns:
            Encoded JWT string.
        """
        now = datetime.now(UTC)
        payload = {
            "sub": user_id,
            "type": "access",
            "ver": self._token_version(user_id),
            "username": username,
            "role": role,
            "iat": now,
            "exp": now + timedelta(minutes=self.access_token_expire_minutes),
        }
        return jwt.encode(payload, self.secret_key, algorithm=self.algorithm)

    def create_refresh_token(self, user_id: str) -> str:
        """
        Create a JWT refresh token.

        Args:
            user_id: The user's unique ID.

        Returns:
            Encoded JWT string.
        """
        now = datetime.now(UTC)
        payload = {
            "sub": user_id,
            "type": "refresh",
            "ver": self._token_version(user_id),
            "iat": now,
            "exp": now + timedelta(days=self.refresh_token_expire_days),
        }
        return jwt.encode(payload, self.secret_key, algorithm=self.algorithm)

    def verify_token(self, token: str) -> dict | None:
        """
        Decode and verify a JWT token.

        Args:
            token: The JWT string to verify.

        Returns:
            Decoded payload dict, or None if invalid/expired.
        """
        try:
            payload = jwt.decode(token, self.secret_key, algorithms=[self.algorithm])
            return payload
        except jwt.PyJWTError as exc:
            logger.debug("Token verification failed: %s", exc)
            return None

    def _token_version(self, user_id: str) -> int:
        with session_scope() as db:
            return db.scalar(select(UserRow.token_version).where(UserRow.id == user_id)) or 0

    def user_for_token(self, token: str, token_type: str) -> dict | None:
        """
        The active user a token currently signs in, or None.

        Rejects tokens of the wrong type (a refresh token is not an access
        token), tokens issued before the user's last password change, and
        tokens of deleted or deactivated users.
        """
        payload = self.verify_token(token)
        if payload is None or payload.get("type") != token_type:
            return None
        user = self.get_user(payload.get("sub", ""))
        if user is None or not user["is_active"] or payload.get("ver") != user["token_version"]:
            return None
        return user

    def get_user(self, user_id: str) -> dict | None:
        """
        Load a user by ID, excluding the hashed password.

        Args:
            user_id: The user's unique ID.

        Returns:
            User dict without hashed_password, or None if not found.
        """
        with session_scope() as db:
            row = db.get(UserRow, user_id)
            if row is None:
                return None
            return _safe(row.to_dict())

    def get_user_by_username(self, username: str) -> dict | None:
        """
        Search for a user by username.

        Args:
            username: The username to search for.

        Returns:
            User dict without hashed_password, or None if not found.
        """
        with session_scope() as db:
            row = db.scalar(select(UserRow).where(UserRow.username == username))
            if row is None:
                return None
            return _safe(row.to_dict())

    def update_user(self, user_id: str, updates: dict) -> dict | None:
        """
        Update user fields (password changes are not allowed via this method).

        Args:
            user_id: The user's unique ID.
            updates: Dictionary of fields to update.

        Returns:
            Updated user dict without hashed_password, or None if not found.

        Raises:
            ValueError: If the new email is invalid or already in use.
        """
        protected_fields = {"id", "hashed_password", "created_at", "token_version", "email_verified"}
        updates = dict(updates)
        if "email" in updates:
            updates["email"] = _normalize_email(updates["email"])
        try:
            with session_scope() as db:
                row = db.get(UserRow, user_id)
                if row is None:
                    return None
                if "email" in updates and db.scalar(
                    select(UserRow.id).where(func.lower(UserRow.email) == updates["email"], UserRow.id != user_id)
                ):
                    raise ValueError("That email address is already in use")
                if "email" in updates and updates["email"] != row.email:
                    row.email_verified = False  # the new address has to be confirmed again
                for key, value in updates.items():
                    if key not in protected_fields and hasattr(row, key):
                        setattr(row, key, value)
                db.flush()
                result = _safe(row.to_dict())
        except IntegrityError:
            raise ValueError("That username or email address is already in use") from None
        logger.info("Updated user: %s", user_id)
        return result

    def change_password(self, user_id: str, old_password: str, new_password: str) -> bool:
        """
        Change a user's password after verifying the old one.

        Args:
            user_id: The user's unique ID.
            old_password: Current plain-text password.
            new_password: New plain-text password.

        Returns:
            True if the password was changed, False otherwise.
        """
        with session_scope() as db:
            row = db.get(UserRow, user_id)
            if row is None:
                return False

            if not self._verify_password(old_password, row.hashed_password):
                logger.warning("Password change failed for user %s: incorrect old password", user_id)
                return False

            if len(new_password) < 8:
                raise ValueError("New password must be at least 8 characters")

            row.hashed_password = self._hash_password(new_password)
            row.token_version = (row.token_version or 0) + 1  # sign out every existing session

        logger.info("Password changed for user: %s", user_id)
        return True

    # ------------------------------------------------------------------
    # Email confirmation and password reset
    # ------------------------------------------------------------------

    def _purpose_token(self, payload: dict, lifetime: timedelta) -> str:
        now = datetime.now(UTC)
        return jwt.encode({**payload, "iat": now, "exp": now + lifetime}, self.secret_key, algorithm=self.algorithm)

    def email_verification_token(self, user_id: str) -> str:
        """A link token confirming the user's current email address.

        It names the address, so it stops working if the address changes.
        """
        user = self.get_user(user_id)
        if user is None:
            raise ValueError("User not found")
        return self._purpose_token(
            {"sub": user_id, "type": "verify_email", "email": user["email"]},
            timedelta(hours=settings.email_verification_expire_hours),
        )

    def verify_email(self, token: str) -> dict:
        """Mark the address in ``token`` as confirmed. Raises ValueError if the link is invalid."""
        payload = self.verify_token(token)
        if payload is None or payload.get("type") != "verify_email":
            raise ValueError("This confirmation link is invalid or has expired")
        with session_scope() as db:
            row = db.get(UserRow, payload.get("sub", ""))
            if row is None or not row.is_active or row.email != payload.get("email"):
                raise ValueError("This confirmation link is invalid or has expired")
            row.email_verified = True
            db.flush()
            result = _safe(row.to_dict())
        logger.info("Email confirmed for user %s", result["id"])
        return result

    def password_reset_token(self, email: str) -> tuple[dict, str] | None:
        """The active user with this email and a reset token for them, or None.

        The token carries the user's token version, which a password change
        bumps, so each token works once and dies after any password change.
        """
        try:
            email = _normalize_email(email)
        except ValueError:
            return None
        with session_scope() as db:
            row = db.scalar(select(UserRow).where(func.lower(UserRow.email) == email))
            if row is None or not row.is_active:
                return None
            user = _safe(row.to_dict())
        token = self._purpose_token(
            {"sub": user["id"], "type": "password_reset", "ver": user["token_version"]},
            timedelta(minutes=settings.password_reset_expire_minutes),
        )
        return user, token

    def reset_password(self, token: str, new_password: str) -> dict:
        """Set a new password from a reset token. Signs the user out everywhere.

        Raises ValueError if the token is invalid, used or expired, or the password is too short.
        """
        if not new_password or len(new_password) < 8:
            raise ValueError("New password must be at least 8 characters")
        payload = self.verify_token(token)
        if payload is None or payload.get("type") != "password_reset":
            raise ValueError("This reset link is invalid or has expired")
        with session_scope() as db:
            row = db.get(UserRow, payload.get("sub", ""))
            if row is None or not row.is_active or payload.get("ver") != (row.token_version or 0):
                raise ValueError("This reset link is invalid or has expired")
            row.hashed_password = self._hash_password(new_password)
            row.token_version = (row.token_version or 0) + 1
            # Following a link sent to the address proves the user controls it.
            row.email_verified = True
            db.flush()
            result = _safe(row.to_dict())
        logger.info("Password reset for user %s", result["id"])
        return result

    def list_users(self) -> list[dict]:
        """
        Return all users without passwords.

        Returns:
            List of user dicts with hashed_password excluded.
        """
        with session_scope() as db:
            rows = db.scalars(select(UserRow)).all()
            return [_safe(row.to_dict()) for row in rows]

    def _hash_password(self, password: str) -> str:
        """Hash a password using Argon2id."""
        return self.hasher.hash(password)

    def _verify_password(self, password: str, hashed: str) -> bool:
        """Verify a password against an Argon2id hash."""
        try:
            return self.hasher.verify(hashed, password)
        except VerifyMismatchError:
            return False
