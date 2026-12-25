#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""Sessions end when they should, and API keys work within their scopes."""

import pytest
from fastapi.testclient import TestClient

from api.middleware.auth import auth_service
from config.settings import settings

PATH = "/scenarios/list"


@pytest.fixture
def client(monkeypatch):
    from main import app

    monkeypatch.setattr(settings, "require_auth", True)
    return TestClient(app)


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def signup(client):
    def _signup(username, role="user"):
        user = client.post(
            "/auth/register",
            json={"username": username, "email": f"{username}@example.com", "password": "password123"},
        ).json()
        if role != "user":
            auth_service.update_user(user["id"], {"role": role})
        tokens = client.post("/auth/login", json={"username": username, "password": "password123"}).json()
        return user["id"], tokens

    return _signup


def test_token_types_are_not_interchangeable(client, signup):
    _, tokens = signup("alice")
    assert client.get(PATH, headers=_bearer(tokens["access_token"])).status_code == 200
    assert client.get(PATH, headers=_bearer(tokens["refresh_token"])).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": tokens["access_token"]}).status_code == 401


def test_deactivated_user_loses_access_at_once(client, signup):
    user_id, tokens = signup("alice")
    key = client.post("/integrations/api-keys", headers=_bearer(tokens["access_token"]), json={"name": "k"}).json()
    auth_service.update_user(user_id, {"is_active": False})
    assert client.get(PATH, headers=_bearer(tokens["access_token"])).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert client.get(PATH, headers={"X-API-Key": key["raw_key"]}).status_code == 401


def test_password_change_signs_out_other_sessions(client, signup):
    _, old = signup("alice")
    changed = client.post(
        "/auth/change-password",
        headers=_bearer(old["access_token"]),
        json={"old_password": "password123", "new_password": "password456"},
    ).json()
    assert client.get(PATH, headers=_bearer(old["access_token"])).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": old["refresh_token"]}).status_code == 401
    assert client.get(PATH, headers=_bearer(changed["access_token"])).status_code == 200
    assert client.post("/auth/refresh", json={"refresh_token": changed["refresh_token"]}).status_code == 200


@pytest.mark.parametrize("email", ["@", "a@b", "a b@example.com", "a@@example.com", "a@example..com"])
def test_bad_emails_are_refused(client, signup, email):
    body = {"username": "mallory", "email": email, "password": "password123"}
    assert client.post("/auth/register", json=body).status_code == 400
    _, tokens = signup("alice")
    assert client.put("/auth/me", headers=_bearer(tokens["access_token"]), json={"email": email}).status_code == 400


def test_email_must_be_unique_ignoring_case(client, signup):
    signup("bob")
    _, tokens = signup("alice")
    resp = client.put("/auth/me", headers=_bearer(tokens["access_token"]), json={"email": "Bob@Example.com"})
    assert resp.status_code == 400
    body = {"username": "bob2", "email": "BOB@example.com", "password": "password123"}
    assert client.post("/auth/register", json=body).status_code == 400


def test_raw_model_access_is_admin_only(client, signup):
    _, user = signup("alice")
    _, admin = signup("root", role="admin")
    for method, path in (("post", "/llm/complete"), ("get", "/llm/providers")):
        resp = client.request(method, path, headers=_bearer(user["access_token"]), json={"prompt": "x"})
        assert resp.status_code == 403
    assert client.post("/llm/complete", headers=_bearer(admin["access_token"]), json={"prompt": "x"}).status_code != 403


def test_api_key_scopes(client, signup):
    _, admin = signup("root", role="admin")
    login = _bearer(admin["access_token"])

    def make(*scopes):
        return client.post("/integrations/api-keys", headers=login, json={"name": "k", "scopes": scopes}).json()

    read, write, full = make("read"), make("write"), make("admin")
    policy = {"name": "x", "scenario_filename": "missing.json"}

    for headers in ({"X-API-Key": read["raw_key"]}, _bearer(read["raw_key"])):
        assert client.get(PATH, headers=headers).status_code == 200
        assert client.post("/exercise/create", headers=headers, json=policy).status_code == 403
    # Past the scope check: 404 because the scenario does not exist.
    write_headers = {"X-API-Key": write["raw_key"]}
    assert client.post("/exercise/create", headers=write_headers, json=policy).status_code == 404
    # Only an admin-scoped key carries its owner's admin role.
    assert client.post("/settings/export", headers=write_headers).status_code == 403
    assert client.post("/settings/export", headers={"X-API-Key": full["raw_key"]}).status_code == 200


def test_api_keys_cannot_manage_accounts_or_keys(client, signup):
    _, tokens = signup("alice")
    login = _bearer(tokens["access_token"])
    key = client.post("/integrations/api-keys", headers=login, json={"name": "k", "scopes": ["write"]}).json()
    headers = {"X-API-Key": key["raw_key"]}
    assert client.post("/integrations/api-keys", headers=headers, json={"name": "k2"}).status_code == 403
    assert client.get("/auth/me", headers=headers).status_code == 403

    assert client.delete(f"/integrations/api-keys/{key['id']}", headers=login).status_code == 200
    assert client.get(PATH, headers=headers).status_code == 401
    assert client.get(PATH, headers={"X-API-Key": "wg_nonsense"}).status_code == 401


def test_key_never_exceeds_its_owners_role(client, signup):
    _, tokens = signup("alice")
    key = client.post(
        "/integrations/api-keys", headers=_bearer(tokens["access_token"]), json={"name": "k", "scopes": ["admin"]}
    ).json()
    # The key can never exceed its owner's own role.
    assert client.post("/settings/export", headers={"X-API-Key": key["raw_key"]}).status_code == 403
