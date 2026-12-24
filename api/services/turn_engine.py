#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Applies one player action to the game world.

The game master (an LLM) proposes what an action achieved; this module decides
what that is allowed to change. It only accepts IDs that exist, limits how much
one turn can do, and runs the parts that must not depend on the model: the
clock, resources, costs, objective points and time-based attacker moves.
"""

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from api.models import ActionCost, ActionRecord, GameState, IncidentEvent, TranscriptTurn
from api.services.business_impact_service import BusinessImpactService
from api.services.decision_analyzer import DecisionAnalyzer
from api.services.incident_plan import all_systems, attacker_is_active, compromise_system
from api.services.resource_manager import ResourceManager
from api.services.time_pressure_service import TimePressureService

DEFAULT_ACTION_MINUTES = 5
MAX_NEW_COMPROMISES = 1
MAX_OBJECTIVES_PER_TURN = 2
MAX_RECORDS_EXPOSED = 10_000

_STATUS_WORDS = {
    "online": "back online",
    "offline": "offline or isolated",
    "compromised": "compromised",
    "recovering": "being restored",
    "patched": "patched and secured",
}


@dataclass
class Turn:
    """Everything known about an action before it is applied."""

    action: str
    result: dict[str, Any]  # Parsed game master response
    cost: ActionCost | None = None
    team_id: str | None = None
    team_name: str | None = None


@dataclass
class TurnOutcome:
    """What applying a turn did, for the reply to the player."""

    new_events: list[IncidentEvent] = field(default_factory=list)
    resource_messages: list[str] = field(default_factory=list)
    objective_messages: list[str] = field(default_factory=list)
    timer_messages: list[str] = field(default_factory=list)
    escalation_messages: list[str] = field(default_factory=list)
    score_change: int = 0

    def narrative_suffix(self) -> str:
        sections = [
            ("🎯 Objectives", self.objective_messages),
            ("💰 Resources", self.resource_messages),
            ("⏰ Time Updates", self.timer_messages),
            ("⚠️ Escalations", self.escalation_messages),
        ]
        # Two trailing spaces: a Markdown line break.
        return "".join(f"\n\n**{title}:**  \n" + "  \n".join(lines) for title, lines in sections if lines)


class TurnEngine:
    """Applies turns to a GameState in place."""

    def __init__(self):
        self.business_impact = BusinessImpactService()
        self.resources = ResourceManager()
        self.time_pressure = TimePressureService()
        self.analyzer = DecisionAnalyzer()

    def apply(self, game_state: GameState, turn: Turn) -> TurnOutcome:
        """Apply a turn. Call inside a session lock; does no I/O."""
        outcome = TurnOutcome()
        result = turn.result
        started = game_state.time_elapsed
        minutes = result.get("minutes") or DEFAULT_ACTION_MINUTES
        minutes += self._spend(game_state, turn.cost, outcome)

        record = ActionRecord(
            action=turn.action,
            timestamp=datetime.now(UTC),
            minute=started,
            team_id=turn.team_id,
            team_name=turn.team_name,
            valid=result.get("action_valid", True),
            category=result.get("category") or self.analyzer.categorize_action(turn.action),
            quality=result.get("quality"),
            assessment=result.get("assessment", ""),
            better_alternative=result.get("better_alternative"),
        )

        label = f"[{turn.team_name}] " if turn.team_name else ""
        self._event(game_state, "action", f"Player action: {label}{turn.action}", "info", "player")
        for event in result.get("new_events", []):
            game_state.incident_timeline.append(event)
            outcome.new_events.append(event)

        self._apply_discoveries(game_state, result, record)
        self._apply_system_changes(game_state, result, record, outcome)
        self._apply_threat_changes(game_state, result, record, outcome)
        self._apply_inventory(game_state, result.get("inventory_changes", {}))

        record.points = result.get("score_change", {}).get("points", 0)
        record.points += self._complete_objectives(game_state, result, record, outcome)
        game_state.score += record.points
        outcome.score_change = record.points

        self._apply_data_exposure(game_state, result, record)
        self._advance_clock(game_state, minutes, outcome)
        record.duration_minutes = minutes
        game_state.action_records.append(record)
        self._remember(game_state, turn, started, outcome)
        return outcome

    # ------------------------------------------------------------------
    # Resources and time
    # ------------------------------------------------------------------

    def staffing_delay(self, game_state: GameState, cost: ActionCost) -> int:
        """Minutes to wait until the team has enough action points."""
        pool = game_state.resource_pool
        deficit = cost.points - pool.action_points
        return math.ceil(deficit / pool.points_per_minute) if deficit > 0 else 0

    def blocked_reason(self, game_state: GameState, cost: ActionCost) -> str | None:
        """Why the action cannot happen at all (budget or staff), if so.

        Running out of action points only delays an action. Blocking it could
        leave a team with no way to pass the time and recover.
        """
        pool = game_state.resource_pool
        rested = pool.model_copy(update={"action_points": max(pool.action_points, cost.points)})
        allowed, reason = self.resources.can_afford_action(rested, cost)
        return None if allowed else reason

    def _spend(self, game_state: GameState, cost: ActionCost | None, outcome: TurnOutcome) -> int:
        pool = game_state.resource_pool
        if pool is None or cost is None:
            return 0
        delay = self.staffing_delay(game_state, cost)
        if delay:
            outcome.resource_messages.append(f"⏳ The team was stretched: this waited {delay} minutes")
        pool.action_points = max(0, pool.action_points - cost.points)
        pool.budget_remaining = max(0.0, pool.budget_remaining - cost.budget)
        budget = f", ${cost.budget:,.0f}" if cost.budget else ""
        outcome.resource_messages.append(f"Spent {cost.points} AP{budget}")
        # Points earned while waiting were used up by this action, so only the
        # time spent acting regenerates more (see _advance_clock).
        pool.regeneration_carry -= delay * pool.points_per_minute
        return delay

    def _advance_clock(self, game_state: GameState, minutes: int, outcome: TurnOutcome) -> None:
        game_state.time_elapsed += minutes

        pool = game_state.resource_pool
        if pool is not None:
            pool.regeneration_carry = max(0.0, pool.regeneration_carry + minutes * pool.points_per_minute)
            whole = int(pool.regeneration_carry)
            pool.regeneration_carry -= whole
            pool.action_points = min(pool.max_action_points, pool.action_points + whole)

        for system in all_systems(game_state.organization):
            state = game_state.system_states.get(system.id)
            if state and state.status == "offline":
                self.business_impact.update_impact(
                    game_state, game_state.organization, "downtime", system_id=system.id, hours=minutes / 60
                )

        _, outcome.timer_messages = self.time_pressure.update_timers(game_state, game_state.time_elapsed)
        _, outcome.escalation_messages = self.time_pressure.check_escalation_rules(game_state, game_state.time_elapsed)
        for message in outcome.escalation_messages:
            outcome.new_events.append(
                self._event(game_state, "escalation", message.replace("**", ""), "high", "threat_actor")
            )

    # ------------------------------------------------------------------
    # World changes proposed by the game master
    # ------------------------------------------------------------------

    def _apply_discoveries(self, game_state: GameState, result: dict[str, Any], record: ActionRecord) -> None:
        for fact in result.get("discoveries", []):
            if fact and fact not in game_state.discoveries:
                game_state.discoveries.append(fact)
                record.discoveries.append(fact)
                self._event(game_state, "detection", f"Discovered: {fact}", "medium", "player")

        known = {v.id for system in all_systems(game_state.organization) for v in system.vulnerabilities}
        for vuln_id in result.get("revealed_vulnerabilities", []):
            if vuln_id in known and vuln_id not in game_state.revealed_vulnerabilities:
                game_state.revealed_vulnerabilities.append(vuln_id)

    def _apply_system_changes(
        self, game_state: GameState, result: dict[str, Any], record: ActionRecord, outcome: TurnOutcome
    ) -> None:
        names = {system.id: system.name for system in all_systems(game_state.organization)}
        compromises = 0
        for change in result.get("system_changes", []):
            state = game_state.system_states.get(change["id"])
            if state is None:
                continue
            old, new = state.status, change["status"]
            hidden = change["hidden"] and new == "compromised"
            if new == "compromised" and old != "compromised":
                if compromises >= MAX_NEW_COMPROMISES or not attacker_is_active(game_state):
                    continue
                compromises += 1
                compromise_system(game_state, change["id"], "Attacker moved here")
            elif new != old:
                state.status = new
                state.health = {"offline": state.health, "recovering": max(state.health, 60)}.get(new, 100)
                state.notes = None
                if new in ("patched", "online"):
                    for threat in game_state.threat_states.values():
                        if change["id"] in threat.systems_compromised:
                            threat.systems_compromised.remove(change["id"])
            state.last_update = datetime.now(UTC)

            newly_known = not state.revealed and new == "compromised" and not hidden
            if not hidden:
                state.revealed = True
            if new == old and not newly_known:
                continue
            text = f"{names.get(change['id'], change['id'])} is {_STATUS_WORDS[new]}"
            record.effects.append(text)
            severity = "high" if new == "compromised" else "info"
            event = self._event(game_state, "consequence", text, severity, "system", hidden=hidden)
            if not hidden:
                outcome.new_events.append(event)

    def _apply_threat_changes(
        self, game_state: GameState, result: dict[str, Any], record: ActionRecord, outcome: TurnOutcome
    ) -> None:
        names = {actor.id: actor.name for actor in game_state.organization.threat_actors}
        for change in result.get("threat_changes", []):
            state = game_state.threat_states.get(change["id"])
            if state is None:
                continue
            if change["identified"] and not state.revealed:
                state.revealed = True
                state.detection_level = max(state.detection_level, 80)
                record.effects.append(f"Identified the attacker as {names.get(change['id'], change['id'])}")
            new = change["status"]
            holds_ground = any(
                game_state.system_states[s].status == "compromised"
                for s in state.systems_compromised
                if s in game_state.system_states
            )
            if new == "eliminated" and holds_ground:
                new = "contained"  # Not gone while they still hold a system
            if not new or new == state.status:
                continue
            state.status = new
            state.last_update = datetime.now(UTC)
            shown = names.get(change["id"], change["id"]) if state.revealed else "The attacker"
            text = f"{shown} is now {new}"
            record.effects.append(text)
            outcome.new_events.append(self._event(game_state, "consequence", text, "info", "system"))

    @staticmethod
    def _apply_inventory(game_state: GameState, changes: dict[str, int]) -> None:
        for tool, delta in changes.items():
            count = game_state.inventory.tools.get(tool, 0) + delta
            if count > 0:
                game_state.inventory.tools[tool] = count
            else:
                game_state.inventory.tools.pop(tool, None)

    def _complete_objectives(
        self, game_state: GameState, result: dict[str, Any], record: ActionRecord, outcome: TurnOutcome
    ) -> int:
        points = 0
        by_id = {o.id: o for o in game_state.objectives if o.status in ("pending", "in-progress")}
        for done in result.get("objectives_completed", []):
            objective = by_id.pop(done["id"], None)
            if objective is None or len(record.objectives_completed) >= MAX_OBJECTIVES_PER_TURN:
                continue
            objective.status = "completed"
            objective.evidence = done["evidence"] or record.action
            points += objective.points
            record.objectives_completed.append(objective.id)
            self._event(game_state, "action", f"Objective completed: {objective.id}", "info", "system")
            outcome.objective_messages.append(f"✅ Objective completed (+{objective.points} points)")
            game_state.timers = [t for t in game_state.timers if t.related_objective_id != objective.id]
        return points

    def _apply_data_exposure(self, game_state: GameState, result: dict[str, Any], record: ActionRecord) -> None:
        exposure = result.get("data_exposure")
        if not exposure or not attacker_is_active(game_state):
            return
        department = next(
            (d for d in game_state.organization.departments if any(s.id == exposure["system_id"] for s in d.systems)),
            None,
        )
        records = min(exposure["records"], MAX_RECORDS_EXPOSED)
        if department is None or records <= 0:
            return
        self.business_impact.update_impact(
            game_state,
            game_state.organization,
            "data_loss",
            records=records,
            department=department.name,
            severity="high",
        )
        record.effects.append(f"{records:,} records exposed from {department.name}")

    # ------------------------------------------------------------------
    # Memory
    # ------------------------------------------------------------------

    @staticmethod
    def _remember(game_state: GameState, turn: Turn, started: int, outcome: TurnOutcome) -> None:
        def add(speaker: str, text: str, minute: int) -> None:
            game_state.transcript.append(
                TranscriptTurn(
                    speaker=speaker, text=text, minute=minute, team_id=turn.team_id, team_name=turn.team_name
                )
            )

        add("player", turn.action, started)
        # Store what the player saw, so a resumed session reads the same.
        add("game_master", turn.result["narrative"] + outcome.narrative_suffix(), game_state.time_elapsed)

    @staticmethod
    def _event(
        game_state: GameState, event_type: str, text: str, severity: str, actor: str, hidden: bool = False
    ) -> IncidentEvent:
        event = IncidentEvent(
            timestamp=datetime.now(UTC),
            event_type=event_type,
            description=text,
            severity=severity,
            actor=actor,
            hidden=hidden,
        )
        game_state.incident_timeline.append(event)
        return event
