#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""AI token usage: recording every model call and enforcing limits.

Every provider call is recorded (see ``api/providers/base.py``) against the
user making the request and, when a router has named one, the game, exercise
or scenario being served. Limits are checked before AI work starts, so the
action that crosses a limit still completes and the overshoot is one action.
"""

import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select, update

from api.db import UsageRecordRow, session_scope
from api.extensions import UsageAccount, UsageRequest, registry
from api.utils.logger import setup_logger

logger = setup_logger(__name__)


@dataclass(frozen=True)
class UsageScope:
    """What the AI calls in the current request are for."""

    scope_id: str
    subject_type: str
    subject_id: str | None


_current_user: ContextVar[str | None] = ContextVar("usage_user", default=None)
_current_headers: ContextVar[Mapping[str, str]] = ContextVar("usage_headers", default={})  # noqa: B039 - never mutated
_current_scope: ContextVar[UsageScope | None] = ContextVar("usage_scope", default=None)


class UsageLimitExceeded(HTTPException):
    """Raised before AI work when a usage limit has been reached (HTTP 429)."""

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=detail)


def set_current_user(user_id: str | None, headers: Mapping[str, str] | None = None) -> None:
    """Attribute AI calls in this request to ``user_id`` (set by the auth dependency)."""
    _current_user.set(user_id)
    _current_headers.set(headers or {})


def _account(user_id: str | None, subject_type: str | None, subject_id: str | None) -> UsageAccount | None:
    return registry.usage_account_for(UsageRequest(user_id, subject_type, subject_id, _current_headers.get()))


@contextmanager
def usage_subject(subject_type: str, subject_id: str | None = None) -> Iterator[UsageScope]:
    """Attribute the AI calls made inside the block to a game, exercise or scenario."""
    scope = UsageScope(scope_id=uuid.uuid4().hex, subject_type=subject_type, subject_id=subject_id)
    token = _current_scope.set(scope)
    try:
        yield scope
    finally:
        _current_scope.reset(token)


def assign_subject(scope: UsageScope, subject_id: str) -> None:
    """Attribute calls already recorded in ``scope`` to ``subject_id`` (e.g. a game created in it)."""
    with session_scope() as db:
        db.execute(
            update(UsageRecordRow).where(UsageRecordRow.scope_id == scope.scope_id).values(subject_id=subject_id)
        )


def _tokens(usage: Any) -> tuple[int, int]:
    if not isinstance(usage, dict):
        return 0, 0

    def as_int(value: Any) -> int:
        try:
            return max(int(value or 0), 0)
        except (TypeError, ValueError):
            return 0

    return as_int(usage.get("prompt_tokens")), as_int(usage.get("completion_tokens"))


def record_call(provider: str, model: str, usage: Any) -> None:
    """Store one model call's token counts. Never raises: metering must not break a game."""
    input_tokens, output_tokens = _tokens(usage)
    scope = _current_scope.get()
    account = None
    try:
        account = _account(
            _current_user.get(), scope.subject_type if scope else None, scope.subject_id if scope else None
        )
    except Exception:
        logger.exception("Could not find the account to charge AI usage to")
    try:
        with session_scope() as db:
            db.add(
                UsageRecordRow(
                    created_at=datetime.now(UTC).replace(tzinfo=None),
                    user_id=_current_user.get(),
                    subject_type=scope.subject_type if scope else "other",
                    subject_id=scope.subject_id if scope else None,
                    scope_id=scope.scope_id if scope else uuid.uuid4().hex,
                    account_id=account.account_id if account else None,
                    provider=provider or "",
                    model=(model or "")[:128],
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
            )
    except Exception:
        logger.exception("Could not record AI usage for %s/%s", provider, model)


def _total(*conditions) -> int:
    with session_scope() as db:
        return int(
            db.scalar(
                select(func.coalesce(func.sum(UsageRecordRow.input_tokens + UsageRecordRow.output_tokens), 0)).where(
                    *conditions
                )
            )
            or 0
        )


def tokens_for(subject_type: str, subject_id: str) -> int:
    """Tokens used so far by one game, exercise or scenario."""
    return _total(UsageRecordRow.subject_type == subject_type, UsageRecordRow.subject_id == subject_id)


def _month_start() -> datetime:
    now = datetime.now(UTC).replace(tzinfo=None)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def tokens_this_month(user_id: str) -> int:
    """Tokens used by a user since the start of the calendar month (UTC)."""
    return _total(UsageRecordRow.user_id == user_id, UsageRecordRow.created_at >= _month_start())


def account_tokens_this_month(account_id: str) -> int:
    """Tokens charged to a shared account since the start of the calendar month (UTC)."""
    return _total(UsageRecordRow.account_id == account_id, UsageRecordRow.created_at >= _month_start())


def ensure_within_limits(user_id: str | None, subject_type: str | None = None, subject_id: str | None = None) -> None:
    """Raise :class:`UsageLimitExceeded` if the account's, user's or game's/exercise's limit is used up."""
    account = _account(user_id, subject_type, subject_id)
    if account and account.per_month and account_tokens_this_month(account.account_id) >= account.per_month:
        raise UsageLimitExceeded("Your organization has used this month's AI allowance. It resets on the 1st.")
    limits = account.limits if account and account.limits else registry.usage_limits_for(user_id)
    if user_id and limits.per_user_month and tokens_this_month(user_id) >= limits.per_user_month:
        raise UsageLimitExceeded("You've used this month's AI allowance. It resets on the 1st.")
    if subject_id and subject_type == "game" and limits.per_game and tokens_for("game", subject_id) >= limits.per_game:
        raise UsageLimitExceeded("This game has used its AI allowance. End it to get the report.")
    if (
        subject_id
        and subject_type == "exercise"
        and limits.per_exercise
        and tokens_for("exercise", subject_id) >= limits.per_exercise
    ):
        raise UsageLimitExceeded("This exercise has used its AI allowance. End it to get the report.")


def usage_summary(user_id: str) -> dict[str, Any]:
    """The user's usage this month and their limits."""
    limits = registry.usage_limits_for(user_id)
    with session_scope() as db:
        rows = db.execute(
            select(
                UsageRecordRow.subject_type,
                func.count(),
                func.coalesce(func.sum(UsageRecordRow.input_tokens), 0),
                func.coalesce(func.sum(UsageRecordRow.output_tokens), 0),
            )
            .where(UsageRecordRow.user_id == user_id, UsageRecordRow.created_at >= _month_start())
            .group_by(UsageRecordRow.subject_type)
        ).all()
    by_type = {
        kind: {"calls": int(calls), "input_tokens": int(inp), "output_tokens": int(out)}
        for kind, calls, inp, out in rows
    }
    return {
        "month_start": _month_start().isoformat() + "Z",
        "tokens_this_month": sum(v["input_tokens"] + v["output_tokens"] for v in by_type.values()),
        "by_type": by_type,
        "limits": {
            "per_game": limits.per_game,
            "per_exercise": limits.per_exercise,
            "per_user_month": limits.per_user_month,
        },
    }
