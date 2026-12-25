#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Chooses the incident a session is about: who attacks, how they got in, and
which systems they go for next. Fixed at the start so the game master tells one
consistent story and the after-action report can compare play against the truth.
"""

from api.models import GameState, IncidentPlan, Organization, System

MAX_PATH_SYSTEMS = 4

_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
_EXPLOIT_RANK = {"easy": 0, "moderate": 1, "hard": 2}


def all_systems(organization: Organization) -> list[System]:
    """Every system in the organization, in department order."""
    return [system for dept in organization.departments for system in dept.systems]


def build_incident_plan(organization: Organization) -> IncidentPlan:
    """Pick the primary attacker, the weakest way in, and the route to valuable systems."""
    actor_id = organization.threat_actors[0].id if organization.threat_actors else None
    systems = all_systems(organization)
    if not systems:
        return IncidentPlan(threat_actor_id=actor_id)

    weaknesses = [(system, vuln) for system in systems for vuln in system.vulnerabilities]
    if weaknesses:
        entry, vuln = min(
            weaknesses,
            key=lambda pair: (_SEVERITY_RANK[pair[1].severity], _EXPLOIT_RANK[pair[1].exploitation_complexity]),
        )
        vuln_id = vuln.id
    else:
        entry, vuln_id = systems[-1], None

    others = sorted((s for s in systems if s.id != entry.id), key=lambda s: _SEVERITY_RANK[s.criticality])
    path = [entry.id, *(s.id for s in others[: MAX_PATH_SYSTEMS - 1])]
    return IncidentPlan(threat_actor_id=actor_id, entry_system_id=entry.id, entry_vulnerability_id=vuln_id, path=path)


def apply_initial_compromise(game_state: GameState) -> None:
    """Start with the attacker already on the entry system, unnoticed."""
    plan = game_state.incident_plan
    if plan is None or plan.entry_system_id is None:
        return
    compromise_system(game_state, plan.entry_system_id, "Initial access")


def compromise_system(game_state: GameState, system_id: str, note: str) -> None:
    """Mark a system as held by the primary attacker. The players are not told."""
    state = game_state.system_states[system_id]
    state.status = "compromised"
    state.health = max(0, state.health - 30)
    state.notes = note
    state.revealed = False
    plan = game_state.incident_plan
    threat = game_state.threat_states.get(plan.threat_actor_id) if plan and plan.threat_actor_id else None
    if threat and system_id not in threat.systems_compromised:
        threat.systems_compromised.append(system_id)


def next_target(game_state: GameState) -> str | None:
    """The next system on the attacker's route that is still untouched."""
    for system_id in game_state.incident_plan.path if game_state.incident_plan else []:
        state = game_state.system_states.get(system_id)
        if state and state.status == "online":
            return system_id
    return None


def attacker_is_active(game_state: GameState) -> bool:
    """Whether time-based attacker moves should still happen."""
    plan = game_state.incident_plan
    if plan and plan.threat_actor_id in game_state.threat_states:
        return game_state.threat_states[plan.threat_actor_id].status == "active"
    # Sessions without a plan (or without a named attacker) keep the plain timer behaviour.
    return not game_state.threat_states or any(t.status == "active" for t in game_state.threat_states.values())
