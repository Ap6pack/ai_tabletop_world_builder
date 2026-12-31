#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""Smoke tests for the Streamlit UI using streamlit.testing's AppTest.

Every page is rendered against the real FastAPI app in-process: HTTP calls made
through ``requests`` are routed to a TestClient, so no servers or network are
needed. A page passes when it renders without raising.
"""

import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

# Imported up front: while a page runs, the UI's own `config` module shadows the API's.
from api.middleware.auth import auth_service
from config.settings import settings

APP_DIR = Path(__file__).resolve().parent.parent / "app"
PAGES = [APP_DIR / "Home.py", *sorted((APP_DIR / "pages").glob("*.py"))]


class _InProcessBackend:
    """Stand-in for requests.get/post/... that forwards to the FastAPI app."""

    def __init__(self, client: TestClient):
        self.client = client
        self.calls: list[tuple[str, str]] = []
        self.errors: list[tuple[str, str, int]] = []

    def request(self, method, url, params=None, json=None, data=None, headers=None, timeout=None, **_):
        parts = urlsplit(url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        self.calls.append((method.upper(), parts.path))
        resp = self.client.request(method, path, params=params, json=json, data=data, headers=headers)
        if resp.status_code >= 400:
            self.errors.append((method.upper(), parts.path, resp.status_code))
        out = requests.models.Response()
        out.status_code = resp.status_code
        out._content = resp.content
        out.headers.update(resp.headers)
        out.url = url
        out.encoding = "utf-8"
        return out

    def verb(self, method):
        return lambda url, **kwargs: self.request(method, url, **kwargs)


# The UI has its own top-level modules (config, constants, utils) that share
# names with the API's packages; pages expect app/ first on sys.path.
_UI_MODULES = ("config", "constants", "utils")


@pytest.fixture
def ui_imports():
    """Run a page with the UI's own modules importable, then restore the API's."""
    saved = {name: mod for name, mod in sys.modules.items() if name.split(".")[0] in _UI_MODULES}
    for name in saved:
        del sys.modules[name]
    sys.path.insert(0, str(APP_DIR))
    try:
        yield
    finally:
        sys.path.remove(str(APP_DIR))
        for name in [n for n in sys.modules if n.split(".")[0] in _UI_MODULES]:
            del sys.modules[name]
        sys.modules.update(saved)


@pytest.fixture
def backend(monkeypatch):
    from main import app

    fake = _InProcessBackend(TestClient(app))
    monkeypatch.setattr(requests, "request", fake.request)
    for method in ("get", "post", "put", "delete", "patch"):
        monkeypatch.setattr(requests, method, fake.verb(method))
    return fake


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_renders_against_api(page, backend, ui_imports):
    at = AppTest.from_file(str(page), default_timeout=30)
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    # Server errors mean the page and API disagree about a request.
    assert not [c for c in backend.errors if c[2] >= 500], backend.errors


def test_home_talks_to_the_api(backend, ui_imports):
    AppTest.from_file(str(APP_DIR / "Home.py"), default_timeout=30).run()
    assert ("GET", "/health") in backend.calls


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_renders_when_api_is_down(page, monkeypatch, ui_imports):
    def down(*args, **kwargs):
        raise requests.exceptions.ConnectionError("API unreachable")

    monkeypatch.setattr(requests, "request", down)
    for method in ("get", "post", "put", "delete", "patch"):
        monkeypatch.setattr(requests, method, down)

    at = AppTest.from_file(str(page), default_timeout=30)
    at.run()
    assert not at.exception, [e.message for e in at.exception]


# ---------------------------------------------------------------------------
# REQUIRE_AUTH=true
# ---------------------------------------------------------------------------


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)


@pytest.fixture
def login_tokens(auth_on):
    user = auth_service.register("uiuser", "ui@example.com", "password123")
    return {
        "auth_token": auth_service.create_access_token(user["id"], "uiuser"),
        "refresh_token": auth_service.create_refresh_token(user["id"]),
        "current_user": {k: v for k, v in user.items() if k != "hashed_password"},
    }


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_works_when_logged_in_with_auth_required(page, backend, ui_imports, login_tokens):
    at = AppTest.from_file(str(page), default_timeout=30)
    for key, value in login_tokens.items():
        at.session_state[key] = value
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    # Every call carried the token: nothing was rejected as unauthenticated.
    assert not [c for c in backend.errors if c[2] == 401], backend.errors
    assert not [c for c in backend.errors if c[2] >= 500], backend.errors


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_asks_for_login_when_auth_required(page, backend, ui_imports, auth_on):
    at = AppTest.from_file(str(page), default_timeout=30)
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    if any(status == 401 for *_, status in backend.errors):
        assert any("sign in" in w.value.lower() for w in at.warning), "401s must lead to a sign-in prompt"


def test_expired_access_token_is_refreshed(backend, ui_imports, login_tokens):
    at = AppTest.from_file(str(APP_DIR / "pages" / "4_Session_Manager.py"), default_timeout=30)
    at.session_state["auth_token"] = "expired-or-garbage"
    at.session_state["refresh_token"] = login_tokens["refresh_token"]
    at.run()
    assert not at.exception
    assert ("POST", "/auth/refresh") in backend.calls
    assert at.session_state["auth_token"] not in (None, "expired-or-garbage")
    assert not any("sign in" in w.value.lower() for w in at.warning)


def test_failed_refresh_clears_login_and_prompts(backend, ui_imports, auth_on):
    at = AppTest.from_file(str(APP_DIR / "pages" / "4_Session_Manager.py"), default_timeout=30)
    at.session_state["auth_token"] = "expired"
    at.session_state["refresh_token"] = "also-bad"
    at.run()
    assert not at.exception
    assert at.session_state["auth_token"] is None
    assert any("session has expired" in w.value.lower() for w in at.warning)


def test_exercise_join_flow_with_auth(backend, ui_imports, login_tokens, sample_organization):
    """A logged-in invitee can load an exercise's teams on the Play page before joining."""
    import asyncio

    from api.models.exercise_models import ExerciseConfig
    from api.services.exercise_orchestrator import ExerciseOrchestrator
    from api.services.scenario_orchestrator import ScenarioOrchestrator

    asyncio.run(ScenarioOrchestrator().save_scenario(sample_organization, "ui.json"))
    state = asyncio.run(
        ExerciseOrchestrator().create_exercise(ExerciseConfig(name="UI drill", scenario_filename="ui.json"))
    )

    at = AppTest.from_file(str(APP_DIR / "pages" / "11_Exercise_Play.py"), default_timeout=30)
    for key, value in login_tokens.items():
        at.session_state[key] = value
    at.session_state["exercise_id"] = state.exercise_id
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    assert ("GET", f"/exercise/{state.exercise_id}/teams") in backend.calls
    assert not backend.errors, backend.errors
    assert at.selectbox, "the team picker should be shown"


