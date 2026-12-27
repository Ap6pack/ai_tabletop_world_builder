#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Turns a hand-written description of a real (or sanitized) environment into a
playable scenario, with no AI involved.

People describe their own systems far more loosely than the generator does, so
anything the game can live without gets a sensible default: missing ids are
made from names, and descriptions, criticality and the like are filled in. What
the game cannot do without (at least one system and one threat actor) is
reported back in plain words.
"""

import re
from typing import Any

from pydantic import ValidationError

from api.models import Organization

MAX_DEPARTMENTS = 25
MAX_SYSTEMS = 250
MAX_VULNERABILITIES_PER_SYSTEM = 50
MAX_THREAT_ACTORS = 10

# Keys a client may not set: the server owns where a scenario is stored.
_SERVER_METADATA = ("filename", "owner_id", "source")


class EnvironmentImportError(ValueError):
    """The description can't be turned into a playable scenario."""


def _slug(text: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return slug[:40] or fallback


class _Ids:
    """Hands out unique ids, keeping any the author gave."""

    def __init__(self) -> None:
        self.seen: set[str] = set()

    def claim(self, given: Any, name: Any, prefix: str, where: str) -> str:
        if given:
            ident = str(given)
            if ident in self.seen:
                raise EnvironmentImportError(f"The id '{ident}' is used twice ({where}). Each id must be unique.")
        else:
            base = f"{prefix}-{_slug(name, str(len(self.seen) + 1))}"
            ident, n = base, 2
            while ident in self.seen:
                ident, n = f"{base}-{n}", n + 1
        self.seen.add(ident)
        return ident


def _list(value: Any, where: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise EnvironmentImportError(f"{where} must be a list.")
    return value


def _dict(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise EnvironmentImportError(f"{where} must be an object with named fields.")
    return dict(value)


def _name(item: dict, where: str) -> str:
    name = str(item.get("name") or "").strip()
    if not name:
        raise EnvironmentImportError(f"{where} needs a name.")
    return name


def normalize_environment(data: Any) -> Organization:
    """Fill in what a person may leave out, check the rest, and return a scenario."""
    org = _dict(data, "The environment")
    ids = _Ids()

    org["name"] = _name(org, "The organization")
    org["id"] = ids.claim(org.get("id"), org["name"], "org", "organization")
    org.setdefault("description", "")
    org.setdefault("industry", "Other")
    org.setdefault("size", "medium")
    org.setdefault("security_posture", "developing")

    departments = _list(org.get("departments"), "departments")
    if len(departments) > MAX_DEPARTMENTS:
        raise EnvironmentImportError(f"At most {MAX_DEPARTMENTS} departments are allowed.")
    system_count = 0
    for d_index, raw_dept in enumerate(departments):
        where = f"department {d_index + 1}"
        dept = _dict(raw_dept, where)
        dept["name"] = _name(dept, where)
        dept["id"] = ids.claim(dept.get("id"), dept["name"], "dept", where)
        dept.setdefault("description", "")
        dept.setdefault("business_function", dept["name"])
        dept.setdefault("data_classification", "internal")
        systems = _list(dept.get("systems"), f"systems in {dept['name']}")
        for s_index, raw_system in enumerate(systems):
            where = f"system {s_index + 1} in {dept['name']}"
            system = _dict(raw_system, where)
            system["name"] = _name(system, where)
            system["id"] = ids.claim(system.get("id"), system["name"], "sys", where)
            system.setdefault("description", "")
            system.setdefault("type", "server")
            system.setdefault("criticality", "medium")
            vulns = _list(system.get("vulnerabilities"), f"vulnerabilities on {system['name']}")
            if len(vulns) > MAX_VULNERABILITIES_PER_SYSTEM:
                raise EnvironmentImportError(
                    f"{system['name']} has more than {MAX_VULNERABILITIES_PER_SYSTEM} vulnerabilities."
                )
            for v_index, raw_vuln in enumerate(vulns):
                where = f"vulnerability {v_index + 1} on {system['name']}"
                vuln = _dict(raw_vuln, where)
                vuln["name"] = _name(vuln, where)
                vuln["id"] = ids.claim(vuln.get("id"), vuln["name"], "vuln", where)
                vuln.setdefault("description", "")
                vuln.setdefault("severity", "medium")
                vuln.setdefault("exploitation_complexity", "moderate")
                vuln.setdefault("remediation", "")
                vuln.setdefault("affected_systems", [system["id"]])
                vulns[v_index] = vuln
            system["vulnerabilities"] = vulns
            systems[s_index] = system
        system_count += len(systems)
        dept["systems"] = systems
        departments[d_index] = dept
    if system_count == 0:
        raise EnvironmentImportError("Add at least one system to a department, so the attacker has somewhere to start.")
    if system_count > MAX_SYSTEMS:
        raise EnvironmentImportError(f"At most {MAX_SYSTEMS} systems are allowed.")
    org["departments"] = departments

    actors = _list(org.get("threat_actors"), "threat_actors")
    if not actors:
        raise EnvironmentImportError("Add at least one threat actor, so the game knows who is attacking.")
    if len(actors) > MAX_THREAT_ACTORS:
        raise EnvironmentImportError(f"At most {MAX_THREAT_ACTORS} threat actors are allowed.")
    for a_index, raw_actor in enumerate(actors):
        where = f"threat actor {a_index + 1}"
        actor = _dict(raw_actor, where)
        actor["name"] = _name(actor, where)
        actor["id"] = ids.claim(actor.get("id"), actor["name"], "ta", where)
        actor.setdefault("description", "")
        actor.setdefault("motivation", "")
        actor.setdefault("sophistication", "organized-crime")
        actors[a_index] = actor
    org["threat_actors"] = actors

    metadata = _dict(org.get("metadata") or {}, "metadata")
    for key in _SERVER_METADATA:
        metadata.pop(key, None)
    org["metadata"] = metadata

    try:
        return Organization.model_validate(org)
    except ValidationError as e:
        raise EnvironmentImportError(_explain(e)) from None


def _explain(error: ValidationError) -> str:
    """The first few problems, in words a person can act on."""
    lines = []
    for problem in error.errors()[:5]:
        where = ".".join(str(part) for part in problem["loc"])
        lines.append(f"{where}: {problem['msg']}")
    more = error.error_count() - len(lines)
    if more > 0:
        lines.append(f"and {more} more")
    return "Some fields aren't valid. " + "; ".join(lines)
