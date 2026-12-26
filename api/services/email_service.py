#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""Outgoing email for account messages (address confirmation, password reset, invites).

Two backends, picked by ``EMAIL_BACKEND``:

- ``console`` (default): the message is written to the log and not sent. Use it
  for development; the link in the log can be opened by hand.
- ``smtp``: the message is sent through ``SMTP_HOST``.

Tests replace the backend with :class:`MemoryOutbox` via :func:`set_outbox`.
"""

import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage

from api.utils.logger import setup_logger
from config.settings import settings

logger = setup_logger(__name__)


@dataclass
class OutgoingEmail:
    """One message ready to send."""

    to: str
    subject: str
    text: str


@dataclass
class MemoryOutbox:
    """Collects messages instead of sending them (tests)."""

    sent: list[OutgoingEmail] = field(default_factory=list)

    def send(self, message: OutgoingEmail) -> None:
        self.sent.append(message)


_outbox: MemoryOutbox | None = None


def set_outbox(outbox: MemoryOutbox | None) -> None:
    """Route every message to ``outbox`` instead of the configured backend (None restores it)."""
    global _outbox
    _outbox = outbox


def _send_smtp(message: OutgoingEmail) -> None:
    msg = EmailMessage()
    msg["From"] = settings.email_from
    msg["To"] = message.to
    msg["Subject"] = message.subject
    msg.set_content(message.text)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_starttls:
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(msg)


def send_email(to: str, subject: str, text: str) -> bool:
    """Send one message. Returns False (and logs) if sending failed, so callers never leak SMTP errors."""
    message = OutgoingEmail(to=to, subject=subject, text=text)
    if _outbox is not None:
        _outbox.send(message)
        return True
    if settings.email_backend == "smtp":
        if not settings.smtp_host:
            logger.error("EMAIL_BACKEND is smtp but SMTP_HOST is not set; message to %s not sent", to)
            return False
        try:
            _send_smtp(message)
            return True
        except (OSError, smtplib.SMTPException) as exc:
            logger.error("Could not send email to %s: %s", to, exc)
            return False
    logger.info("Email (console backend, not sent) to=%s subject=%r\n%s", to, subject, text)
    return True


def app_link(path: str, **params: str) -> str:
    """An absolute link into the web app, e.g. ``app_link("Login", reset_token=t)``."""
    from urllib.parse import urlencode

    base = settings.public_app_url.rstrip("/")
    query = f"?{urlencode(params)}" if params else ""
    return f"{base}/{path.lstrip('/')}{query}"
