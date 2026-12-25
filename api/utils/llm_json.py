#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""Getting valid JSON out of a language model."""

import json
from collections.abc import Callable
from typing import Any, TypeVar

from api.utils.logger import setup_logger

logger = setup_logger(__name__)

T = TypeVar("T")

DEFAULT_ATTEMPTS = 3


class ModelOutputError(ValueError):
    """The model kept giving unusable replies. Safe to show; holds no model output."""


def require_items(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The non-empty list under ``key``, or a ValueError so the caller asks again."""
    items = data.get(key)
    if not isinstance(items, list) or not items:
        raise ValueError(f"no {key} in reply")
    return items


def extract_json(text: str) -> Any | None:
    """The first JSON object in ``text``, ignoring code fences and surrounding prose."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    if start < 0:
        return None
    try:
        return decoder.raw_decode(text, start)[0]
    except json.JSONDecodeError:
        return None


async def complete_json(
    provider: Any,
    *,
    prompt: str,
    system_message: str,
    temperature: float,
    max_tokens: int,
    what: str,
    build: Callable[[dict[str, Any]], T],
    attempts: int = DEFAULT_ATTEMPTS,
) -> T:
    """Ask for JSON and build a result from it, asking again if the reply is unusable.

    ``build`` turns the parsed object into the result and may raise to reject
    it (missing fields, invalid values). Provider errors are not retried here;
    the SDKs already do that.

    Raises:
        ModelOutputError: If no attempt gave a usable reply. The model's output goes
            to the log only, never into the message.
    """
    for attempt in range(1, attempts + 1):
        result = await provider.complete(
            prompt=prompt, system_message=system_message, temperature=temperature, max_tokens=max_tokens
        )
        content = result["content"] or ""
        data = extract_json(content)
        if isinstance(data, dict):
            try:
                return build(data)
            except (ValueError, TypeError, AttributeError, KeyError) as exc:
                problem = f"{type(exc).__name__}: {exc}"
        else:
            problem = "not valid JSON"
        logger.warning("Unusable %s reply (attempt %d of %d): %s", what, attempt, attempts, problem)
        logger.debug("Rejected %s reply: %s", what, content)
    raise ModelOutputError(f"Failed to parse {what} data after {attempts} attempts. Please try again.")