def test_chat_is_rebuilt_from_the_transcript(ui_imports):
    from utils.api_client import chat_from_session

    state = {
        "transcript": [
            {"speaker": "game_master", "text": "An alert fires."},
            {"speaker": "player", "text": "Check logs"},
        ],
        "incident_timeline": [{"actor": "system", "description": "ignored"}],
    }
    assert chat_from_session(state) == [
        {"role": "assistant", "content": "An alert fires."},
        {"role": "user", "content": "Check logs"},
    ]


def test_chat_of_an_older_session_comes_from_its_timeline(ui_imports):
    from utils.api_client import chat_from_session

    state = {"incident_timeline": [{"actor": "player", "description": "Player action: scan"}]}
    assert chat_from_session(state) == [{"role": "user", "content": "Player action: scan"}]


def test_running_sessions_are_shown_as_running(ui_imports):
    from utils.api_client import get_status_emoji

    assert get_status_emoji("in-progress") == "🟢"


def test_play_resume_and_review_a_game(backend, ui_imports, sample_organization, _no_real_llm):
    """Start a game, act, reload it from the Session Manager's data, end it and open the report."""
    import asyncio

    from api.services.scenario_orchestrator import ScenarioOrchestrator

    asyncio.run(ScenarioOrchestrator().save_scenario(sample_organization, "ui.json"))
    scenario = backend.client.get("/scenarios/ui.json").json()

    def click(at, label):
        next(b for b in at.button if label in b.label).click().run()
        assert not at.exception

    _no_real_llm.complete.return_value = {"content": "An alert fires on the web server."}
    at = AppTest.from_file(str(APP_DIR / "pages" / "2_War_Game.py"), default_timeout=30)
    at.session_state["active_scenario"] = scenario
    at.run()
    click(at, "Start Incident")
    assert "An alert fires on the web server." in [m.value for c in at.chat_message for m in c.markdown]

    _no_real_llm.complete.return_value = {
        "content": 'You block it.\nSTRUCTURED_DATA:\n{"quality": 80, "assessment": "Quick", "category": "containment"}'
    }
    at.chat_input[0].set_value("Block the address").run()
    chat = " ".join(m.value for c in at.chat_message for m in c.markdown)
    assert "Block the address" in chat and "You block it." in chat

    fresh = AppTest.from_file(str(APP_DIR / "pages" / "2_War_Game.py"), default_timeout=30)
    fresh.session_state["active_scenario"] = scenario
    fresh.run()
    click(fresh, "Load Session")
    chat = " ".join(m.value for c in fresh.chat_message for m in c.markdown)
    assert "An alert fires on the web server." in chat and "You block it." in chat
    assert fresh.chat_input, "a resumed game must stay playable"
    click(fresh, "End Game")
    assert "Game Complete" in " ".join(m.value for c in fresh.chat_message for m in c.markdown)

    review = AppTest.from_file(str(APP_DIR / "pages" / "7_After_Action_Review.py"), default_timeout=30).run()
    click(review, "Generate")
    text = " ".join(m.value for m in review.markdown)
    assert "Block the address" in text and "What really happened" in text
    assert backend.errors == []


