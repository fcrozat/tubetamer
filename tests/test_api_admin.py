"""Dedicated tests for the Home Assistant admin API contract."""

import hashlib
import logging
import re
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from config import Config, HomeAssistantConfig
from data.child_store import ChildStore
from data.video_store import VideoStore
from tests.test_web_integration import AppClient, _create_test_app
from web.routers import api_admin
from web.routers.api_admin import router as admin_router
from web.shared import limiter


ADMIN_TOKEN = "ha-admin-secret-123"
PIN = "pIn-Secret-987"
OTHER_PIN = "Other-Secret-456"
VID_PENDING = "dQw4w9WgXcQ"
VID_APPROVED = "abc12345678"
VID_BOB = "xyz12345678"


@pytest.fixture(autouse=True)
def _no_rate_limit():
    limiter.enabled = False
    yield
    limiter.enabled = True


@pytest.fixture
def store(tmp_path):
    store = VideoStore(db_path=str(tmp_path / "admin.db"))
    store.create_profile("default", "Alice", pin=PIN)
    store.create_profile("bob", "Bob", pin=OTHER_PIN)
    yield store
    store.close()


@pytest.fixture
def app(store):
    # Reuse the real web wiring and mocked extractor, then add only the admin
    # router.  The middleware reads the token from app.state as in production.
    app = _create_test_app(store)
    app.state.homeassistant_config = HomeAssistantConfig(admin_token=ADMIN_TOKEN)
    app.state.local_playback_enabled = True
    app.include_router(admin_router)
    return app


@pytest.fixture
def client(app):
    return AppClient(app, raise_server_exceptions=False)


def _auth(token=ADMIN_TOKEN):
    return {"Authorization": f"Bearer {token}"}


def _cookie_login(client, profile_id="default", pin=PIN):
    page = client.get(f"/login?profile={profile_id}")
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
    assert match, page.text
    client.post(
        "/login",
        data={"pin": pin, "profile_id": profile_id, "csrf_token": match.group(1)},
        follow_redirects=False,
    )


def _add_video(store, profile_id, video_id, status="pending", category=None):
    child = ChildStore(store, profile_id)
    child.add_video(
        video_id,
        f"Title {video_id}",
        "Test Channel",
        duration=120,
        channel_id="UCtest",
    )
    if status != "pending":
        store.update_status(video_id, status, profile_id=profile_id)
    if category:
        child.set_video_category(video_id, category)


def test_contract_routes_are_registered(app):
    # Newer FastAPI versions wrap included routers lazily; OpenAPI exposes the
    # effective paths without relying on that version-specific route wrapper.
    paths = app.openapi()["paths"]
    assert "get" in paths["/api/v1/admin/snapshot"]
    assert "post" in paths["/api/v1/admin/profiles/{profile_id}/videos/{video_id}/status"]
    assert "post" in paths["/api/v1/admin/profiles/{profile_id}/channels"]
    assert "delete" in paths["/api/v1/admin/devices/{device_id}"]


def test_admin_auth_and_no_cookie_fallback(client, store):
    child_token, _ = store.create_device_token("default", "TV")
    assert client.get("/api/v1/admin/snapshot").status_code == 401
    assert client.get("/api/v1/admin/snapshot", headers=_auth("wrong")).status_code == 401
    assert client.get("/api/v1/admin/snapshot", headers=_auth(child_token)).status_code == 401
    assert client.get(
        "/api/v1/admin/snapshot", headers={"Authorization": "Basic not-a-bearer-token"}
    ).status_code == 401

    _cookie_login(client)
    assert client.get("/api/v1/me").status_code == 200
    assert client.get("/api/v1/admin/snapshot").status_code == 401
    assert client.get("/api/v1/admin/snapshot", headers=_auth("wrong")).status_code == 401
    assert client.get("/api/v1/admin/snapshot", headers=_auth()).status_code == 200


def test_admin_token_is_not_a_child_credential(client, store):
    child_token, _ = store.create_device_token("default", "TV")
    assert client.get("/api/v1/me", headers=_auth(child_token)).status_code == 200
    assert client.get("/api/v1/me", headers=_auth()).status_code == 401

    # Existing public discovery remains public; protected child routes reject
    # the dedicated admin credential rather than trying it as a device token.
    assert client.get("/api/v1/info").status_code == 200
    _cookie_login(client)
    assert client.get("/api/v1/me", headers=_auth()).status_code == 401


def test_admin_token_is_not_logged(client, caplog):
    caplog.set_level(logging.DEBUG)
    response = client.get("/api/v1/admin/snapshot", headers=_auth())
    assert response.status_code == 200
    assert ADMIN_TOKEN not in caplog.text


