#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""Bringing your own environment: importing, editing and playing a hand-written scenario."""

import copy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.middleware.auth import auth_service
from api.services.environment_import import EnvironmentImportError, normalize_environment
from api.services.incident_plan import build_incident_plan
from api.services.scenario_orchestrator import ScenarioOrchestrator
from config.settings import settings

EXAMPLE = Path(__file__).resolve().parent.parent / "scenarios" / "examples" / "environment.example.json"


def _example() -> dict:
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def _minimal() -> dict:
    return {
        "name": "Tiny Shop",
        "departments": [{"name": "IT", "systems": [{"name": "Web server", "vulnerabilities": [{"name": "Old TLS"}]}]}],
        "threat_actors": [{"name": "Opportunist"}],
    }


# ---------------------------------------------------------------------------
# Normalizing a hand-written description
# ---------------------------------------------------------------------------


def test_example_file_becomes_a_playable_scenario():
    org = normalize_environment(_example())
    systems = [s for d in org.departments for s in d.systems]
    assert org.id == "org-example-freight-co"
    assert len(systems) == 4 and all(s.id.startswith("sys-") for s in systems)
    plan = build_incident_plan(org)
    assert plan.entry_system_id == "sys-identity-provider"
    assert plan.threat_actor_id == org.threat_actors[0].id


def test_missing_fields_get_defaults():
    org = normalize_environment(_minimal())
    system = org.departments[0].systems[0]
    vuln = system.vulnerabilities[0]
    assert (org.size, org.security_posture, org.industry) == ("medium", "developing", "Other")
    assert (system.type, system.criticality) == ("server", "medium")
    assert (vuln.severity, vuln.exploitation_complexity) == ("medium", "moderate")
    assert vuln.affected_systems == [system.id]
    assert org.threat_actors[0].sophistication == "organized-crime"


def test_given_ids_are_kept_and_generated_ones_never_clash():
    data = _minimal()
    data["departments"][0]["systems"].append({"name": "Web server"})
    data["departments"][0]["systems"][0]["id"] = "web-1"
    org = normalize_environment(data)
    assert [s.id for s in org.departments[0].systems] == ["web-1", "sys-web-server"]

    data = _minimal()
    data["departments"][0]["systems"].append({"name": "Web server"})
    assert [s.id for s in normalize_environment(data).departments[0].systems] == [
        "sys-web-server",
        "sys-web-server-2",
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["departments"][0].update(systems=[]), "at least one system"),
        (lambda d: d.update(threat_actors=[]), "at least one threat actor"),
        (lambda d: d["departments"][0]["systems"][0].update(name=""), "needs a name"),
        (lambda d: d["departments"][0].update(id="same", systems=[{"name": "A", "id": "same"}]), "used twice"),
        (lambda d: d["departments"][0]["systems"][0].update(criticality="extreme"), "criticality"),
        (lambda d: d.update(departments="IT"), "must be a list"),
    ],
)
def test_problems_are_explained(change, message):
    data = _minimal()
    change(data)
    with pytest.raises(EnvironmentImportError, match=message):
        normalize_environment(data)


def test_client_cannot_choose_where_it_is_stored():
    data = _minimal()
    data["metadata"] = {"filename": "someone_else.json", "owner_id": "x", "duration_minutes": 45}
    assert normalize_environment(data).metadata == {"duration_minutes": 45}


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    from main import app

    return TestClient(app)


def _user(username: str) -> tuple[str, dict]:
    user = auth_service.register(username, f"{username}@example.com", "password123")
    token = auth_service.create_access_token(user["id"], username, role="user")
    return user["id"], {"Authorization": f"Bearer {token}"}


@pytest.fixture
def users():
    alice_id, alice = _user("alice")
    _, bob = _user("bob")
    return {"alice_id": alice_id, "alice": alice, "bob": bob}


def test_example_environment_is_served(client, users):
    resp = client.get("/scenarios/example-environment", headers=users["alice"])
    assert resp.status_code == 200
    assert resp.json()["name"] == "Example Freight Co"


def test_import_saves_a_private_scenario_you_can_play(client, users):
    resp = client.post("/scenarios/import", headers=users["alice"], json=_example())
    assert resp.status_code == 201, resp.text
    filename = resp.json()["metadata"]["filename"]
    assert resp.json()["metadata"]["source"] == "imported"
    assert ScenarioOrchestrator().get_scenario_owner(filename) == users["alice_id"]
    assert [s["filename"] for s in client.get("/scenarios/list", headers=users["alice"]).json()] == [filename]
    assert client.get("/scenarios/list", headers=users["bob"]).json() == []

    game = client.post(
        "/game/start",
        headers=users["alice"],
        json={"scenario_filename": filename, "player_role": "incident-responder"},
    )
    assert game.status_code == 200, game.text
    assert game.json()["game_state"]["organization"]["name"] == "Example Freight Co"


def test_import_rejects_bad_files(client, users):
    bad = _minimal()
    bad["threat_actors"] = []
    resp = client.post("/scenarios/import", headers=users["alice"], json=bad)
    assert resp.status_code == 400 and "threat actor" in resp.json()["detail"]

    resp = client.post(
        "/scenarios/import", headers={**users["alice"], "Content-Type": "application/json"}, content=b"{not json"
    )
    assert resp.status_code == 400 and "valid JSON" in resp.json()["detail"]

    huge = _minimal()
    huge["description"] = "x" * (2 * 1024 * 1024)
    assert client.post("/scenarios/import", headers=users["alice"], json=huge).status_code == 413
    assert client.get("/scenarios/list", headers=users["alice"]).json() == []


def test_edits_are_saved_for_the_owner_only(client, users):
    created = client.post("/scenarios/import", headers=users["alice"], json=_example()).json()
    filename = created["metadata"]["filename"]

    edited = copy.deepcopy(created)
    edited["name"] = "Example Freight Co (edited)"
    edited["departments"][1]["systems"].append({"name": "Driver tablets", "type": "workstation"})

    assert client.put(f"/scenarios/{filename}", headers=users["bob"], json=edited).status_code == 404
    resp = client.put(f"/scenarios/{filename}", headers=users["alice"], json=edited)
    assert resp.status_code == 200, resp.text

    saved = client.get(f"/scenarios/{filename}", headers=users["alice"]).json()
    assert saved["name"] == "Example Freight Co (edited)"
    assert saved["metadata"]["filename"] == filename
    assert saved["metadata"]["source"] == "imported"
    assert "sys-driver-tablets" in [s["id"] for d in saved["departments"] for s in d["systems"]]
    assert ScenarioOrchestrator().get_scenario_owner(filename) == users["alice_id"]

    broken = copy.deepcopy(saved)
    broken["departments"] = []
    assert client.put(f"/scenarios/{filename}", headers=users["alice"], json=broken).status_code == 400
    assert client.get(f"/scenarios/{filename}", headers=users["alice"]).json()["name"] == saved["name"]

    assert client.put("/scenarios/missing.json", headers=users["alice"], json=saved).status_code == 404
