#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Game API router for interactive war gaming sessions.
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from api.extensions import CreatedEvent, registry
from api.middleware.auth import Caller, get_caller
from api.middleware.telemetry import record_game_action
from api.models import GameResponse, GameState
from api.routers.access import owned_session, owner_filter, require_scenario_access
from api.services import GameOrchestrator, ScenarioOrchestrator
from api.services.game_master_service import GameMasterError
from api.services.player_view import player_view
from api.services.usage_service import assign_subject, ensure_within_limits, usage_subject
from api.utils import setup_logger

logger = setup_logger(__name__)
router = APIRouter(prefix="/game", tags=["Game"])


def _for_player(response: GameResponse) -> GameResponse:
    """Remove everything the player has not discovered from a response."""
    return response.model_copy(
        update={
            "game_state": player_view(response.game_state),
            "new_events": [e for e in response.new_events if not e.hidden],
        }
    )


# Request/Response models
class StartGameRequest(BaseModel):
    """Request to start a new game."""

    scenario_filename: str = Field(..., description="Filename of saved scenario to use")
    scenario_type: str = Field("incident-response", description="Type of scenario")
    player_role: str = Field(..., description="Player role", examples=["soc-analyst"])
    difficulty: str = Field("intermediate", description="Difficulty level")


class PlayerActionRequest(BaseModel):
    """Request to process player action."""

    session_id: str = Field(..., description="Game session ID")
    action: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="Player's action",
        examples=["Check SIEM logs for suspicious activity"],
    )


class EndGameRequest(BaseModel):
    """Request to end a game."""

    session_id: str = Field(..., description="Game session ID")
    status: Literal["completed", "failed"] = Field("completed", description="Final status")


@router.post("/start", response_model=GameResponse)
async def start_game(request: StartGameRequest, http_request: Request, caller: Caller = Depends(get_caller)):
    """
    Start a new war gaming session.

    This creates a new game session using a previously generated scenario
    and returns the opening narrative.

    Args:
        request: Game start request with scenario and player details

    Returns:
        GameResponse with opening narrative and initial game state

    Raises:
        HTTPException: If scenario not found or game creation fails
    """
    require_scenario_access(request.scenario_filename, caller)
    ensure_within_limits(caller.user_id)
    try:
        # Load the scenario
        scenario_service = ScenarioOrchestrator()
        organization = await scenario_service.load_scenario(request.scenario_filename)

        # Start the game
        game_orchestrator = GameOrchestrator()
        with usage_subject("game") as scope:
            response = await game_orchestrator.start_new_game(
                organization=organization,
                scenario_type=request.scenario_type,
                player_role=request.player_role,
                difficulty=request.difficulty,
                owner_id=caller.user_id,
            )
        session_id = response.game_state.session_id
        assign_subject(scope, session_id)
        registry.emit_game_started(CreatedEvent(caller.user_id, session_id, dict(http_request.headers)))

        return _for_player(response)

    except FileNotFoundError:
        logger.warning(f"Scenario not found: {request.scenario_filename}")
        raise HTTPException(status_code=404, detail=f"Scenario '{request.scenario_filename}' not found") from None
    except GameMasterError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to start game: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to start game: {str(e)}") from e


@router.post("/action", response_model=GameResponse)
async def process_action(request: PlayerActionRequest, caller: Caller = Depends(get_caller)):
    """
    Process a player action in an ongoing game.

    The AI Game Master will evaluate the action, determine outcomes,
    and return a narrative response with any game state changes.

    Args:
        request: Player action request

    Returns:
        GameResponse with narrative and updated game state

    Raises:
        HTTPException: If session not found or action processing fails
    """
    owned_session(request.session_id, caller)
    ensure_within_limits(caller.user_id, "game", request.session_id)
    try:
        game_orchestrator = GameOrchestrator()
        with usage_subject("game", request.session_id):
            response = await game_orchestrator.process_player_action(
                session_id=request.session_id, action=request.action
            )
        record_game_action("player_action")

        return _for_player(response)

    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except GameMasterError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to process action: {str(e)}") from e