def test_snapshot_shape_and_no_secret_leakage(client, store):
    _add_video(store, "default", VID_PENDING)
    _add_video(store, "default", VID_APPROVED, status="approved", category="edu")
    _add_video(store, "bob", VID_BOB)
    ChildStore(store, "default").add_channel(
        "Allowed Channel", "allowed", channel_id="UCallowed", handle="@allowed", category="edu"
    )
    ChildStore(store, "default").add_channel("Blocked Channel", "blocked")
    store.set_setting("session_secret", "global-session-secret")
    store.set_setting("api_secret", "global-api-secret")
    ChildStore(store, "default").set_setting("daily_limit_minutes", "60")
    ChildStore(store, "default").set_setting("shorts_enabled", "true")
    ChildStore(store, "default").set_setting("profile_secret", "profile-secret")
    token, _ = store.create_device_token("default", "TV")
    token_hash = hashlib.sha256(token.encode()).hexdigest()

    response = client.get("/api/v1/admin/snapshot", headers=_auth())
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"server", "profiles", "pending_requests"}
    assert set(body["server"]) == {"name", "app", "version", "local_playback"}
    assert body["server"]["name"] == "TubeTamer"
    assert body["server"]["app"] == "tubetamer"
    assert body["server"]["local_playback"] is True
    assert body["server"]["version"]

    profiles = {profile["id"]: profile for profile in body["profiles"]}
    assert set(profiles) == {"default", "bob"}
    expected_profile_keys = {
        "id", "display_name", "has_pin", "stats", "pending_requests", "channels", "devices", "settings",
        "shorts_enabled", "time",
    }
    for profile in profiles.values():
        assert set(profile) == expected_profile_keys
        assert "pin" not in profile
        assert all("token_hash" not in device for device in profile["devices"])
    assert profiles["default"]["has_pin"] is True
    assert profiles["default"]["stats"]["total"] == 2
    assert profiles["default"]["stats"]["pending"] == 1
    assert profiles["default"]["stats"]["approved"] == 1
    assert [row["video_id"] for row in profiles["default"]["pending_requests"]] == [VID_PENDING]
    assert {row["video_id"] for row in body["pending_requests"]} == {VID_PENDING, VID_BOB}
    assert {row["profile_id"] for row in body["pending_requests"]} == {"default", "bob"}
    assert profiles["default"]["settings"]["daily_limit_minutes"] == "60"
    assert profiles["default"]["shorts_enabled"] is True
    assert profiles["default"]["time"]["allowed"] is True
    assert profiles["default"]["time"]["exceeded"] is False
    assert profiles["default"]["time"]["daily"]["limit_min"] == 60
    assert profiles["bob"]["time"]["daily"] is None
    assert "session_secret" not in profiles["default"]["settings"]
    assert "api_secret" not in profiles["default"]["settings"]
    assert "profile_secret" not in profiles["default"]["settings"]
    assert {channel["status"] for channel in profiles["default"]["channels"]} == {"allowed", "blocked"}
    assert len(profiles["default"]["devices"]) == 1

    # Check both the structured fields and the serialized response: no raw PIN,
    # bearer token, token hash, admin credential, or session secret may leak.
    for secret in (PIN, OTHER_PIN, token, token_hash, ADMIN_TOKEN,
                   "global-session-secret", "global-api-secret", "profile-secret"):
        assert secret not in response.text


def test_snapshot_time_status_exposes_ha_booleans(client, monkeypatch):
    monkeypatch.setattr(api_admin, "get_category_time_info", lambda **_: None)
    monkeypatch.setattr(
        api_admin, "get_time_limit_info", lambda **_: {"exceeded": True}
    )
    monkeypatch.setattr(
        api_admin, "get_schedule_info", lambda **_: {"allowed": False}
    )
    monkeypatch.setattr(api_admin, "get_next_start_time", lambda **_: "tomorrow")

    response = client.get("/api/v1/admin/snapshot", headers=_auth())
    assert response.status_code == 200, response.text
    profile = response.json()["profiles"][0]
    assert profile["time"]["allowed"] is False
    assert profile["time"]["exceeded"] is True
    assert profile["time"]["next_start"] == "tomorrow"


def test_video_status_actions_callbacks_and_cache_invalidation(client, store):
    _add_video(store, "default", VID_PENDING)
    download = AsyncMock()
    delete = AsyncMock()
    client.app.state.download_on_approve = download
    client.app.state.delete_on_revoke = delete
    client.app.state.catalog_cache_times["default"] = 123.0
    path = f"/api/v1/admin/profiles/default/videos/{VID_PENDING}/status"

    response = client.post(path, json={"status": "approved", "category": "edu"}, headers=_auth())
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"
    assert response.json()["category"] == "edu"
    assert store.get_video(VID_PENDING, profile_id="default")["status"] == "approved"
    assert store.get_video(VID_PENDING, profile_id="default")["category"] == "edu"
    download.assert_awaited_once_with(VID_PENDING, "default")
    assert client.app.state.catalog_cache_times["default"] == 0.0

    response = client.post(path, json={"status": "denied"}, headers=_auth())
    assert response.status_code == 200, response.text
    assert store.get_video(VID_PENDING, profile_id="default")["status"] == "denied"
    delete.assert_awaited_once_with(VID_PENDING)

    response = client.post(path, json={"status": "pending"}, headers=_auth())
    assert response.status_code == 200, response.text
    assert store.get_video(VID_PENDING, profile_id="default")["status"] == "pending"
    assert delete.await_count == 1

    response = client.post(path, json={"status": "approved"}, headers=_auth())
    assert response.status_code == 200, response.text
    assert download.await_count == 2


