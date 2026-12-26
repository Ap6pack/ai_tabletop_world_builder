#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Scenarios API router for generating and managing cybersecurity training scenarios.
"""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.middleware.auth import Caller, get_caller
from api.models import Organization
from api.routers.access import owner_filter, require_scenario_access
from api.services import ScenarioOrchestrator
from api.services.usage_service import assign_subject, ensure_within_limits, usage_subject
from api.utils import setup_logger
from api.utils.llm_json import ModelOutputError

logger = setup_logger(__name__)
router = APIRouter(prefix="/scenarios", tags=["Scenarios"])


# Request/Response models
class GenerateScenarioRequest(BaseModel):
    """Request model for scenario generation."""

    industry: str = Field(..., description="Industry sector", examples=["Financial Services"])
    size: str = Field("medium", description="Organization size", examples=["medium"])
    complexity: str = Field("moderate", description="Scenario complexity", examples=["moderate"])
    focus_areas: list[str] | None = Field(None, description="Focus areas", examples=[["ransomware", "phishing"]])
    num_departments: int = Field(3, ge=1, le=10, description="Number of departments to generate")
    duration_minutes: int = Field(60, ge=15, le=480, description="Planned exercise length in minutes")


class ScenarioListItem(BaseModel):
    """Metadata for a saved scenario."""

    filename: str
    name: str
    industry: str
    size: str
    created_at: str
    file_size: int


@router.post("/generate", response_model=Organization)
async def generate_scenario(request: GenerateScenarioRequest, caller: Caller = Depends(get_caller)):
    """
    Generate a complete cybersecurity training scenario.

    This endpoint creates a hierarchical organization with:
    - Organization profile
    - Multiple departments
    - IT systems per department
    - Vulnerabilities per system
    - Threat actors targeting the organization

    The generation process may take 30-60 seconds depending on complexity.
    """
    ensure_within_limits(caller.user_id)
    try:
        orchestrator = ScenarioOrchestrator()

        with usage_subject("scenario") as scope:
            organization = await orchestrator.generate_complete_scenario(
                industry=request.industry,
                size=request.size,
                complexity=request.complexity,
                focus_areas=request.focus_areas,
                num_departments=request.num_departments,
            )
        organization.metadata["duration_minutes"] = request.duration_minutes

        # Auto-save the generated scenario
        filepath = await orchestrator.save_scenario(organization, owner_id=caller.user_id)
        assign_subject(scope, Path(str(filepath)).name)
        logger.info(f"Generated and saved scenario: {organization.name} -> {filepath}")

        return organization

    except ModelOutputError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Scenario generation failed: {str(e)}") from e


@router.get("/industries", response_model=list[str])
async def list_industries():
    """
    Get list of supported industries for scenario generation.

    Returns:
        List of industry names
    """
    return ScenarioOrchestrator.get_supported_industries()


@router.get("/industries/{industry}")
async def get_industry_info(industry: str):
    """
    Get detailed information about a specific industry.

    Args:
        industry: Industry name

    Returns:
        Industry template information including typical systems, compliance frameworks, etc.

    Raises:
        HTTPException: If industry is not found
    """
    info = ScenarioOrchestrator.get_industry_info(industry)

    if info is None:
        raise HTTPException(
            status_code=404,
            detail=f"Industry '{industry}' not found. Use /scenarios/industries to see available industries.",
        )

    return info


@router.get("/list", response_model=list[ScenarioListItem])
async def list_scenarios(caller: Caller = Depends(get_caller)):
    """
    List all saved scenarios.

    Returns:
        List of scenario metadata
    """
    try:
        orchestrator = ScenarioOrchestrator()
        return orchestrator.list_scenarios(owner_id=owner_filter(caller))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list scenarios: {str(e)}") from e


@router.get("/{filename}", response_model=Organization)
async def get_scenario(filename: str, caller: Caller = Depends(get_caller)):
    """
    Load a saved scenario by filename.

    Args:
        filename: Name of the scenario file (e.g., "Example_Corp_20231031_120000.json")

    Returns:
        Complete Organization data

    Raises:
        HTTPException: If file not found
    """
    require_scenario_access(filename, caller)
    try:
        orchestrator = ScenarioOrchestrator()
        organization = await orchestrator.load_scenario(filename)
        return organization
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Scenario '{filename}' not found") from None
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load scenario: {str(e)}") from e


@router.delete("/{filename}")
async def delete_scenario(filename: str, caller: Caller = Depends(get_caller)):
    """
    Delete a saved scenario.

    Args:
        filename: Name of the scenario file to delete

    Returns:
        Success message

    Raises:
        HTTPException: If file not found or deletion fails
    """
    require_scenario_access(filename, caller)
    try:
        orchestrator = ScenarioOrchestrator()
        orchestrator.delete_scenario(filename)
        return {"message": f"Scenario '{filename}' deleted successfully"}

    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Scenario '{filename}' not found") from None
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete scenario: {str(e)}") from e
