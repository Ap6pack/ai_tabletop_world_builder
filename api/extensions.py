#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""Extension points for add-on packages.

An extension is a Python module named in the ``EXTENSIONS`` setting
(comma-separated). At start-up each one's ``register(app, registry)`` is
called once. It can add routers to ``app`` and register hooks here:

- ``branding`` hooks return a :class:`Branding` for a finished game's PDF
  report, or None to leave it to the next hook (the default is unbranded).
- ``usage_limits`` hooks return :class:`UsageLimits` for a user, or None to use
  the limits from settings.
- ``usage_accounts`` hooks name the shared account (e.g. a customer) that pays for
  an AI call, with its monthly limit, or return None if nobody else does.
- ``game_started`` and ``exercise_created`` listeners are told about each new
  game or exercise, with the request headers that created it.

Only modules named in settings are loaded; nothing is discovered automatically.
"""

import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from api.utils.logger import setup_logger
from config.settings import settings

logger = setup_logger(__name__)


@dataclass(frozen=True)
class Branding:
    """How a report is labelled for the organization that ran the exercise."""

    organization_name: str = ""
    # RGB, used for the title, headings and rules.
    primary_color: tuple[int, int, int] | None = None
    # PNG image bytes, drawn at the top of the first page.
    logo_png: bytes | None = None
    footer_text: str = ""


@dataclass(frozen=True)
class UsageLimits:
    """AI token limits; 0 means no limit."""

    per_game: int = 0
    per_exercise: int = 0
    per_user_month: int = 0


@dataclass(frozen=True)
class UsageRequest:
    """AI work about to be done or just done: who asked, what for, and with which request headers."""

    user_id: str | None
    subject_type: str | None = None
    # None while a new game or scenario is still being created.
    subject_id: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class UsageAccount:
    """A shared account that AI tokens are charged to."""

    account_id: str
    # Tokens everyone charged to this account may use per calendar month; 0 means no limit.
    per_month: int = 0
    # Limits for work charged to this account, instead of the user's own.
    limits: UsageLimits | None = None


@dataclass(frozen=True)
class CreatedEvent:
    """A game or exercise that was just created."""

    user_id: str | None
    record_id: str
    headers: Mapping[str, str]


@dataclass
class ExtensionRegistry:
    """Hooks registered by extensions."""

    branding: list[Callable[[str | None, dict[str, Any]], Branding | None]] = field(default_factory=list)
    usage_limits: list[Callable[[str | None], UsageLimits | None]] = field(default_factory=list)
    usage_accounts: list[Callable[[UsageRequest], UsageAccount | None]] = field(default_factory=list)
    game_started: list[Callable[[CreatedEvent], None]] = field(default_factory=list)
    exercise_created: list[Callable[[CreatedEvent], None]] = field(default_factory=list)
    loaded: list[str] = field(default_factory=list)

    def branding_for(self, user_id: str | None, game_state: dict[str, Any]) -> Branding | None:
        """The first branding a hook returns for this game, or None."""
        for hook in self.branding:
            result = hook(user_id, game_state)
            if result is not None:
                return result
        return None

    def usage_limits_for(self, user_id: str | None) -> UsageLimits:
        """The first limits a hook returns for this user, else the limits from settings."""
        for hook in self.usage_limits:
            result = hook(user_id)
            if result is not None:
                return result
        return UsageLimits(
            per_game=settings.max_tokens_per_game,
            per_exercise=settings.max_tokens_per_exercise,
            per_user_month=settings.max_tokens_per_user_month,
        )

    def usage_account_for(self, request: UsageRequest) -> UsageAccount | None:
        """The first account a hook returns for this work, or None."""
        for hook in self.usage_accounts:
            result = hook(request)
            if result is not None:
                return result
        return None

    def _emit(self, listeners: list[Callable[[CreatedEvent], None]], event: CreatedEvent) -> None:
        for listener in listeners:
            try:
                listener(event)
            except Exception:  # an add-on must not break the game it was told about
                logger.exception("Extension listener %r failed", listener)

    def emit_game_started(self, event: CreatedEvent) -> None:
        self._emit(self.game_started, event)

    def emit_exercise_created(self, event: CreatedEvent) -> None:
        self._emit(self.exercise_created, event)

    def clear(self) -> None:
        """Remove every hook (tests)."""
        self.branding.clear()
        self.usage_limits.clear()
        self.usage_accounts.clear()
        self.game_started.clear()
        self.exercise_created.clear()
        self.loaded.clear()


registry = ExtensionRegistry()


def configured_extensions() -> list[str]:
    """Module paths named in the EXTENSIONS setting."""
    return [name.strip() for name in settings.extensions.split(",") if name.strip()]


def load_extensions(app: Any) -> list[str]:
    """Import each configured extension and call its ``register(app, registry)``.

    A missing or broken extension stops start-up rather than running without it.
    """
    for name in configured_extensions():
        if name in registry.loaded:
            continue
        module = importlib.import_module(name)
        register = getattr(module, "register", None)
        if not callable(register):
            raise RuntimeError(f"Extension {name!r} has no register(app, registry) function")
        register(app, registry)
        registry.loaded.append(name)
        logger.info("Loaded extension %s", name)
    return list(registry.loaded)