# ---------------------------------------------------------------------------
# Links from account emails
# ---------------------------------------------------------------------------

LOGIN_PAGE = APP_DIR / "pages" / "8_Login.py"


def test_confirmation_link_confirms_the_address(backend, ui_imports, auth_on):
    user = auth_service.register("linkuser", "link@example.com", "password123")
    at = AppTest.from_file(str(LOGIN_PAGE), default_timeout=30)
    at.query_params["verify_token"] = auth_service.email_verification_token(user["id"])
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    assert any("confirmed" in s.value for s in at.success)
    assert auth_service.get_user(user["id"])["email_verified"] is True


def test_reset_link_sets_a_new_password(backend, ui_imports, auth_on):
    auth_service.register("resetuser", "reset@example.com", "password123")
    _, token = auth_service.password_reset_token("reset@example.com")
    at = AppTest.from_file(str(LOGIN_PAGE), default_timeout=30)
    at.query_params["reset_token"] = token
    at.run()
    at.text_input(key="reset_new").input("brand-new-pass")
    at.text_input(key="reset_confirm").input("brand-new-pass")
    at.button[0].click().run()
    assert not at.exception, [e.message for e in at.exception]
    assert any("changed" in s.value for s in at.success)
    assert auth_service.authenticate("resetuser", "brand-new-pass") is not None


def test_chosen_workspace_is_sent_with_requests(ui_imports, monkeypatch):
    from utils import api_client

    monkeypatch.setattr(api_client, "_session_state", lambda: {"auth_token": "t", "workspace_id": "ws-1"})
    headers = api_client._auth_headers({"Accept": "application/json"})
    assert headers == {"Accept": "application/json", "Authorization": "Bearer t", "X-Workspace-Id": "ws-1"}
    monkeypatch.setattr(api_client, "_session_state", lambda: {"auth_token": "t"})
    assert "X-Workspace-Id" not in api_client._auth_headers(None)


# ---------------------------------------------------------------------------
# Bringing your own environment
# ---------------------------------------------------------------------------


def _click(at, label):
    next(b for b in at.button if b.label == label).click().run()
    assert not at.exception, [e.message for e in at.exception]


def test_builder_imports_the_example_environment(backend, ui_imports):
    at = AppTest.from_file(str(APP_DIR / "pages" / "1_Scenario_Builder.py"), default_timeout=30).run()
    _click(at, "Import the example")
    assert ("POST", "/scenarios/import") in backend.calls
    org = at.session_state["generated_organization"]
    assert org["name"] == "Example Freight Co"
    assert at.session_state["active_scenario"]["metadata"]["filename"] == org["metadata"]["filename"]


def test_editor_saves_changes_that_the_game_then_uses(backend, ui_imports):
    imported = backend.client.post(
        "/scenarios/import", json=backend.client.get("/scenarios/example-environment").json()
    ).json()
    filename = imported["metadata"]["filename"]

    at = AppTest.from_file(str(APP_DIR / "pages" / "5_Scenario_Editor.py"), default_timeout=30)
    at.session_state["generated_organization"] = imported
    at.run()
    assert not at.exception, [e.message for e in at.exception]

    next(t for t in at.text_input if t.label == "Organization name").set_value("Freight Co, my copy").run()
    _click(at, "➕ Add threat actor")
    new_actor = next(t for t in at.text_input if t.label == "Name" and t.value == "")
    new_actor.set_value("Insider").run()
    _click(at, "💾 Save changes")

    saved = backend.client.get(f"/scenarios/{filename}").json()
    assert saved["name"] == "Freight Co, my copy"
    assert [a["name"] for a in saved["threat_actors"]] == ["Ransomware affiliate", "Insider"]
    assert at.session_state["active_scenario"]["name"] == "Freight Co, my copy"
    assert [c for c in backend.errors if c[2] >= 400] == []


def test_editor_reports_what_the_server_refused(backend, ui_imports):
    imported = backend.client.post(
        "/scenarios/import", json=backend.client.get("/scenarios/example-environment").json()
    ).json()
    at = AppTest.from_file(str(APP_DIR / "pages" / "5_Scenario_Editor.py"), default_timeout=30)
    at.session_state["generated_organization"] = imported
    at.run()
    for _ in range(2):
        _click(at, "🗑️ Remove department")
    _click(at, "💾 Save changes")
    assert any("at least one system" in e.value for e in at.error)
    assert backend.client.get(f"/scenarios/{imported['metadata']['filename']}").json()["name"] == imported["name"]


def test_settings_page_shows_nothing_to_ordinary_users(backend, ui_imports, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    auth_service.register("first", "first@example.com", "password123")
    user = auth_service.register("player", "player@example.com", "password123")
    at = AppTest.from_file(str(APP_DIR / "pages" / "3_Settings.py"), default_timeout=30)
    at.session_state["auth_token"] = auth_service.create_access_token(user["id"], "player")
    at.run()
    assert not at.exception
    assert any("managed by your administrator" in i.value for i in at.info)
    assert not at.selectbox and not at.text_input and not at.button
