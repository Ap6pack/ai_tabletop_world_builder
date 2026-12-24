#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Multi-team exercise orchestration service.

Manages the lifecycle of collaborative tabletop exercises with multiple
teams, round-based play, and facilitator controls. Wraps the single-player
GameOrchestrator for action processing.
"""

from collections.abc import Callable
from datetime import UTC, datetime

from api.models.exercise_models import (
    ExerciseConfig,
    ExerciseEvent,
    ExerciseState,
    ExerciseTeam,
    Inject,
    TeamAction,
    TeamActionResult,
    TeamGameView,
    TeamMember,
)
from api.models.schemas import GameState
from api.services.exercise_store import ExerciseStore
from api.services.game_orchestrator import GameOrchestrator
from api.services.player_view import player_view
from api.services.scenario_orchestrator import ScenarioOrchestrator
from api.utils.logger import setup_logger

logger = setup_logger(__name__)


class ExerciseOrchestrator:
    """Orchestrates multi-team exercises on top of the single-player game engine."""

    def __init__(self):
        self.store = ExerciseStore()
        self.game_orchestrator = GameOrchestrator()
        self.scenario_orchestrator = ScenarioOrchestrator()

    async def create_exercise(self, config: ExerciseConfig, owner_id: str | None = None) -> ExerciseState:
        """Create a new multi-team exercise from a scenario.

        ``owner_id`` is the creating user, who facilitates the exercise and also
        owns its underlying game session.
        """
        logger.info("Creating exercise: %s", config.name)

        # Load scenario
        try:
            organization = await self.scenario_orchestrator.load_scenario(config.scenario_filename)
        except FileNotFoundError:
            raise FileNotFoundError(f"Scenario file not found: {config.scenario_filename}") from None

        # Initialize game state via the single-player engine
        game_response = await self.game_orchestrator.start_new_game(
            organization=organization,
            scenario_type=config.scenario_type,
            player_role="mixed",
            difficulty=config.difficulty,
            owner_id=owner_id,
        )
        game_state = game_response.game_state

        # Build teams from config
        teams = []
        for team_cfg in config.teams:
            team = ExerciseTeam(
                name=team_cfg.get("name", "Team"),
                team_type=team_cfg.get("team_type", "blue"),
            )
            # Pre-populate roles if specified
            for role_name in team_cfg.get("roles", []):
                member = TeamMember(
                    display_name=f"[Unassigned] {role_name}",
                    role=role_name,
                    team_id=team.team_id,
                )
                team.members.append(member)
            teams.append(team)

        # Create default teams if none specified
        if not teams:
            teams = [
                ExerciseTeam(name="Blue Team", team_type="blue"),
                ExerciseTeam(name="Facilitator", team_type="white"),
            ]

        # Set facilitator
        facilitator_id = ""
        for team in teams:
            if team.team_type == "white":
                facilitator_id = team.team_id
                break
        if not facilitator_id and teams:
            facilitator_id = teams[0].team_id

        state = ExerciseState(
            name=config.name,
            description=config.description,
            owner_id=owner_id,
            facilitator_id=facilitator_id,
            teams=teams,
            game_state=game_state,
            max_rounds=config.max_rounds,
            round_time_limit_minutes=config.round_time_limit_minutes,
            config=config,
        )

        # Log creation event
        state.exercise_log.append(
            ExerciseEvent(
                event_type="facilitator",
                description=f"Exercise '{config.name}' created with {len(teams)} teams",
                visibility="all",
            )
        )

        self.store.save_exercise(state)
        logger.info("Exercise %s created with %d teams", state.exercise_id, len(teams))
        return state

    async def join_exercise(self, exercise_id: str, member: TeamMember) -> ExerciseState:
        """Add a member to a team in the exercise."""

        def change(state: ExerciseState) -> None:
            target_team = self._find_team(state, member.team_id)
            if not target_team:
                raise ValueError(f"Team {member.team_id} not found in exercise")
            if state.phase == "completed":
                raise ValueError("This exercise has ended")

            # One seat per user per exercise, so nobody can act for two teams.
            if member.user_id and self.find_membership(state, member.user_id):
                raise ValueError("You have already joined this exercise")
            if any(existing.display_name == member.display_name for existing in target_team.members):
                raise ValueError(f"Member '{member.display_name}' already on team")

            target_team.members.append(member)
            self._log(
                state,
                "system",
                f"{member.display_name} joined {target_team.name} as {member.role}",
                source_team_id=member.team_id,
                round_number=0,
            )

        state = self._mutate(exercise_id, change)
        logger.info("%s joined exercise %s", member.display_name, exercise_id)
        return state

    async def submit_team_action(
        self,
        exercise_id: str,
        team_id: str,
        member_id: str,
        action_text: str,
    ) -> TeamActionResult:
        """Process an action from a team member.

        The game master runs without holding the exercise lock, so teams can
        act at the same time; each result is then added to the latest state.
        If the game master fails, the error is raised and nothing is recorded.
        """
        state = self._load(exercise_id)
        self._require_playing(state)
        team = self._find_team(state, team_id)
        if not team:
            raise ValueError(f"Team {team_id} not found")
        member = self._find_member(team, member_id)
        if not member:
            raise ValueError(f"Member {member_id} not found on team {team_id}")

        round_number = state.current_round
        game_response = await self.game_orchestrator.process_player_action(
            state.game_state.session_id, action_text, team_id=team_id, team_name=team.name
        )

        team_action = TeamAction(
            team_id=team_id,
            member_id=member_id,
            action=action_text,
            round_number=round_number,
            result=game_response.narrative,
            processed=True,
        )
        # Only the acting team (and the facilitator, who sees the full state)
        # can read a team's actions.
        event = ExerciseEvent(
            event_type="team_action",
            source_team_id=team_id,
            description=f"[{team.name}] {member.display_name}: {action_text}",
            visibility="team_only",
            round_number=round_number,
        )

        def change(current: ExerciseState) -> None:
            current.team_actions.setdefault(team_id, []).append(team_action)
            current.exercise_log.append(event)
            self._find_team(current, team_id).score += game_response.score_change
            self._sync_game_state(current, game_response.game_state)

        self._mutate(exercise_id, change)

        return TeamActionResult(
            action_id=team_action.action_id,
            team_id=team_id,
            narrative=game_response.narrative,
            game_state_updated=True,
            events_generated=[event],
            score_change=game_response.score_change,
        )

    async def advance_round(self, exercise_id: str, facilitator_id: str) -> ExerciseState:
        """Start, resume, or advance to the next round. Facilitator only."""

        def change(state: ExerciseState) -> None:
            if not self._is_facilitator(state, facilitator_id):
                raise ValueError("Only the facilitator can advance rounds")

            if state.phase == "setup":
                state.phase = "active"
                state.started_at = state.round_started_at = datetime.now(UTC)
                state.current_round = 1
                self._log(state, "round_change", "Exercise started - Round 1")
            elif state.phase == "active":
                if state.max_rounds and state.current_round >= state.max_rounds:
                    state.phase = "debrief"
                    self._log(
                        state, "round_change", f"Final round ({state.current_round}) completed. Entering debrief."
                    )
                else:
                    state.current_round += 1
                    state.round_started_at = datetime.now(UTC)
                    self._log(state, "round_change", f"Round {state.current_round} started")
            elif state.phase == "paused":
                state.phase = "active"
                self._log(state, "facilitator", "Exercise resumed")

        state = self._mutate(exercise_id, change)
        logger.info("Exercise %s advanced to round %d", exercise_id, state.current_round)
        return state

    async def inject_event(self, exercise_id: str, inject: Inject) -> ExerciseState:
        """Deliver a crisis inject to the exercise and tell the game master about it."""
        state = self._load(exercise_id)
        if state.phase == "completed":
            raise ValueError("This exercise has ended")
        unknown = [t for t in inject.target_teams if not self._find_team(state, t)]
        if unknown:
            raise ValueError(f"Unknown team: {', '.join(unknown)}")

        inject.delivered = True
        inject.delivered_at = datetime.now(UTC)

        if state.game_state:
            severity = inject.severity if inject.severity in ("critical", "high", "medium", "low", "info") else "medium"
            for team_id in inject.target_teams or [None]:
                self.game_orchestrator.add_world_event(
                    state.game_state.session_id,
                    f"[Crisis Inject] {inject.title}: {inject.content[:1000]}",
                    severity,
                    team_id=team_id,
                )

        def change(current: ExerciseState) -> None:
            current.injects.append(inject)
            if inject.target_teams:
                for team_id in inject.target_teams:
                    self._log(
                        current,
                        "inject",
                        f"[INJECT] {inject.title} (to {self._find_team(current, team_id).name})",
                        visibility="team_only",
                        source_team_id=team_id,
                    )
            else:
                self._log(current, "inject", f"[INJECT] {inject.title} (to all teams)")
            self._sync_game_state(current)

        state = self._mutate(exercise_id, change)
        logger.info("Inject '%s' delivered to exercise %s", inject.title, exercise_id)
        return state

    async def get_team_view(self, exercise_id: str, team_id: str) -> TeamGameView | None:
        """Get a team-filtered view of the exercise state."""
        state = self.store.get_exercise(exercise_id)
        if not state:
            return None

        team = self._find_team(state, team_id)
        if not team:
            return None

        is_facilitator = self._is_facilitator_team(state, team_id)
        visible_events = self.visible_events(state, team_id)

        # Filter injects visible to this team
        active_injects = []
        for inject in state.injects:
            if inject.delivered and (not inject.target_teams or team_id in inject.target_teams or is_facilitator):
                active_injects.append(inject)

        # The world state is shared, but its timeline records every team's raw
        # actions and targeted injects; teams see their own through
        # visible_events and active_injects instead.
        game_state = state.game_state
        if game_state is not None and not is_facilitator:
            game_state = player_view(game_state, team_id=team_id)
            game_state.incident_timeline = [
                e
                for e in game_state.incident_timeline
                if e.actor != "player" and not e.description.startswith("[Crisis Inject]")
            ]

        return TeamGameView(
            exercise_id=exercise_id,
            team=team,
            game_state=game_state,
            visible_events=visible_events[-50:],
            active_injects=active_injects,
            current_round=state.current_round,
            phase=state.phase,
            version=state.version,
        )

    async def pause_exercise(self, exercise_id: str) -> ExerciseState:
        """Pause the exercise."""

        def change(state: ExerciseState) -> None:
            if state.phase != "active":
                raise ValueError(f"Only an active exercise can be paused (it is {state.phase})")
            state.phase = "paused"
            self._log(state, "facilitator", "Exercise paused")

        return self._mutate(exercise_id, change)

    async def end_exercise(self, exercise_id: str) -> ExerciseState:
        """End the exercise. It stays available for the debrief."""
        state = self._load(exercise_id)
        if state.game_state:
            self.game_orchestrator.end_game(state.game_state.session_id, "completed")

        def change(current: ExerciseState) -> None:
            if current.phase == "completed":
                return
            current.phase = "completed"
            current.ended_at = datetime.now(UTC)
            self._log(current, "facilitator", f"Exercise completed after {current.current_round} rounds")
            self._sync_game_state(current)

        return self._mutate(exercise_id, change)

    def visible_events(self, state: ExerciseState, team_id: str) -> list[ExerciseEvent]:
        """Exercise log entries a team may see."""
        is_facilitator = self._is_facilitator_team(state, team_id)
        return [
            event
            for event in state.exercise_log
            if event.visibility == "all"
            or (event.visibility == "team_only" and event.source_team_id == team_id)
            or (event.visibility == "facilitator_only" and is_facilitator)
        ]

    def find_membership(self, state: ExerciseState, user_id: str) -> tuple[ExerciseTeam, TeamMember] | None:
        """The team and seat a logged-in user holds in this exercise, if any."""
        for team in state.teams:
            for member in team.members:
                if member.user_id == user_id:
                    return team, member
        return None

    # -----------------------------------------------------------------------
    # Private helpers
    # -----------------------------------------------------------------------

    def _load(self, exercise_id: str) -> ExerciseState:
        state = self.store.get_exercise(exercise_id)
        if not state:
            raise FileNotFoundError(f"Exercise {exercise_id} not found")
        return state

    def _mutate(self, exercise_id: str, change: Callable[[ExerciseState], None]) -> ExerciseState:
        state = self.store.mutate(exercise_id, change)
        if state is None:
            raise FileNotFoundError(f"Exercise {exercise_id} not found")
        return state

    @staticmethod
    def _require_playing(state: ExerciseState) -> None:
        if state.phase != "active":
            raise ValueError(f"Exercise is {state.phase}, not active")

    def _sync_game_state(self, state: ExerciseState, fallback: GameState | None = None) -> None:
        """Copy the newest session state into the exercise.

        Read from the session store rather than taken from one action's
        response, because another team's action may have landed since.
        """
        if state.game_state:
            latest = self.game_orchestrator.get_session_state(state.game_state.session_id)
            state.game_state = latest or fallback or state.game_state

    @staticmethod
    def _log(
        state: ExerciseState,
        event_type: str,
        description: str,
        visibility: str = "all",
        source_team_id: str | None = None,
        round_number: int | None = None,
    ) -> None:
        state.exercise_log.append(
            ExerciseEvent(
                event_type=event_type,
                description=description,
                visibility=visibility,
                source_team_id=source_team_id,
                round_number=state.current_round if round_number is None else round_number,
            )
        )

    def _find_team(self, state: ExerciseState, team_id: str) -> ExerciseTeam | None:
        """Find a team by ID."""
        for team in state.teams:
            if team.team_id == team_id:
                return team
        return None

    def _find_member(self, team: ExerciseTeam, member_id: str) -> TeamMember | None:
        """Find a member by ID on a team."""
        for member in team.members:
            if member.member_id == member_id:
                return member
        return None

    def _is_facilitator(self, state: ExerciseState, identifier: str) -> bool:
        """Check if identifier is a facilitator (team_id or member_id)."""
        if identifier == state.facilitator_id:
            return True
        for team in state.teams:
            if team.team_type == "white":
                if team.team_id == identifier:
                    return True
                for member in team.members:
                    if member.member_id == identifier:
                        return True
        return False

    def _is_facilitator_team(self, state: ExerciseState, team_id: str) -> bool:
        """Check if a team is a facilitator/white team."""
        return any(team.team_id == team_id and team.team_type == "white" for team in state.teams)
