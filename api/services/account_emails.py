#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""The account emails: address confirmation and password reset."""

from api.services.auth_service import AuthService
from api.services.email_service import app_link, send_email
from config.settings import settings


def send_verification_email(auth_service: AuthService, user: dict) -> bool:
    """Email the user a link that confirms their address."""
    token = auth_service.email_verification_token(user["id"])
    link = app_link("Login", verify_token=token)
    hours = settings.email_verification_expire_hours
    text = (
        f"Hi {user.get('display_name') or user['username']},\n\n"
        "Please confirm your email address for the AI Tabletop World Builder by opening this link:\n\n"
        f"{link}\n\n"
        f"The link works for {hours} hours. If you didn't create an account, you can ignore this email.\n"
    )
    return send_email(user["email"], "Confirm your email address", text)


def send_password_reset_email(user: dict, token: str) -> bool:
    """Email the user a link that sets a new password."""
    link = app_link("Login", reset_token=token)
    minutes = settings.password_reset_expire_minutes
    text = (
        f"Hi {user.get('display_name') or user['username']},\n\n"
        "Someone asked to reset the password for your AI Tabletop World Builder account. "
        "To choose a new password, open this link:\n\n"
        f"{link}\n\n"
        f"The link works once, for {minutes} minutes. If you didn't ask for this, you can ignore this email; "
        "your password hasn't changed.\n"
    )
    return send_email(user["email"], "Reset your password", text)
