#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
What players may see of a running session.

The stored GameState holds the whole truth: who attacked, how, and what they
hold. Sending that to a player's browser would give away the answers, so every
player-facing response goes through here. Once a session ends nothing is hidden.
"""

from api.models import GameState

UNKNOWN_ACTOR = "the attacker"
UNKNOWN_WEAKNESS = "the exploited weakness"


def player_view(game_state: GameState, team_id: str | None = None) -> GameState:
    """A copy of the state without anything the players have not discovered.

    Args:
        game_state: The full stored state (not modified)
        team_id: In exercises, the team viewing; other teams' conversations and findings are left out
    """
    view = game_state.model_copy(deep=True)
    if team_id is not None:
        view.transcript = [t for t in view.transcript if t.team_id in (None, team_id)]
        view.action_records = [r for r in view.action_records if r.team_id == team_id]
        view.discoveries = [d for r in view.action_records for d in r.discoveries]
    if view.status != "in-progress":
        return view

    known_actors = {tid for tid, state in view.threat_states.items() if state.revealed}
    known_vulns = set(view.revealed_vulnerabilities)
    org = view.organization

    secrets = {a.name: UNKNOWN_ACTOR for a in org.threat_actors if a.id not in known_actors}
    for dept in org.departments:
        for system in dept.systems:
            secrets.update({v.name: UNKNOWN_WEAKNESS for v in system.vulnerabilities if v.id not in known_vulns})
            system.vulnerabilities = [v for v in system.vulnerabilities if v.id in known_vulns]
    org.threat_actors = [a for a in org.threat_actors if a.id in known_actors]

    def scrub(text: str) -> str:
        # Longest first, so a name contained in another doesn't leave a fragment.
        for name in sorted(filter(None, secrets), key=len, reverse=True):
            text = text.replace(name, secrets[name])
        return text

    for state in view.system_states.values():
        if state.status == "compromised" and not state.revealed:
            state.status, state.health, state.notes, state.affected_services = "online", 100, None, []
    known_systems = {sid for sid, state in view.system_states.items() if state.revealed}
    view.threat_states = {tid: s for tid, s in view.threat_states.items() if tid in known_actors}
    for threat in view.threat_states.values():
        threat.systems_compromised = [s for s in threat.systems_compromised if s in known_systems]

    for objective in view.objectives:
        objective.description = scrub(objective.description)
        objective.success_criteria = scrub(objective.success_criteria)
        # Generated hints quote the attacker's techniques and the exact fix.
        objective.hints = []
        objective.related_threats = [t for t in objective.related_threats if t in known_actors]
        objective.related_systems = [s for s in objective.related_systems if s in known_systems]
    for timer in view.timers:
        timer.name, timer.description = scrub(timer.name), scrub(timer.description)
        timer.on_expiry_event = scrub(timer.on_expiry_event)
    for rule in view.escalation_rules:
        rule.target_id = None

    view.incident_timeline = [e for e in view.incident_timeline if not e.hidden]
    view.incident_plan = None
    view.active_campaigns = []
    # Judgements belong in the debrief; during play they would steer the players.
    view.action_records = []
    return view