@router.get("/state/{session_id}", response_model=GameState)
async def get_game_state(session_id: str, caller: Caller = Depends(get_caller)):
    """
    Get the current state of a game session.

    Args:
        session_id: Game session ID

    Returns:
        Current GameState

    Raises:
        HTTPException: If session not found
    """
    return player_view(owned_session(session_id, caller))


@router.post("/hint")
async def get_hint(session_id: str, caller: Caller = Depends(get_caller)):
    """
    Get a hint for the current situation.

    Args:
        session_id: Game session ID

    Returns:
        Hint text

    Raises:
        HTTPException: If session not found or hint generation fails
    """
    owned_session(session_id, caller)
    ensure_within_limits(caller.user_id, "game", session_id)
    try:
        game_orchestrator = GameOrchestrator()
        with usage_subject("game", session_id):
            hint = await game_orchestrator.get_hint(session_id)

        return {"hint": hint}

    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except GameMasterError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate hint: {str(e)}") from e


@router.post("/end", response_model=GameState)
async def end_game(request: EndGameRequest, caller: Caller = Depends(get_caller)):
    """
    End a game session.

    Args:
        request: End game request

    Returns:
        Final GameState

    Raises:
        HTTPException: If session not found
    """
    owned_session(request.session_id, caller)
    try:
        game_orchestrator = GameOrchestrator()
        game_state = game_orchestrator.end_game(session_id=request.session_id, status=request.status)

        return game_state

    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to end game: {str(e)}") from e


@router.get("/sessions")
async def list_sessions(status: str | None = None, caller: Caller = Depends(get_caller)):
    """
    List all game sessions.

    Args:
        status: Optional filter by status (in-progress, completed, failed)

    Returns:
        List of session metadata
    """
    try:
        game_orchestrator = GameOrchestrator()
        sessions = game_orchestrator.list_sessions(status_filter=status, owner_id=owner_filter(caller))

        return {"sessions": sessions}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list sessions: {str(e)}") from e


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, caller: Caller = Depends(get_caller)):
    """
    Delete a game session.

    Args:
        session_id: Game session ID to delete

    Returns:
        Success message

    Raises:
        HTTPException: If session not found or deletion fails
    """
    owned_session(session_id, caller)
    try:
        game_orchestrator = GameOrchestrator()
        success = game_orchestrator.delete_session(session_id)

        if success:
            return {"message": f"Session {session_id} deleted successfully"}
        else:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

    except FileNotFoundError:
        logger.warning(f"Session not found for deletion: {session_id}")
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found") from None
    except Exception as e:
        logger.error(f"Failed to delete session {session_id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to delete session: {str(e)}") from e


@router.post("/objective")
async def complete_objective(
    session_id: str, objective: str, success: bool = True, caller: Caller = Depends(get_caller)
):
    """
    Mark one of the session's objectives as completed or failed.

    This records the player's own claim and earns no points; the game master
    awards objectives met through play.

    Args:
        session_id: Game session ID
        objective: Objective description
        success: Whether objective was completed successfully

    Returns:
        Updated GameState

    Raises:
        HTTPException: If session not found
    """
    session = owned_session(session_id, caller)
    # Players see objectives with secrets removed, so match on what they were shown too.
    shown = player_view(session).objectives
    match = next((o for o in [*session.objectives, *shown] if objective in (o.id, o.description)), None)
    if match is None:
        raise HTTPException(status_code=404, detail="No such objective in this session")
    if session.status != "in-progress":
        raise HTTPException(status_code=409, detail="This session has ended")
    try:
        game_orchestrator = GameOrchestrator()
        game_state = game_orchestrator.complete_objective(session_id=session_id, objective=match.id, success=success)

        return player_view(game_state)

    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to complete objective: {str(e)}") from e
