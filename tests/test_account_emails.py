#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""Email confirmation and password reset."""

import re

import pytest
from fastapi.testclient import TestClient

from api.services import email_service
from config.settings import settings

PATH = "/scenarios/list"


@pytest.fixture
def outbox():
    box = email_service.MemoryOutbox()
    email_service.set_outbox(box)
    yield box
    email_service.set_outbox(None)


@pytest.fixture
def client(monkeypatch, outbox):
    from main import app

    monkeypatch.setattr(settings, "require_auth", True)
    return TestClient(app)


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _token(message, name):
    match = re.search(rf"{name}=([A-Za-z0-9_.\-]+)", message.text)
    assert match, message.text
    return match.group(1)


def _register(client, username="alice"):
    resp = client.post(
        "/auth/register",
        json={"username": username, "email": f"{username}@example.com", "password": "password123"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _login(client, username="alice", password="password123"):
    return client.post("/auth/login", json={"username": username, "password": password})


def test_registration_sends_a_confirmation_link(client, outbox):
    user = _register(client)
    assert user["email_verified"] is False
    assert [m.to for m in outbox.sent] == ["alice@example.com"]
    token = _token(outbox.sent[0], "verify_token")

    confirmed = client.post("/auth/verify-email", json={"token": token})
    assert confirmed.status_code == 200
    assert confirmed.json()["email_verified"] is True


def test_login_waits_for_confirmation_when_required(client, outbox, monkeypatch):
    monkeypatch.setattr(settings, "require_email_verification", True)
    _register(client)
    assert _login(client).status_code == 403
    assert _login(client, password="wrong-password").status_code == 401  # no hint for a wrong password

    client.post("/auth/verify-email", json={"token": _token(outbox.sent[0], "verify_token")})
    assert _login(client).status_code == 200


def test_confirmation_link_is_not_a_login(client, outbox):
    _register(client)
    token = _token(outbox.sent[0], "verify_token")
    assert client.get(PATH, headers=_bearer(token)).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": token}).status_code == 401


def test_changing_email_needs_a_new_confirmation(client, outbox):
    _register(client)
    old_token = _token(outbox.sent[0], "verify_token")
    tokens = _login(client).json()
    client.post("/auth/verify-email", json={"token": old_token})

    updated = client.put("/auth/me", headers=_bearer(tokens["access_token"]), json={"email": "new@example.com"})
    assert updated.json()["email_verified"] is False
    assert outbox.sent[-1].to == "new@example.com"
    # The link for the old address no longer confirms anything.
    assert client.post("/auth/verify-email", json={"token": old_token}).status_code == 400
    new_token = _token(outbox.sent[-1], "verify_token")
    assert client.post("/auth/verify-email", json={"token": new_token}).json()["email_verified"] is True


def test_resend_confirmation(client, outbox):
    _register(client)
    tokens = _login(client).json()
    resp = client.post("/auth/verify-email/resend", headers=_bearer(tokens["access_token"]))
    assert resp.status_code == 202
    assert len(outbox.sent) == 2


def test_password_reset_does_not_reveal_accounts(client, outbox):
    _register(client)
    outbox.sent.clear()
    known = client.post("/auth/password-reset/request", json={"email": "ALICE@example.com"})
    unknown = client.post("/auth/password-reset/request", json={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert [m.to for m in outbox.sent] == ["alice@example.com"]


def test_password_reset_works_once_and_signs_out_everywhere(client, outbox):
    _register(client)
    old = _login(client).json()
    client.post("/auth/password-reset/request", json={"email": "alice@example.com"})
    token = _token(outbox.sent[-1], "reset_token")

    assert client.post("/auth/password-reset", json={"token": token, "new_password": "short"}).status_code == 422
    resp = client.post("/auth/password-reset", json={"token": token, "new_password": "brand-new-pass"})
    assert resp.status_code == 200
    assert client.post("/auth/password-reset", json={"token": token, "new_password": "another-pass"}).status_code == 400

    assert client.get(PATH, headers=_bearer(old["access_token"])).status_code == 401
    assert _login(client).status_code == 401
    assert _login(client, password="brand-new-pass").status_code == 200
    # Following the emailed link proves the address.
    me = client.get("/auth/me", headers=_bearer(_login(client, password="brand-new-pass").json()["access_token"]))
    assert me.json()["email_verified"] is True


def test_password_change_kills_an_unused_reset_link(client, outbox):
    _register(client)
    tokens = _login(client).json()
    client.post("/auth/password-reset/request", json={"email": "alice@example.com"})
    token = _token(outbox.sent[-1], "reset_token")
    client.post(
        "/auth/change-password",
        headers=_bearer(tokens["access_token"]),
        json={"old_password": "password123", "new_password": "password456"},
    )
    assert (
        client.post("/auth/password-reset", json={"token": token, "new_password": "brand-new-pass"}).status_code == 400
    )


def test_deactivated_user_gets_no_reset_link(client, outbox):
    from api.middleware.auth import auth_service

    user = _register(client)
    auth_service.update_user(user["id"], {"is_active": False})
    outbox.sent.clear()
    client.post("/auth/password-reset/request", json={"email": "alice@example.com"})
    assert outbox.sent == []


def test_console_backend_does_not_send(monkeypatch, caplog):
    email_service.set_outbox(None)
    monkeypatch.setattr(settings, "email_backend", "console")
    assert email_service.send_email("a@example.com", "Hi", "body") is True


def test_smtp_without_host_reports_failure(monkeypatch):
    email_service.set_outbox(None)
    monkeypatch.setattr(settings, "email_backend", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "")
    assert email_service.send_email("a@example.com", "Hi", "body") is False
