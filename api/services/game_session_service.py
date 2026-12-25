#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Game session service for managing war gaming sessions.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from api.db import GameSessionRow, init_db, lock_row, session_scope
from api.models import GameState, IncidentEvent, Inventory, Organization


def _event(event_type: str, description: str, severity: str, actor: str = "system") -> IncidentEvent:
    return IncidentEvent(
        timestamp=datetime.now(UTC), event_type=event_type, description=description, severity=severity, actor=actor
    )


class GameSessionService:
    """Manages war gaming sessions and game state."""

    def __init__(self):
        """Initialize the game session service."""
        init_db()

    def create_session(self, *args, **kwargs) -> GameState:
        """Create a session with :meth:`new_state` and store it."""
        game_state = self.new_state(*args, **kwargs)
        self.save_session(game_state)
        return game_state

    def new_state(
        self,
        organization: Organization,
        scenario_type: str,
        player_role: str,
        difficulty: str,
        owner_id: str | None = None,
    ) -> GameState:
        """
        Build the initial state of a new game session, without storing it.

        Args:
            organization: The organization/scenario to use
            scenario_type: Type of scenario (incident-response, threat-hunting, etc.)
            player_role: Role the player assumes
            difficulty: Difficulty level
            owner_id: User who owns the session (None when auth is disabled)

        Returns:
            Initial GameState
        """
        session_id = f"session_{uuid.uuid4().hex[:12]}"

        # Create initial inventory based on role
        inventory = self._create_initial_inventory(player_role)

        # Create initial game state
        game_state = GameState(
            session_id=session_id,
            organization=organization,
            current_scenario=scenario_type,
            player_role=player_role,
            inventory=inventory,
            incident_timeline=[],
            score=0,
            time_elapsed=0,
            objectives_completed=[],
            objectives_failed=[],
            status="in-progress",
            owner_id=owner_id,
            difficulty=difficulty,
        )

        return game_state

    def _create_initial_inventory(self, player_role: str) -> Inventory:
        """Create initial inventory based on player role."""

        # Base tools available to all roles
        base_tools = {"SIEM Access": 1, "Email": 1, "Documentation": 1}

        # Role-specific tools
        role_tools = {
            "soc-analyst": {"IDS/IPS": 1, "Log Analysis Tools": 1, "Threat Intelligence Feed": 1},
            "incident-responder": {
                "IDS/IPS": 1,
                "EDR Console": 1,
                "Forensics Toolkit": 1,
                "Network Analyzer": 1,
                "Incident Response Playbook": 1,
            },
            "security-engineer": {
                "Firewall Console": 1,
                "Vulnerability Scanner": 1,
                "Configuration Management": 1,
                "Network Diagram": 1,
                "EDR Console": 1,
            },
            "ciso": {
                "Executive Dashboard": 1,
                "Risk Management Tools": 1,
                "Incident Reports": 1,
                "Board Communications": 1,
            },
        }

        tools = {**base_tools, **role_tools.get(player_role, {})}

        # Role-based access levels
        access_mapping = {
            "soc-analyst": ["user", "siem"],
            "incident-responder": ["user", "admin", "siem"],
            "security-engineer": ["user", "admin", "network"],
            "ciso": ["user", "admin", "executive"],
            "mixed": ["user"],
        }

        return Inventory(tools=tools, access_levels=access_mapping.get(player_role, ["user"]), credentials=[])

    def get_session(self, session_id: str) -> GameState | None:
        """
        Load a game session.

        Args:
            session_id: Session ID

        Returns:
            GameState if found, None otherwise
        """
        with session_scope() as db:
            row = db.get(GameSessionRow, session_id)
            if row is None:
                return None
            return GameState(**row.data)

    def save_session(self, game_state: GameState) -> str:
        """
        Persist game session to the database (insert or update).

        Args:
            game_state: Current game state

        Returns:
            The session ID that was saved.
        """
        with session_scope() as db:
            row = db.get(GameSessionRow, game_state.session_id)
            if row is None:
                row = GameSessionRow(session_id=game_state.session_id)
                db.add(row)
            self._write_row(row, game_state)

        return game_state.session_id

    @staticmethod
    def _write_row(row: GameSessionRow, game_state: GameState) -> None:
        timeline = game_state.incident_timeline
        if timeline:
            row.created_at = timeline[0].timestamp.isoformat()
        row.owner_id = game_state.owner_id
        row.status = game_state.status
        row.player_role = game_state.player_role
        row.org_name = game_state.organization.name if game_state.organization else None
        row.score = game_state.score
        row.time_elapsed = game_state.time_elapsed
        row.data = game_state.model_dump(mode="json")

    def mutate(self, session_id: str, change: Callable[[GameState], None]) -> GameState | None:
        """
        Apply ``change`` to the stored session in one locked transaction.

        Every update goes through here, so simultaneous actions queue up
        instead of overwriting each other. Nothing is saved if ``change`` raises.

        Args:
            session_id: Session ID
            change: Function that edits the GameState in place (keep it quick: no LLM calls)

        Returns:
            Updated GameState or None if session not found
        """
        with session_scope() as db:
            row = lock_row(db, GameSessionRow, session_id)
            if row is None:
                return None
            game_state = GameState(**row.data)
            change(game_state)
            self._write_row(row, game_state)
        return game_state

    def update_session(self, session_id: str, updates: dict[str, Any]) -> GameState | None:
        """
        Update game session with new data.

        Args:
            session_id: Session ID
            updates: Dictionary of updates to apply

        Returns:
            Updated GameState or None if session not found
        """

        def change(game_state: GameState) -> None:
            for key, value in updates.items():
                if hasattr(game_state, key):
                    setattr(game_state, key, value)

        return self.mutate(session_id, change)

    def add_event(
        self,
        session_id: str,
        event_type: str,
        description: str,
        severity: str,
        actor: str = "system",
        minutes: int = 1,
    ) -> GameState | None:
        """
        Add an event to the incident timeline.

        Args:
            session_id: Session ID
            event_type: Type of event (detection, action, consequence, escalation)
            description: Event description
            severity: Event severity
            actor: Who caused the event (system, player, threat_actor)
            minutes: Game time the event takes

        Returns:
            Updated GameState or None if session not found
        """

        def change(game_state: GameState) -> None:
            game_state.incident_timeline.append(_event(event_type, description, severity, actor))
            game_state.time_elapsed += minutes

        return self.mutate(session_id, change)

    def update_inventory(
        self,
        session_id: str,
        tool_changes: dict[str, int] | None = None,
        access_changes: list | None = None,
        credential_changes: list | None = None,
    ) -> GameState | None:
        """
        Update player inventory.

        Args:
            session_id: Session ID
            tool_changes: Tools to add/remove (negative to remove)
            access_changes: Access levels to add
            credential_changes: Credentials to add

        Returns:
            Updated GameState or None if session not found
        """

        def change(game_state: GameState) -> None:
            inventory = game_state.inventory
            for tool, delta in (tool_changes or {}).items():
                new_value = inventory.tools.get(tool, 0) + delta
                if new_value > 0:
                    inventory.tools[tool] = new_value
                else:
                    inventory.tools.pop(tool, None)
            inventory.access_levels.extend(a for a in access_changes or [] if a not in inventory.access_levels)
            inventory.credentials.extend(c for c in credential_changes or [] if c not in inventory.credentials)

        return self.mutate(session_id, change)

    def update_score(self, session_id: str, points: int, reason: str) -> GameState | None:
        """
        Update player score.

        Args:
            session_id: Session ID
            points: Points to add (can be negative)
            reason: Reason for score change

        Returns:
            Updated GameState or None if session not found
        """

        def change(game_state: GameState) -> None:
            game_state.score += points
            if abs(points) >= 10:
                severity = "info" if points > 0 else "low"
                game_state.incident_timeline.append(
                    _event("action", f"Score change: {points:+d} points - {reason}", severity)
                )

        return self.mutate(session_id, change)

    def complete_objective(self, session_id: str, objective: str, success: bool = True) -> GameState | None:
        """
        Record that the player marked an objective as completed or failed.

        Self-reported results earn no points: only play judged by the game
        master does, otherwise the after-action report would prove nothing.

        Args:
            session_id: Session ID
            objective: Objective ID or description
            success: Whether objective was completed successfully

        Returns:
            Updated GameState or None if session not found
        """

        def change(game_state: GameState) -> None:
            for known in game_state.objectives:
                if objective in (known.id, known.description) and known.status in ("pending", "in-progress"):
                    known.status = "completed" if success else "failed"
                    known.self_reported = True
            results = game_state.objectives_completed if success else game_state.objectives_failed
            if objective not in results:
                results.append(objective)

        return self.mutate(session_id, change)

    def end_session(self, session_id: str, status: str = "completed") -> GameState | None:
        """
        End a game session.

        Args:
            session_id: Session ID
            status: Final status (completed, failed)

        Returns:
            Final GameState or None if session not found
        """

        def change(game_state: GameState) -> None:
            if game_state.status != "in-progress":
                return  # Already over; keep the original result
            game_state.status = status
            game_state.incident_timeline.append(_event("action", f"Session ended - Status: {status}", "info"))

        return self.mutate(session_id, change)

    def list_sessions(self, status_filter: str | None = None, owner_id: str | None = None) -> list:
        """
        List game sessions.

        Args:
            status_filter: Optional filter by status
            owner_id: When set, only sessions owned by this user

        Returns:
            List of session metadata
        """
        stmt = select(GameSessionRow)
        if status_filter:
            stmt = stmt.where(GameSessionRow.status == status_filter)
        if owner_id is not None:
            stmt = stmt.where(GameSessionRow.owner_id == owner_id)

        with session_scope() as db:
            rows = db.scalars(stmt).all()
            sessions = [
                {
                    "session_id": row.session_id,
                    "organization": row.org_name,
                    "player_role": row.player_role,
                    "status": row.status,
                    "score": row.score,
                    "time_elapsed": row.time_elapsed,
                    "created_at": row.created_at,
                }
                for row in rows
            ]

        return sorted(sessions, key=lambda x: x.get("created_at") or "", reverse=True)

    def delete_session(self, session_id: str) -> bool:
        """
        Delete a game session.

        Args:
            session_id: Session ID to delete

        Returns:
            True if deleted successfully

        Raises:
            FileNotFoundError: If the session does not exist
        """
        with session_scope() as db:
            row = db.get(GameSessionRow, session_id)
            if row is None:
                raise FileNotFoundError(f"Session {session_id} not found")
            db.delete(row)
        return True