def test_video_status_rejects_invalid_body_and_missing_rows(client, store):
    _add_video(store, "default", VID_PENDING)
    path = f"/api/v1/admin/profiles/default/videos/{VID_PENDING}/status"
    response = client.post(path, json={"status": "approved", "category": "other"}, headers=_auth())
    assert response.status_code == 422
    assert store.get_video(VID_PENDING, profile_id="default")["status"] == "pending"
    assert client.post(
        "/api/v1/admin/profiles/missing/videos/abcdefghijk/status",
        json={"status": "approved"}, headers=_auth(),
    ).status_code == 404
    assert client.post(
        "/api/v1/admin/profiles/default/videos/abcdefghijk/status",
        json={"status": "approved"}, headers=_auth(),
    ).status_code == 404


def test_revoked_file_is_kept_while_another_profile_approves_it(client, store):
    _add_video(store, "default", VID_PENDING)
    _add_video(store, "bob", VID_PENDING, status="approved")
    store.update_status(VID_PENDING, "approved", profile_id="default")
    delete = AsyncMock()
    client.app.state.delete_on_revoke = delete

    response = client.post(
        f"/api/v1/admin/profiles/default/videos/{VID_PENDING}/status",
        json={"status": "denied"}, headers=_auth(),
    )
    assert response.status_code == 200
    delete.assert_not_awaited()
    response = client.post(
        f"/api/v1/admin/profiles/bob/videos/{VID_PENDING}/status",
        json={"status": "denied"}, headers=_auth(),
    )
    assert response.status_code == 200
    delete.assert_awaited_once_with(VID_PENDING)


def test_channel_action_updates_status_and_preserves_optional_fields(client, store, monkeypatch):
    calls = []

    def fake_invalidate_channel(state, profile_id=""):
        calls.append(profile_id)

    monkeypatch.setattr(api_admin, "invalidate_channel_cache", fake_invalidate_channel)
    path = "/api/v1/admin/profiles/default/channels"
    response = client.post(path, json={
        "name": "New Channel", "status": "allowed", "channel_id": "UCnew",
        "handle": "@new", "category": "edu",
    }, headers=_auth())
    assert response.status_code == 200, response.text
    assert ("New Channel", "UCnew", "@new", "edu") in store.get_channels_with_ids(
        "allowed", profile_id="default"
    )

    response = client.post(path, json={"name": "New Channel", "status": "blocked"}, headers=_auth())
    assert response.status_code == 200, response.text
    assert ("New Channel", "UCnew", "@new", "edu") in store.get_channels_with_ids(
        "blocked", profile_id="default"
    )
    assert calls == ["default", "default"]
    assert client.post(path, json={"name": "New Channel", "status": "invalid"}, headers=_auth()).status_code == 422


def test_device_revoke_action(client, store):
    token, _ = store.create_device_token("default", "TV")
    device = store.list_device_tokens(profile_id="default")[0]
    path = f"/api/v1/admin/devices/{device['id']}"

    assert client.request("DELETE", path).status_code == 401
    assert store.resolve_device_token(token) is not None
    response = client.request("DELETE", path, headers=_auth())
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "device_id": device["id"]}
    assert store.resolve_device_token(token) is None
    assert client.request("DELETE", path, headers=_auth()).status_code == 404


def test_action_works_with_embedded_app_without_cache_initialization(store):
    _add_video(store, "default", VID_PENDING)
    app = FastAPI()
    app.state.video_store = store
    app.state.homeassistant_config = HomeAssistantConfig(admin_token=ADMIN_TOKEN)
    app.include_router(admin_router)
    client = AppClient(app, raise_server_exceptions=False)
    response = client.post(
        f"/api/v1/admin/profiles/default/videos/{VID_PENDING}/status",
        json={"status": "approved"}, headers=_auth(),
    )
    assert response.status_code == 200, response.text


def test_homeassistant_config_yaml_env_and_repr(tmp_path, monkeypatch):
    monkeypatch.setenv("BRG_HA_ADMIN_TOKEN", "env-secret")
    monkeypatch.delenv("BRG_TELEGRAM_API_URL", raising=False)
    config_file = tmp_path / "config.yaml"
    config_file.write_text("homeassistant:\n  admin_token: yaml-secret\n", encoding="utf-8")
    cfg = Config.from_yaml(config_file)
    assert cfg.homeassistant.admin_token == "yaml-secret"
    assert "yaml-secret" not in repr(cfg)
    assert "yaml-secret" not in repr(cfg.homeassistant)

    config_file.write_text("homeassistant: {}\n", encoding="utf-8")
    assert Config.from_yaml(config_file).homeassistant.admin_token == "env-secret"
    assert Config.from_env().homeassistant.admin_token == "env-secret"
