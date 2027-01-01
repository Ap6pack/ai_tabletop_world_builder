#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""AI usage is recorded and limited; extensions can brand reports and set limits."""

import asyncio
import io
import sys
import types

import pytest
from fastapi.testclient import TestClient

from api.extensions import Branding, UsageAccount, UsageLimits, load_extensions, registry
from api.providers.base import BaseLLMProvider
from api.services import usage_service
from api.services.game_master_service import GameMasterService
from api.services.report_generator import ReportGenerator
from api.services.scenario_orchestrator import ScenarioOrchestrator
from config.settings import settings


class StubProvider(BaseLLMProvider):
    async def complete(self, prompt, system_message=None, temperature=0.7, max_tokens=None, **kwargs):
        return {"content": "ok", "usage": {"prompt_tokens": 600, "completion_tokens": 400}, "model": "stub-1"}

    def get_model_name(self):
        return "stub-1"

    def get_provider_name(self):
        return "stub"


async def _narrate(*args, **kwargs):
    await StubProvider().complete("narrate")
    return "An alert fires."


@pytest.fixture(autouse=True)
def _clean_registry():
    registry.clear()
    yield
    registry.clear()


@pytest.fixture
def client(monkeypatch):
    from main import app

    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(GameMasterService, "start_game", _narrate)
    monkeypatch.setattr(GameMasterService, "get_hint", _narrate, raising=False)
    return TestClient(app)


@pytest.fixture
def scenario(client, alice, sample_organization):
    owner = client.get("/auth/me", headers=alice).json()["id"]
    return asyncio.run(ScenarioOrchestrator().save_scenario(sample_organization, "usage.json", owner_id=owner))


