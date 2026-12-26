#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Analytics and After Action Review API endpoints.
"""

import io

from fastapi import APIRouter, Depends, HTTPException, Query
from starlette.responses import StreamingResponse

from api.extensions import registry
from api.middleware.auth import Caller, get_caller
from api.middleware.telemetry import record_aar_generation
from api.models import AARReport, PerformanceDashboard
from api.providers.factory import LLMProviderFactory
from api.routers.access import owner_filter
from api.services.aar_service import AARService
from api.services.game_session_service import GameSessionService
from api.services.player_view import player_view
from api.services.report_generator import ReportGenerator
from api.utils.logger import setup_logger

logger = setup_logger(__name__)
router = APIRouter(prefix="/analytics", tags=["analytics"])

# Initialize services
aar_service = AARService()
session_service = GameSessionService()
report_generator = ReportGenerator()


def _get_session(session_id: str, caller: Caller):
    """Load a session the caller owns; None (reported as 404) otherwise."""
    game_state = session_service.get_session(session_id)
    if game_state is None or not caller.owns(game_state.owner_id):
        return None
    return game_state


@router.post("/aar/{session_id}", response_model=AARReport)
async def generate_aar(session_id: str, include_alternatives: bool = True, caller: Caller = Depends(get_caller)):
    """
    Generate an After Action Review for a completed game session.

    Args:
        session_id: The game session ID to analyze
        include_alternatives: Whether to include alternative path suggestions

    Returns:
        AARReport with decision analysis, grades, and recommendations
    """
    try:
        game_state = _get_session(session_id, caller)
        if not game_state:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

        if game_state.status == "in-progress":
            raise HTTPException(
                status_code=400, detail="Cannot generate AAR for an in-progress session. End the game first."
            )

        report = aar_service.generate_aar(game_state=game_state, include_alternatives=include_alternatives)
        if not game_state.ai_feedback:
            feedback = await aar_service.write_ai_feedback(game_state, report, LLMProviderFactory.create_provider())
            if feedback:
                report.ai_feedback = feedback
                session_service.update_session(session_id, {"ai_feedback": feedback})
        record_aar_generation(report.overall_grade)

        logger.info(
            f"AAR generated for session {session_id}: grade={report.overall_grade}",
            extra={"session_id": session_id, "grade": report.overall_grade},
        )

        return report

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to generate AAR for session {session_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to generate AAR: {str(e)}") from e


@router.get("/aar/{session_id}", response_model=AARReport)
async def get_aar(session_id: str, caller: Caller = Depends(get_caller)):
    """
    Retrieve a previously generated AAR for a session.
    If no AAR exists, generates one on the fly.

    Args:
        session_id: The game session ID

    Returns:
        AARReport
    """
    try:
        game_state = _get_session(session_id, caller)
        if not game_state:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

        if game_state.status == "in-progress":
            raise HTTPException(status_code=400, detail="Cannot retrieve AAR for an in-progress session.")

        report = aar_service.generate_aar(game_state=game_state)
        return report

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get AAR for session {session_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to get AAR: {str(e)}") from e


@router.get("/metrics/{session_id}")
async def get_session_metrics(session_id: str, caller: Caller = Depends(get_caller)):
    """
    Get performance metrics for a specific game session.

    Args:
        session_id: The game session ID

    Returns:
        Dictionary of performance metrics
    """
    try:
        game_state = _get_session(session_id, caller)
        if not game_state:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

        metrics = aar_service.calculate_metrics(game_state)

        logger.info(
            f"Metrics calculated for session {session_id}",
            extra={"session_id": session_id, "metric_count": len(metrics)},
        )

        return {
            "session_id": session_id,
            "score": game_state.score,
            "time_elapsed": game_state.time_elapsed,
            "status": game_state.status,
            "metrics": {k: v.model_dump() for k, v in metrics.items()},
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get metrics for session {session_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to get metrics: {str(e)}") from e


@router.get("/dashboard", response_model=PerformanceDashboard)
async def get_dashboard(
    status: str | None = Query("completed", description="Session status filter"), caller: Caller = Depends(get_caller)
):
    """
    Get aggregated performance dashboard across all completed sessions.

    Args:
        status: Filter sessions by status (default: completed)

    Returns:
        PerformanceDashboard with aggregated metrics and trends
    """
    try:
        sessions_metadata = session_service.list_sessions(status_filter=status, owner_id=owner_filter(caller))

        # Load full game states for completed sessions
        game_states = []
        for meta in sessions_metadata:
            sid = meta.get("session_id", "")
            state = _get_session(sid, caller)
            if state:
                game_states.append(state)

        dashboard = aar_service.build_dashboard(game_states)

        logger.info(f"Dashboard built from {len(game_states)} sessions", extra={"session_count": len(game_states)})

        return dashboard

    except Exception as e:
        logger.error(f"Failed to build dashboard: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to build dashboard: {str(e)}") from e


@router.get("/trends")
async def get_trends(
    metric: str = Query("score", description="Metric to trend (score, time_elapsed, objectives_completed)"),
    limit: int = Query(20, ge=1, le=100, description="Number of recent sessions to include"),
    caller: Caller = Depends(get_caller),
):
    """
    Get trend data for a specific metric across recent sessions.

    Args:
        metric: Which metric to trend
        limit: How many recent sessions to include

    Returns:
        List of data points for charting
    """
    try:
        sessions_metadata = session_service.list_sessions(status_filter="completed", owner_id=owner_filter(caller))

        # Sort by most recent and limit
        sessions_metadata = sorted(sessions_metadata, key=lambda s: s.get("created_at", ""), reverse=True)[:limit]

        data_points = []
        for meta in sessions_metadata:
            sid = meta.get("session_id", "")
            state = _get_session(sid, caller)
            if state:
                point = {
                    "session_id": sid,
                    "organization": state.organization.name,
                    "player_role": state.player_role,
                    "time_elapsed": state.time_elapsed,
                }

                if metric == "score":
                    point["value"] = state.score
                elif metric == "time_elapsed":
                    point["value"] = state.time_elapsed
                elif metric == "objectives_completed":
                    completed = sum(1 for o in state.objectives if o.status == "completed")
                    point["value"] = completed
                elif metric == "total_cost" and state.business_impact:
                    point["value"] = state.business_impact.total_cost
                else:
                    point["value"] = state.score

                data_points.append(point)

        # Reverse so oldest is first (for charting)
        data_points.reverse()

        return {"metric": metric, "data_points": data_points, "count": len(data_points)}

    except Exception as e:
        logger.error(f"Failed to get trends: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to get trends: {str(e)}") from e


@router.get("/export/json/{session_id}")
async def export_session_json(session_id: str, caller: Caller = Depends(get_caller)):
    """
    Export full game session data as JSON.

    Args:
        session_id: The game session ID

    Returns:
        Complete game state data
    """
    try:
        game_state = _get_session(session_id, caller)
        if not game_state:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

        return player_view(game_state).model_dump(mode="json")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to export session {session_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to export: {str(e)}") from e


@router.get("/export/pdf/{session_id}")
async def export_session_pdf(session_id: str, caller: Caller = Depends(get_caller)):
    """
    Export AAR as PDF.

    Args:
        session_id: The game session ID

    Returns:
        PDF file as a streaming response
    """
    try:
        game_state = _get_session(session_id, caller)
        if not game_state:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

        if game_state.status == "in-progress":
            raise HTTPException(
                status_code=400, detail="Cannot export PDF for an in-progress session. End the game first."
            )

        report = aar_service.generate_aar(game_state=game_state)
        report_dict = report.model_dump(mode="json")
        game_state_dict = game_state.model_dump(mode="json")

        branding = registry.branding_for(caller.user_id, game_state_dict)
        pdf_bytes = report_generator.generate_pdf(report_dict, game_state_dict, branding=branding)

        logger.info(f"PDF exported for session {session_id}: {len(pdf_bytes)} bytes", extra={"session_id": session_id})

        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="aar_{session_id}.pdf"'},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to export PDF for session {session_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to export PDF: {str(e)}") from e


@router.get("/export/csv/{session_id}")
async def export_session_csv(session_id: str, caller: Caller = Depends(get_caller)):
    """
    Export game session timeline as CSV data.

    Args:
        session_id: The game session ID

    Returns:
        CSV-formatted timeline data
    """
    try:
        game_state = _get_session(session_id, caller)
        if not game_state:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

        # Build CSV rows from timeline
        rows = []
        for event in player_view(game_state).incident_timeline:
            rows.append(
                {
                    "timestamp": event.timestamp.isoformat(),
                    "event_type": event.event_type,
                    "description": event.description,
                    "severity": event.severity,
                    "actor": event.actor,
                }
            )

        return {
            "session_id": session_id,
            "columns": ["timestamp", "event_type", "description", "severity", "actor"],
            "rows": rows,
            "total_events": len(rows),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to export CSV for session {session_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to export CSV: {str(e)}") from e
