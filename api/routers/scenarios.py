#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""
Scenarios API router for generating and managing cybersecurity training scenarios.
"""

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from api.middleware.auth import Caller, get_caller
from api.models import Organization
from api.routers.access import owner_filter, require_scenario_access
from api.services import ScenarioOrchestrator
from api.services.environment_import import EnvironmentImportError, normalize_environment
from api.services.usage_service import assign_subject, ensure_within_limits, usage_subject
from api.utils import setup_logger
from api.utils.llm_json import ModelOutputError

logger = setup_logger(__name__)
router = APIRouter(prefix="/scenarios", tags=["Scenarios"])

MAX_ENVIRONMENT_BYTES = 2 * 1024 * 1024
EXAMPLE_ENVIRONMENT = Path("scenarios/examples/environment.example.json")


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


async def _environment_from(request: Request) -> Organization:
    """Read and check a scenario sent as JSON, without any AI."""
    body = await request.body()
    if len(body) > MAX_ENVIRONMENT_BYTES:
        raise HTTPException(status_code=413, detail="The file is larger than 2 MB.")
    try:
        data = json.loads(body or b"null")
    except ValueError:
        raise HTTPException(status_code=400, detail="The file isn't valid JSON.") from None
    try:
        return normalize_environment(data)
    except EnvironmentImportError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.get("/example-environment")
async def example_environment():
    """A small made-up environment to copy as the starting point for your own."""
    return json.loads(EXAMPLE_ENVIRONMENT.read_text(encoding="utf-8"))


@router.post("/import", response_model=Organization, status_code=201)
async def import_scenario(request: Request, caller: Caller = Depends(get_caller)):
    """
    Save a scenario you wrote yourself, such as a sanitized copy of your own environment.

    Missing ids and descriptions are filled in. No AI is called, so nothing in the
    file leaves the server until a game is played with it.
    """
    organization = await _environment_from(request)
    organization.metadata["source"] = "imported"
    filename = await ScenarioOrchestrator().save_scenario(organization, owner_id=caller.user_id)
    logger.info(f"Imported scenario: {organization.name} -> {filename}")
    return organization


@router.put("/{filename}", response_model=Organization)
async def update_scenario(filename: str, request: Request, caller: Caller = Depends(get_caller)):
    """Replace a saved scenario with an edited version, keeping its name and owner."""
    require_scenario_access(filename, caller)
    orchestrator = ScenarioOrchestrator()
    previous = await orchestrator.load_scenario(filename)
    organization = await _environment_from(request)
    source = previous.metadata.get("source")
    if source:
        organization.metadata["source"] = source
    await orchestrator.save_scenario(organization, filename=filename)
    return organization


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