@pytest.fixture
def alice(client):
    client.post("/auth/register", json={"username": "alice", "email": "alice@example.com", "password": "password123"})
    token = client.post("/auth/login", json={"username": "alice", "password": "password123"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def _start(client, headers, scenario):
    return client.post(
        "/game/start", headers=headers, json={"scenario_filename": scenario, "player_role": "soc-analyst"}
    )


def test_calls_are_recorded_against_user_and_game(client, alice, scenario):
    resp = _start(client, alice, scenario)
    assert resp.status_code == 200, resp.text
    session_id = resp.json()["game_state"]["session_id"]
    assert usage_service.tokens_for("game", session_id) == 1000

    usage = client.get("/auth/me/usage", headers=alice).json()
    assert usage["tokens_this_month"] == 1000
    assert usage["by_type"]["game"] == {"calls": 1, "input_tokens": 600, "output_tokens": 400}


def test_game_limit_blocks_the_next_action(client, alice, scenario, monkeypatch):
    monkeypatch.setattr(settings, "max_tokens_per_game", 1000)
    session_id = _start(client, alice, scenario).json()["game_state"]["session_id"]
    resp = client.post("/game/action", headers=alice, json={"session_id": session_id, "action": "isolate host"})
    assert resp.status_code == 429
    assert "allowance" in resp.json()["detail"]


def test_monthly_limit_blocks_new_games(client, alice, scenario, monkeypatch):
    monkeypatch.setattr(settings, "max_tokens_per_user_month", 500)
    assert _start(client, alice, scenario).status_code == 200  # the crossing action completes
    assert _start(client, alice, scenario).status_code == 429


def test_extension_limits_override_settings(client, alice, scenario, monkeypatch):
    monkeypatch.setattr(settings, "max_tokens_per_user_month", 500)
    registry.usage_limits.append(lambda user_id: UsageLimits(per_user_month=0))
    assert _start(client, alice, scenario).status_code == 200
    assert _start(client, alice, scenario).status_code == 200


def test_game_started_listener_sees_headers(client, alice, scenario):
    seen = []
    registry.game_started.append(seen.append)
    registry.game_started.append(lambda event: 1 / 0)  # a failing add-on doesn't break the game
    resp = _start(client, {**alice, "X-Workspace-Id": "ws-1"}, scenario)
    assert resp.status_code == 200
    assert seen[0].record_id == resp.json()["game_state"]["session_id"]
    assert seen[0].headers["x-workspace-id"] == "ws-1"


def test_metering_failure_does_not_break_the_call(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(usage_service, "session_scope", broken)
    assert asyncio.run(StubProvider().complete("x"))["content"] == "ok"


def _png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (40, 20), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


REPORT = {"session_id": "s1", "overall_grade": "B", "summary": "Contained quickly.", "strengths": ["Fast triage"]}


def test_branded_report_renders():
    plain = ReportGenerator().generate_pdf(REPORT)
    branded = ReportGenerator().generate_pdf(
        REPORT,
        branding=Branding(
            organization_name="Acme Security Partners",
            primary_color=(200, 30, 30),
            logo_png=_png(),
            footer_text="Confidential - prepared by Acme Security Partners",
        ),
    )
    assert plain.startswith(b"%PDF") and branded.startswith(b"%PDF")
    assert len(branded) > len(plain)


def test_broken_logo_still_gives_a_report():
    pdf = ReportGenerator().generate_pdf(REPORT, branding=Branding(logo_png=b"not a png", footer_text="Café ✓"))
    assert pdf.startswith(b"%PDF")


def test_load_extensions_from_settings(monkeypatch):
    module = types.ModuleType("fake_tabletop_ext")
    calls = []
    module.register = lambda app, reg: calls.append((app, reg))
    monkeypatch.setitem(sys.modules, "fake_tabletop_ext", module)
    monkeypatch.setattr(settings, "extensions", " fake_tabletop_ext , ")
    assert load_extensions("app") == ["fake_tabletop_ext"]
    assert load_extensions("app") == ["fake_tabletop_ext"]  # loaded once
    assert calls == [("app", registry)]


def test_extension_without_register_stops_startup(monkeypatch):
    monkeypatch.setitem(sys.modules, "bad_tabletop_ext", types.ModuleType("bad_tabletop_ext"))
    monkeypatch.setattr(settings, "extensions", "bad_tabletop_ext")
    with pytest.raises(RuntimeError):
        load_extensions(None)


def test_shared_account_limit_covers_everyone_charged_to_it(client, alice, scenario):
    seen = []

    def account(request):
        seen.append(request)
        if request.headers.get("x-workspace-id") != "ws-1" and request.subject_id is None:
            return None
        return UsageAccount("acme", per_month=1500, limits=UsageLimits(per_game=5000))

    registry.usage_accounts.append(account)
    in_account = {**alice, "X-Workspace-Id": "ws-1"}
    assert _start(client, alice, scenario).status_code == 200  # charged to nobody
    assert usage_service.account_tokens_this_month("acme") == 0

    assert _start(client, in_account, scenario).status_code == 200
    assert usage_service.account_tokens_this_month("acme") == 1000
    assert _start(client, in_account, scenario).status_code == 200  # the crossing game completes
    refused = _start(client, in_account, scenario)
    assert refused.status_code == 429 and "organization" in refused.json()["detail"]
    assert _start(client, alice, scenario).status_code == 200  # her own play is unaffected
    assert {r.subject_type for r in seen} == {None, "game"}


def test_account_limits_replace_the_users_own(client, alice, scenario, monkeypatch):
    monkeypatch.setattr(settings, "max_tokens_per_user_month", 1)
    assert _start(client, alice, scenario).status_code == 200
    assert _start(client, alice, scenario).status_code == 429
    registry.usage_accounts.append(lambda request: UsageAccount("acme", limits=UsageLimits()))
    assert _start(client, alice, scenario).status_code == 200


def test_usage_is_recorded_when_the_account_hook_fails():
    registry.usage_accounts.append(lambda request: 1 / 0)
    usage_service.set_current_user("someone")
    asyncio.run(StubProvider().complete("x"))
    assert usage_service.tokens_this_month("someone") == 1000


def test_platform_settings_are_admin_only(client, alice):
    assert client.get("/settings/current", headers=alice).status_code == 403
    assert client.get("/settings/storage/stats", headers=alice).status_code == 403
