#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Game orchestrator service that coordinates game sessions and the AI game master.
"""

from datetime import UTC, datetime

from api.models import GameResponse, GameState, IncidentEvent, Organization, TranscriptTurn
from api.services.business_impact_service import BusinessImpactService
from api.services.game_master_service import GameMasterService
from api.services.game_session_service import GameSessionService
from api.services.incident_plan import apply_initial_compromise, build_incident_plan
from api.services.objective_generator import ObjectiveGenerator
from api.services.resource_manager import ResourceManager
from api.services.system_state_manager import SystemStateManager
from api.services.threat_response_engine import ThreatResponseEngine
from api.services.time_pressure_service import TimePressureService
from api.services.turn_engine import Turn, TurnEngine

DEFAULT_SCENARIO_DURATION_MINUTES = 60
MIN_SCENARIO_DURATION_MINUTES = 15
MAX_SCENARIO_DURATION_MINUTES = 480


def scenario_duration_minutes(organization: Organization) -> int:
    """Planned scenario length from its metadata, falling back to 60 minutes."""
    value = organization.metadata.get("duration_minutes")
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SCENARIO_DURATION_MINUTES
    if isinstance(value, bool) or not MIN_SCENARIO_DURATION_MINUTES <= minutes <= MAX_SCENARIO_DURATION_MINUTES:
        return DEFAULT_SCENARIO_DURATION_MINUTES
    return minutes


def _require_active(game_state: GameState) -> None:
    if game_state.status != "in-progress":
        raise ValueError(f"Session {game_state.session_id} is not active (status: {game_state.status})")


class GameOrchestrator:
    """
    Orchestrates war gaming sessions by coordinating the game master and session management.
    """

    def __init__(self, llm_provider=None, content_policy=None):
        """Initialize the game orchestrator."""
        self.session_service = GameSessionService()
        self.game_master = GameMasterService(llm_provider, content_policy)
        self.objective_generator = ObjectiveGenerator()
        self.system_state_manager = SystemStateManager()
        self.threat_response_engine = ThreatResponseEngine()
        self.business_impact_service = BusinessImpactService()  # Phase 5B
        self.time_pressure_service = TimePressureService()  # Phase 5B
        self.resource_manager = ResourceManager()  # Phase 5B
        self.turn_engine = TurnEngine()

    async def start_new_game(
        self,
        organization: Organization,
        scenario_type: str = "incident-response",
        player_role: str = "soc-analyst",
        difficulty: str = "intermediate",
        owner_id: str | None = None,
    ) -> GameResponse:
        """
        Start a new war game session.

        Args:
            organization: The organization/scenario to use
            scenario_type: Type of scenario
            player_role: Role the player assumes
            difficulty: Difficulty level
            owner_id: User who owns the new session (None when auth is disabled)

        Returns:
            GameResponse with initial narrative and game state
        """
        # The session is only stored once the opening scene exists, so a failed
        # model call leaves no half-started game behind.
        game_state = self.session_service.new_state(
            organization=organization,
            scenario_type=scenario_type,
            player_role=player_role,
            difficulty=difficulty,
            owner_id=owner_id,
        )

        # Generate objectives automatically
        objectives = self.objective_generator.generate_objectives_from_scenario(
            organization=organization, scenario_type=scenario_type, difficulty=difficulty, player_role=player_role
        )
        game_state.objectives = objectives

        # Initialize system states
        system_states = self.system_state_manager.initialize_system_states(organization)
        game_state.system_states = system_states

        # Initialize threat states
        threat_states = self.threat_response_engine.initialize_threat_states(organization)
        game_state.threat_states = threat_states

        # Decide what is really going on, and put the attacker on their first system
        game_state.incident_plan = build_incident_plan(organization)
        apply_initial_compromise(game_state)

        # Phase 5B: Initialize business impact tracking
        game_state.business_impact = self.business_impact_service.initialize_business_impact(organization)
        game_state.game_started_at = datetime.now(UTC)

        # Phase 5B: Initialize resource pool
        game_state.resource_pool = self.resource_manager.initialize_resource_pool(difficulty)

        # Phase 5B: Create timers for objectives with time limits
        for objective in game_state.objectives:
            if objective.time_limit_minutes:
                timer = self.time_pressure_service.create_objective_timer(objective)
                game_state.timers.append(timer)

        # Phase 5B: Create escalation rules based on scenario parameters
        plan = game_state.incident_plan
        threat_ids = [plan.threat_actor_id] if plan.threat_actor_id else []
        system_ids = plan.path

        scenario_duration = scenario_duration_minutes(organization)

        escalation_rules = self.time_pressure_service.create_scenario_escalation_rules(
            scenario_type=scenario_type,
            difficulty=difficulty,
            duration_minutes=scenario_duration,
            threat_ids=threat_ids,
            system_ids=system_ids,
        )
        game_state.escalation_rules.extend(escalation_rules)

        opening_narrative = await self.game_master.start_game(game_state)
        game_state.transcript.append(TranscriptTurn(speaker="game_master", text=opening_narrative))
        game_state.incident_timeline.append(
            IncidentEvent(
                timestamp=datetime.now(UTC),
                event_type="detection",
                description="Initial security alert detected",
                severity="high",
                actor="system",
            )
        )
        self.session_service.save_session(game_state)

        return GameResponse(
            narrative=opening_narrative,
            game_state=game_state,
            inventory_changes=None,
            new_events=game_state.incident_timeline,
            hints=["Investigate the alert details", "Check what systems are affected"],
        )

    async def process_player_action(
        self, session_id: str, action: str, team_id: str | None = None, team_name: str | None = None
    ) -> GameResponse:
        """
        Process a player action in an ongoing game.

        The game master judges the action against a snapshot of the session;
        the result is then applied to the latest state in one locked step. If
        the model call fails, nothing is spent or saved.

        Args:
            session_id: Session ID
            action: Player's action description
            team_id: Acting team (exercises only)
            team_name: Acting team's name (exercises only)

        Returns:
            GameResponse with narrative and updated game state
        """
        snapshot = self.session_service.get_session(session_id)
        if snapshot is None:
            raise ValueError(f"Session {session_id} not found")
        _require_active(snapshot)

        cost = self.resource_manager.get_action_cost(action) if snapshot.resource_pool else None
        blocked = self.turn_engine.blocked_reason(snapshot, cost) if cost else None
        if blocked:
            return GameResponse(
                narrative=f"❌ **Action Blocked**: {blocked}\n\nTry a different approach.",
                game_state=snapshot,
                inventory_changes=None,
                new_events=[],
                hints=["Check your resource status", "Try less expensive actions"],
            )

        result = await self.game_master.process_action(action, snapshot, team_name=team_name)

        turn = Turn(action=action, result=result, cost=cost, team_id=team_id, team_name=team_name)
        outcomes = []

        def change(current: GameState) -> None:
            _require_active(current)  # It may have ended while the model was thinking
            outcomes.append(self.turn_engine.apply(current, turn))

        game_state = self.session_service.mutate(session_id, change)
        if game_state is None:
            raise ValueError(f"Session {session_id} not found")
        outcome = outcomes[-1]

        return GameResponse(
            narrative=result["narrative"] + outcome.narrative_suffix(),
            game_state=game_state,
            inventory_changes=result.get("inventory_changes") or None,
            new_events=outcome.new_events,
            hints=result.get("hints"),
            score_change=outcome.score_change,
        )

    def add_world_event(self, session_id: str, description: str, severity: str, team_id: str | None = None) -> None:
        """
        Put something that happened (such as a facilitator's inject) into the story.

        It enters the timeline and the conversation, so the game master knows about it.

        Args:
            session_id: Session ID
            description: What happened
            severity: critical, high, medium, low or info
            team_id: Only this team was told (None: everyone)
        """

        def change(game_state: GameState) -> None:
            game_state.incident_timeline.append(
                IncidentEvent(
                    timestamp=datetime.now(UTC),
                    event_type="consequence",
                    description=description,
                    severity=severity,
                    actor="system",
                )
            )
            game_state.transcript.append(
                TranscriptTurn(speaker="event", text=description, minute=game_state.time_elapsed, team_id=team_id)
            )

        self.session_service.mutate(session_id, change)

    async def get_hint(self, session_id: str) -> str:
        """
        Get a hint for the player.

        Args:
            session_id: Session ID

        Returns:
            Hint text
        """
        game_state = self.session_service.get_session(session_id)

        if game_state is None:
            raise ValueError(f"Session {session_id} not found")

        _require_active(game_state)

        hint = await self.game_master.generate_hint(game_state)

        def change(state: GameState) -> None:
            state.hints_used += 1
            state.transcript.append(
                TranscriptTurn(speaker="game_master", text=f"💡 Hint: {hint}", minute=state.time_elapsed)
            )

        self.session_service.mutate(session_id, change)

        return hint

    def get_session_state(self, session_id: str) -> GameState | None:
        """
        Get current game state.

        Args:
            session_id: Session ID

        Returns:
            GameState or None if not found
        """
        return self.session_service.get_session(session_id)

    def end_game(self, session_id: str, status: str = "completed") -> GameState:
        """
        End a game session.

        Args:
            session_id: Session ID
            status: Final status (completed, failed)

        Returns:
            Final GameState
        """
        game_state = self.session_service.end_session(session_id, status)

        if game_state is None:
            raise ValueError(f"Session {session_id} not found")

        return game_state

    def list_sessions(self, status_filter: str | None = None, owner_id: str | None = None) -> list:
        """
        List all game sessions.

        Args:
            status_filter: Optional filter by status

        Returns:
            List of session metadata
        """
        return self.session_service.list_sessions(status_filter, owner_id=owner_id)

    def delete_session(self, session_id: str) -> bool:
        """
        Delete a game session.

        Args:
            session_id: Session ID to delete

        Returns:
            True if deleted successfully, False if not found

        Raises:
            FileNotFoundError: If session doesn't exist
        """
        return self.session_service.delete_session(session_id)

    def complete_objective(self, session_id: str, objective: str, success: bool = True) -> GameState:
        """
        Mark an objective as completed or failed.

        Args:
            session_id: Session ID
            objective: Objective description
            success: Whether objective was completed successfully

        Returns:
            Updated GameState
        """
        game_state = self.session_service.complete_objective(session_id, objective, success)

        if game_state is None:
            raise ValueError(f"Session {session_id} not found")

        return game_state

    def update_business_impact(
        self,
        session_id: str,
        event_type: str,
        system_id: str | None = None,
        hours: float | None = None,
        records: int | None = None,
        department: str | None = None,
        severity: str = "medium",
    ) -> GameState:
        """
        Update business impact for a session (Phase 5B).

        Args:
            session_id: Session ID
            event_type: Type of impact event ("downtime", "data_loss", "compliance", "reputation")
            system_id: System ID for downtime events
            hours: Hours of downtime
            records: Number of records compromised
            department: Department name for data loss
            severity: Severity level

        Returns:
            Updated GameState
        """
        game_state = self.session_service.get_session(session_id)

        if game_state is None:
            raise ValueError(f"Session {session_id} not found")

        # Update business impact
        game_state = self.business_impact_service.update_impact(
            game_state=game_state,
            organization=game_state.organization,
            event_type=event_type,
            system_id=system_id,
            hours=hours,
            records=records,
            department=department,
            severity=severity,
        )

        # Save updated game state
        self.session_service.save_session(game_state)

        return game_state

    def calculate_system_downtime(
        self,
        session_id: str,
        system_id: str,
    ) -> GameState:
        """
        Calculate and apply business impact from system downtime (Phase 5B).

        This is called automatically when a system status changes to offline/compromised.

        Args:
            session_id: Session ID
            system_id: System ID

        Returns:
            Updated GameState
        """
        game_state = self.session_service.get_session(session_id)

        if game_state is None:
            raise ValueError(f"Session {session_id} not found")

        # Calculate system downtime impact
        game_state = self.business_impact_service.calculate_system_downtime_impact(
            game_state=game_state,
            organization=game_state.organization,
            system_id=system_id,
        )

        # Save updated game state
        self.session_service.save_session(game_state)

        return game_state

    def get_timer_status(self, session_id: str) -> dict:
        """
        Get timer status summary for a session (Phase 5B).

        Args:
            session_id: Session ID

        Returns:
            Timer status dictionary
        """
        game_state = self.session_service.get_session(session_id)

        if game_state is None:
            raise ValueError(f"Session {session_id} not found")

        return self.time_pressure_service.get_active_timers_summary(game_state)

    def get_next_escalation(self, session_id: str) -> dict | None:
        """
        Get next scheduled escalation for a session (Phase 5B).

        Args:
            session_id: Session ID

        Returns:
            Next escalation info or None
        """
        game_state = self.session_service.get_session(session_id)

        if game_state is None:
            raise ValueError(f"Session {session_id} not found")

        return self.time_pressure_service.get_next_escalation(game_state, game_state.time_elapsed)
