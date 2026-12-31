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


def test_channel_remove_contract_documents_canonical_id_and_aliases(app):
    openapi = app.openapi()
    operation = openapi["paths"]["/api/v1/admin/profiles/{profile_id}/channels"]["delete"]
    description = operation.get("description", "")
    assert "channel_id" in description
    assert "supported aliases" in description
    assert all(alias in description for alias in ("name", "channel", "handle"))
    properties = openapi["components"]["schemas"]["ChannelRemoveBody"]["properties"]
    assert {"channel_id", "name", "channel", "handle"} <= set(properties)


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


def test_admin_401_retains_security_headers(client):
    authorized = client.get("/api/v1/admin/snapshot", headers=_auth())
    assert authorized.status_code == 200, authorized.text

    for headers in ({}, _auth("wrong")):
        response = client.get("/api/v1/admin/snapshot", headers=headers)
        assert response.status_code == 401, response.text
        for name in (
            "x-content-type-options",
            "x-frame-options",
            "referrer-policy",
            "content-security-policy",
        ):
            assert authorized.headers[name]
            assert response.headers.get(name) == authorized.headers[name], name


def test_admin_auth_never_resolves_child_tokens(client, store, monkeypatch):
    child_token, _ = store.create_device_token("default", "TV")
    original_resolve = store.resolve_device_token
    resolved = []

    def tracking_resolve(token):
        resolved.append(token)
        return original_resolve(token)

    monkeypatch.setattr(store, "resolve_device_token", tracking_resolve)
    _cookie_login(client)
    for headers in ({}, _auth("wrong"), _auth(child_token)):
        assert client.get("/api/v1/admin/snapshot", headers=headers).status_code == 401
    assert client.get("/api/v1/admin/snapshot", headers=_auth()).status_code == 200
    assert resolved == []


def test_embedded_admin_401_has_security_headers(store):
    app = FastAPI()
    app.state.homeassistant_config = HomeAssistantConfig(admin_token=ADMIN_TOKEN)
    app.include_router(admin_router)
    client = AppClient(app, raise_server_exceptions=False)

    response = client.get("/api/v1/admin/snapshot")
    assert response.status_code == 401, response.text
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "default-src 'self'" in response.headers["content-security-policy"]


def test_admin_token_is_not_a_child_credential(client, store):
    child_token, _ = store.create_device_token("default", "TV")
    assert client.get("/api/v1/me", headers=_auth(child_token)).status_code == 200
    assert client.get("/api/v1/me", headers=_auth()).status_code == 401

    # Existing public discovery remains public; protected child routes reject
    # the dedicated admin credential rather than trying it as a device token.
    assert client.get("/api/v1/info").status_code == 200
    _cookie_login(client)
    assert client.get("/api/v1/me", headers=_auth()).status_code == 401


def test_admin_token_child_route_401_has_security_headers_without_fallback(
    client, store, monkeypatch
):
    child_token, _ = store.create_device_token("default", "TV")
    original_resolve = store.resolve_device_token
    resolved = []

    def tracking_resolve(token):
        resolved.append(token)
        return original_resolve(token)

    monkeypatch.setattr(store, "resolve_device_token", tracking_resolve)
    authorized = client.get("/api/v1/time", headers=_auth(child_token))
    assert authorized.status_code == 200, authorized.text
    _cookie_login(client)
    resolved.clear()

    response = client.get("/api/v1/time", headers=_auth())

    assert response.status_code == 401, response.text
    for name in (
        "x-content-type-options",
        "x-frame-options",
        "referrer-policy",
        "content-security-policy",
    ):
        assert response.headers.get(name) == authorized.headers[name], name
    assert resolved == []


@pytest.mark.parametrize("headers", [{}, _auth("wrong")], ids=["missing", "invalid-device"])
def test_child_route_auth_401_retains_security_headers(client, headers):
    authorized = client.get("/api/v1/admin/snapshot", headers=_auth())
    assert authorized.status_code == 200

    response = client.get("/api/v1/time", headers=headers)

    assert response.status_code == 401, response.text
    for name in (
        "x-content-type-options",
        "x-frame-options",
        "referrer-policy",
        "content-security-policy",
    ):
        assert response.headers.get(name) == authorized.headers[name], name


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
    ChildStore(store, "default").set_setting("autoload_enabled", "true")
    ChildStore(store, "bob").set_setting("shorts_enabled", "false")
    ChildStore(store, "bob").set_setting("autoload_enabled", "false")
    ChildStore(store, "default").set_setting("profile_secret", "profile-secret")
    client.app.state.youtube_config.metadata_lang = "global-file-config"
    store.update_profile_avatar("default", icon="🦊", color="#f4a0b0")
    store.update_profile_avatar("bob", icon="🚀", color="#8ec5e8")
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
        "id", "display_name", "has_pin", "avatar_icon", "avatar_color", "stats", "pending_requests", "channels", "devices", "settings",
        "shorts_enabled", "autoload_enabled", "time",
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
    assert profiles["default"]["autoload_enabled"] is True
    assert profiles["bob"]["shorts_enabled"] is False
    assert profiles["bob"]["autoload_enabled"] is False
    assert profiles["default"]["avatar_icon"] == "🦊"
    assert profiles["default"]["avatar_color"] == "#f4a0b0"
    assert profiles["bob"]["avatar_icon"] == "🚀"
    assert profiles["bob"]["avatar_color"] == "#8ec5e8"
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
                   "global-session-secret", "global-api-secret", "profile-secret",
                   "global-file-config"):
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


@pytest.mark.parametrize(
    ("initial_status", "requested_status"),
    [("pending", "approved"), ("approved", "denied")],
)
def test_video_status_rejects_malformed_id_without_side_effects(
    client, store, initial_status, requested_status
):
    video_id = "bad"
    _add_video(store, "default", video_id, status=initial_status, category="fun")
    download = AsyncMock()
    delete = AsyncMock()
    client.app.state.download_on_approve = download
    client.app.state.delete_on_revoke = delete
    client.app.state.catalog_cache_times["default"] = 123.0

    response = client.post(
        f"/api/v1/admin/profiles/default/videos/{video_id}/status",
        json={"status": requested_status, "category": "edu"},
        headers=_auth(),
    )

    assert response.status_code == 400, response.text
    assert response.json() == {"error": "invalid_video_id"}
    video = store.get_video(video_id, profile_id="default")
    assert video["status"] == initial_status
    assert video["category"] == "fun"
    assert client.app.state.catalog_cache_times["default"] == 123.0
    download.assert_not_awaited()
    delete.assert_not_awaited()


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


def test_profile_crud_pin_is_write_only_and_revokes_devices(client, store):
    created = client.post(
        "/api/v1/admin/profiles",
        json={"display_name": "Charlie", "pin": "2468"}, headers=_auth(),
    )
    assert created.status_code == 200, created.text
    assert created.json()["profile"]["id"] == "charlie"
    assert created.json()["profile"]["has_pin"] is True
    assert "2468" not in created.text
    assert "pin" not in created.json()["profile"]

    token, _ = store.create_device_token("charlie", "TV")
    renamed = client.request(
        "PATCH", "/api/v1/admin/profiles/charlie",
        json={"display_name": "Charlie Renamed"}, headers=_auth(),
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["profile"]["display_name"] == "Charlie Renamed"
    # Rename alone does not revoke a device.
    assert store.resolve_device_token(token) is not None

    changed = client.request(
        "PUT", "/api/v1/admin/profiles/charlie/pin",
        json={"pin": "1357"}, headers=_auth(),
    )
    assert changed.status_code == 200, changed.text
    assert changed.json() == {"ok": True, "profile_id": "charlie", "has_pin": True}
    assert "1357" not in changed.text and "2468" not in changed.text
    assert store.resolve_device_token(token) is None

    cleared = client.request("DELETE", "/api/v1/admin/profiles/charlie/pin", headers=_auth())
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["has_pin"] is False
    assert "1357" not in cleared.text

    invalid = client.request(
        "PUT", "/api/v1/admin/profiles/charlie/pin",
        json={"pin": "not-a-pin-secret"}, headers=_auth(),
    )
    assert invalid.status_code == 400
    assert "not-a-pin-secret" not in invalid.text
    assert store.get_profile("charlie")["pin"] == ""


def test_profile_create_supports_avatar_names_without_pin_leak(client, store):
    created = client.post(
        "/api/v1/admin/profiles",
        json={
            "display_name": "Charlie",
            "pin": "2468",
            "avatar_icon": "🦊",
            "avatar_color": "#f4a0b0",
        },
        headers=_auth(),
    )
    assert created.status_code == 200, created.text
    profile = created.json()["profile"]
    assert profile["avatar_icon"] == "🦊"
    assert profile["avatar_color"] == "#f4a0b0"
    assert "pin" not in profile
    assert "2468" not in created.text
    assert store.get_profile("charlie")["avatar_icon"] == "🦊"
    assert store.get_profile("charlie")["avatar_color"] == "#f4a0b0"

    aliased = client.post(
        "/api/v1/admin/profiles",
        json={"display_name": "Dana", "icon": "🚀", "color": "#8ec5e8"},
        headers=_auth(),
    )
    assert aliased.status_code == 200, aliased.text
    assert aliased.json()["profile"]["avatar_icon"] == "🚀"
    assert aliased.json()["profile"]["avatar_color"] == "#8ec5e8"
    assert store.get_profile("dana")["avatar_icon"] == "🚀"
    assert store.get_profile("dana")["avatar_color"] == "#8ec5e8"


def test_admin_avatar_route_is_partial_profile_scoped_and_keeps_devices(client, store):
    store.update_profile_avatar("default", icon="🐱", color="#a8d8a8")
    store.update_profile_avatar("bob", icon="🐶", color="#90d4d4")
    default_token, _ = store.create_device_token("default", "Default TV")
    bob_token, _ = store.create_device_token("bob", "Bob TV")

    response = client.request(
        "PATCH",
        "/api/v1/admin/profiles/default/avatar",
        json={"avatar_icon": "🦊"},
        headers=_auth(),
    )

    assert response.status_code == 200, response.text
    profile = response.json()["profile"]
    assert profile["avatar_icon"] == "🦊"
    assert profile["avatar_color"] == "#a8d8a8"
    assert "pin" not in profile
    assert PIN not in response.text and OTHER_PIN not in response.text
    assert store.get_profile("default")["avatar_icon"] == "🦊"
    assert store.get_profile("default")["avatar_color"] == "#a8d8a8"
    assert store.get_profile("bob")["avatar_icon"] == "🐶"
    assert store.get_profile("bob")["avatar_color"] == "#90d4d4"
    assert store.resolve_device_token(default_token) is not None
    assert store.resolve_device_token(bob_token) is not None


@pytest.mark.parametrize(
    ("method", "path"),
    (
        ("PATCH", "/api/v1/admin/profiles/default"),
        ("POST", "/api/v1/admin/profiles/default/rename"),
    ),
)
def test_profile_update_supports_avatar_aliases_and_clear_semantics(
    client, store, method, path
):
    store.update_profile_avatar("default", icon="🐱", color="#a8d8a8")
    token, _ = store.create_device_token("default", "TV")

    response = client.request(
        method, path, json={"icon": "🦊", "color": None}, headers=_auth()
    )
    assert response.status_code == 200, response.text
    assert response.json()["profile"]["avatar_icon"] == "🦊"
    assert response.json()["profile"]["avatar_color"] == ""
    assert store.get_profile("default")["avatar_icon"] == "🦊"
    assert store.get_profile("default")["avatar_color"] == ""
    assert store.resolve_device_token(token) is not None

    store.update_profile_avatar("default", color="#f4a0b0")
    response = client.request(
        method, path, json={"avatar_icon": "🚀"}, headers=_auth()
    )
    assert response.status_code == 200, response.text
    assert response.json()["profile"]["avatar_icon"] == "🚀"
    assert response.json()["profile"]["avatar_color"] == "#f4a0b0"

    response = client.request(
        method, path, json={"avatar_color": ""}, headers=_auth()
    )
    assert response.status_code == 200, response.text
    assert response.json()["profile"]["avatar_icon"] == "🚀"
    assert response.json()["profile"]["avatar_color"] == ""
    assert store.resolve_device_token(token) is not None
    assert PIN not in response.text


def test_profile_create_avatar_omitted_empty_and_null(client, store):
    cases = (
        ("omitted", {}, ""),
        ("empty", {"avatar_icon": "", "avatar_color": ""}, ""),
        ("null", {"avatar_icon": None, "avatar_color": None}, ""),
    )
    for profile_id, avatar, expected in cases:
        response = client.post(
            "/api/v1/admin/profiles",
            json={"display_name": profile_id, **avatar},
            headers=_auth(),
        )
        assert response.status_code == 200, response.text
        profile = response.json()["profile"]
        assert profile["avatar_icon"] == expected
        assert profile["avatar_color"] == expected
        stored = store.get_profile(profile_id)
        assert (stored["avatar_icon"] or "") == expected
        assert (stored["avatar_color"] or "") == expected


def test_admin_avatar_validation_is_atomic_and_keeps_devices(client, store):
    store.update_profile_avatar("default", icon="🐱", color="#a8d8a8")
    token, _ = store.create_device_token("default", "TV")
    checks = (
        ({"avatar_icon": "not-allowed"}, "invalid_avatar_icon"),
        ({"avatar_color": "#ffffff"}, "invalid_avatar_color"),
        ({"avatar_icon": 1}, "invalid_avatar_icon"),
        ({"avatar_color": True}, "invalid_avatar_color"),
        ({"avatar_icon": "🦊", "icon": "🚀"}, "invalid_avatar_icon"),
    )
    for payload, error in checks:
        response = client.request(
            "PATCH",
            "/api/v1/admin/profiles/default/avatar",
            json=payload,
            headers=_auth(),
        )
        assert response.status_code == 400, response.text
        assert response.json() == {"error": error}
        assert store.get_profile("default")["avatar_icon"] == "🐱"
        assert store.get_profile("default")["avatar_color"] == "#a8d8a8"
        assert store.resolve_device_token(token) is not None

    response = client.request(
        "PATCH",
        "/api/v1/admin/profiles/default",
        json={"display_name": "Should Not Rename", "avatar_icon": "bad"},
        headers=_auth(),
    )
    assert response.status_code == 400
    assert store.get_profile("default")["display_name"] == "Alice"

    created = client.post(
        "/api/v1/admin/profiles",
        json={"display_name": "Invalid", "pin": "2468", "avatar_color": "#ffffff"},
        headers=_auth(),
    )
    assert created.status_code == 400
    assert store.get_profile("invalid") is None
    assert "2468" not in created.text


def test_pin_routes_set_and_clear_revoke_devices_without_leaking(client, store):
    path = "/api/v1/admin/profiles/default/pin"
    other_token, _ = store.create_device_token("bob", "Other TV")

    for method, secret in (("PUT", "2468"), ("POST", "1357")):
        token, _ = store.create_device_token("default", "TV")
        response = client.request(
            method, path, json={"pin": secret}, headers=_auth()
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "ok": True, "profile_id": "default", "has_pin": True,
        }
        assert "pin" not in response.json()
        assert secret not in response.text
        assert store.get_profile("default")["pin"] == secret
        assert store.resolve_device_token(token) is None
        assert store.resolve_device_token(other_token) is not None

    token, _ = store.create_device_token("default", "TV")
    cleared = client.request("DELETE", path, headers=_auth())
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {
        "ok": True, "profile_id": "default", "has_pin": False,
    }
    assert "pin" not in cleared.json()
    assert "1357" not in cleared.text
    assert store.get_profile("default")["pin"] == ""
    assert store.resolve_device_token(token) is None
    assert store.resolve_device_token(other_token) is not None


@pytest.mark.parametrize(
    ("method", "path"),
    (
        ("PATCH", "/api/v1/admin/profiles/default"),
        ("POST", "/api/v1/admin/profiles/default/rename"),
    ),
)
def test_profile_update_pin_paths_keep_write_only_and_revoke(
    client, store, method, path
):
    for secret, has_pin in (("2468", True), ("", False)):
        token, _ = store.create_device_token("default", "TV")
        response = client.request(
            method,
            path,
            json={"display_name": "Alice Renamed", "pin": secret},
            headers=_auth(),
        )
        assert response.status_code == 200, response.text
        profile = response.json()["profile"]
        assert profile["has_pin"] is has_pin
        assert "pin" not in profile
        if secret:
            assert secret not in response.text
        assert store.get_profile("default")["pin"] == secret
        assert store.resolve_device_token(token) is None

    # A rename without a PIN is not a PIN change and must not sign devices out.
    token, _ = store.create_device_token("default", "TV")
    renamed = client.request(
        method,
        path,
        json={"display_name": "Alice Final"},
        headers=_auth(),
    )
    assert renamed.status_code == 200, renamed.text
    assert "pin" not in renamed.json()["profile"]
    assert store.resolve_device_token(token) is not None


@pytest.mark.parametrize(
    ("method", "path"),
    (
        ("POST", "/api/v1/admin/profiles/default/pin"),
        ("PATCH", "/api/v1/admin/profiles/default"),
        ("POST", "/api/v1/admin/profiles/default/rename"),
    ),
)
def test_pin_validation_errors_do_not_echo_secrets(
    client, store, method, path
):
    token, _ = store.create_device_token("default", "TV")
    secret = "not-a-pin-secret"
    response = client.request(
        method, path, json={"pin": secret}, headers=_auth()
    )
    assert response.status_code == 400, response.text
    assert secret not in response.text
    assert store.get_profile("default")["pin"] == PIN
    assert store.resolve_device_token(token) is not None


def test_invalid_pin_requests_preserve_profile_and_devices(client, store):
    created = client.post(
        "/api/v1/admin/profiles",
        json={"display_name": "Charlie", "pin": "2468"}, headers=_auth(),
    )
    assert created.status_code == 200, created.text
    token, _ = store.create_device_token("charlie", "TV")
    secret = "not-a-pin-secret"

    for payload in ({"pin": secret}, {"pin": 1234}, {"pin": [secret]}):
        response = client.request(
            "PUT", "/api/v1/admin/profiles/charlie/pin",
            json=payload, headers=_auth(),
        )
        assert response.status_code == 400, response.text
        assert secret not in response.text
        assert store.get_profile("charlie")["pin"] == "2468"
        assert store.resolve_device_token(token) is not None

    malformed = client.request(
        "PUT", "/api/v1/admin/profiles/charlie/pin",
        content='{"pin":"not-a-pin-secret"',
        headers={**_auth(), "Content-Type": "application/json"},
    )
    assert malformed.status_code == 400, malformed.text
    assert secret not in malformed.text
    assert store.get_profile("charlie")["pin"] == "2468"
    assert store.resolve_device_token(token) is not None


def test_profile_delete_cascades_and_drops_caches(client, store):
    created = client.post(
        "/api/v1/admin/profiles",
        json={"profile_id": "delete-me", "display_name": "Delete Me", "pin": "1234"},
        headers=_auth(),
    )
    assert created.status_code == 200, created.text
    child = ChildStore(store, "delete-me")
    child.add_video("delvid12345", "Deleted video", "Deleted channel")
    child.add_channel("Deleted channel", "allowed")
    store.set_setting("delete-me:private_setting", "value")
    token, _ = store.create_device_token("delete-me", "TV")
    assert store.resolve_device_token(token) is not None
    client.app.state.catalog_caches["delete-me"] = {"stale": True}
    client.app.state.channel_caches["delete-me"] = {"updated_at": 123.0}
    client.app.state.catalog_cache_times["delete-me"] = 123.0

    response = client.request("DELETE", "/api/v1/admin/profiles/delete-me", headers=_auth())
    assert response.status_code == 200, response.text
    assert response.json()["deleted"] is True
    assert store.get_profile("delete-me") is None
    assert store.get_video("delvid12345", profile_id="delete-me") is None
    assert store.get_channels("allowed", profile_id="delete-me") == []
    assert store.list_device_tokens(profile_id="delete-me") == []
    assert store.get_setting("delete-me:private_setting", "") == ""
    assert "delete-me" not in client.app.state.catalog_caches
    assert "delete-me" not in client.app.state.channel_caches
    assert "delete-me" not in client.app.state.catalog_cache_times


def test_profile_delete_only_invalidates_target_caches(client, store):
    state = client.app.state
    state.catalog_caches["bob"] = {"stale": True}
    state.catalog_cache_times["bob"] = 123.0
    state.channel_caches["bob"] = {"updated_at": 123.0}
    state.catalog_caches["default"] = {"stale": True}
    state.catalog_cache_times["default"] = 456.0
    state.channel_caches["default"] = {"updated_at": 456.0}
    state.word_filter_cache = ["cached-pattern"]

    response = client.request("DELETE", "/api/v1/admin/profiles/bob", headers=_auth())

    assert response.status_code == 200, response.text
    assert "bob" not in state.catalog_caches
    assert "bob" not in state.catalog_cache_times
    assert "bob" not in state.channel_caches
    assert state.catalog_caches["default"] == {"stale": True}
    assert state.catalog_cache_times["default"] == 456.0
    assert state.channel_caches["default"]["updated_at"] == 456.0
    assert state.word_filter_cache == ["cached-pattern"]


def test_default_profile_delete_removes_legacy_settings_on_recreate(client, store):
    store.set_setting("daily_limit_minutes", "30")
    store.set_setting("sat_schedule_start", "10:00")
    store.set_setting("legacy_custom", "old")
    store.set_setting("default:daily_limit_minutes", "45")
    store.set_setting("bob:daily_limit_minutes", "60")
    store.set_setting("session_secret", "keep-session")
    store.set_setting("api_secret", "keep-api")
    store.set_setting("last_notified_version", "keep-version")

    deleted = client.request("DELETE", "/api/v1/admin/profiles/default", headers=_auth())
    assert deleted.status_code == 200, deleted.text
    recreated = client.post(
        "/api/v1/admin/profiles",
        json={"profile_id": "default", "display_name": "Alice Again"},
        headers=_auth(),
    )
    assert recreated.status_code == 200, recreated.text

    default = ChildStore(store, "default")
    assert default.get_setting("daily_limit_minutes", "") == ""
    assert default.get_setting("sat_schedule_start", "") == ""
    assert default.get_setting("legacy_custom", "") == ""
    assert store.get_setting("bob:daily_limit_minutes", "") == "60"
    assert store.get_setting("session_secret", "") == "keep-session"
    assert store.get_setting("api_secret", "") == "keep-api"
    assert store.get_setting("last_notified_version", "") == "keep-version"


def test_global_word_filters_and_cache_invalidation(client, store):
    client.app.state.catalog_cache_times["default"] = 123.0
    client.app.state.word_filter_cache = ["cached-pattern"]
    response = client.post(
        "/api/v1/admin/word-filters", json={"word": "Bad Word"}, headers=_auth()
    )
    assert response.status_code == 200, response.text
    assert response.json()["added"] is True
    assert response.json()["word_filters"] == ["bad word"]
    assert client.app.state.catalog_cache_times["default"] == 0.0
    assert client.app.state.word_filter_cache is None

    duplicate = client.post(
        "/api/v1/admin/word-filters", json={"word": "bad word"}, headers=_auth()
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["added"] is False
    listed = client.get("/api/v1/admin/word-filters", headers=_auth())
    assert listed.json()["word_filters"] == ["bad word"]
    # The table is global; there is no profile-specific filter list.
    assert store.get_word_filters() == ["bad word"]

    removed = client.request(
        "DELETE", "/api/v1/admin/word-filters", json={"word": "BAD WORD"}, headers=_auth()
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["word_filters"] == []
    assert client.request(
        "DELETE", "/api/v1/admin/word-filters/bad%20word", headers=_auth()
    ).status_code == 404


def test_word_filter_route_contract_is_documented(app):
    paths = app.openapi()["paths"]
    operations = (
        ("get", "/api/v1/admin/word-filters", "/api/v1/admin/filters"),
        ("post", "/api/v1/admin/word-filters", "/api/v1/admin/filters"),
        ("delete", "/api/v1/admin/word-filters", "/api/v1/admin/filters"),
        ("delete", "/api/v1/admin/word-filters/{word}", "/api/v1/admin/filters/{word}"),
        ("post", "/api/v1/admin/word-filters/remove", "/api/v1/admin/filters/remove"),
    )
    for method, canonical, alias in operations:
        for path in (canonical, alias):
            operation = paths.get(path, {}).get(method, {})
            description = operation.get("description") or ""
            assert "supported alias" in description, (method, path, description)
            assert "/word-filters" in description
            assert "/filters" in description


@pytest.mark.parametrize("base", ("word-filters", "filters"))
@pytest.mark.parametrize("remove_style", ("body", "path", "action"))
def test_word_filter_operations_and_cache_invalidation(client, store, base, remove_style):
    prefix = f"/api/v1/admin/{base}"
    state = client.app.state
    state.catalog_cache_times["default"] = 123.0
    state.word_filter_cache = ["cached-pattern"]

    listed = client.get(prefix, headers=_auth())
    assert listed.status_code == 200, listed.text
    assert listed.json()["word_filters"] == []

    added = client.post(prefix, json={"word": "Bad Word"}, headers=_auth())
    assert added.status_code == 200, added.text
    assert added.json()["added"] is True
    assert added.json()["word_filters"] == ["bad word"]
    assert store.get_word_filters() == ["bad word"]
    assert state.catalog_cache_times["default"] == 0.0
    assert state.word_filter_cache is None

    listed = client.get(prefix, headers=_auth())
    assert listed.status_code == 200, listed.text
    assert listed.json()["word_filters"] == ["bad word"]

    state.catalog_cache_times["default"] = 123.0
    state.word_filter_cache = ["cached-pattern"]
    if remove_style == "body":
        removed = client.request(
            "DELETE", prefix, json={"word": "BAD WORD"}, headers=_auth()
        )
    elif remove_style == "path":
        removed = client.request(
            "DELETE", f"{prefix}/bad%20word", headers=_auth()
        )
    else:
        removed = client.post(
            f"{prefix}/remove", json={"word": "BAD WORD"}, headers=_auth()
        )
    assert removed.status_code == 200, removed.text
    assert removed.json()["removed"] is True
    assert removed.json()["word_filters"] == []
    assert store.get_word_filters() == []
    assert state.catalog_cache_times["default"] == 0.0
    assert state.word_filter_cache is None


def test_all_word_filter_routes_require_dedicated_auth(client, store):
    child_token, _ = store.create_device_token("default", "TV")
    checks = (
        ("GET", "/api/v1/admin/word-filters", None),
        ("POST", "/api/v1/admin/word-filters", {"word": "blocked"}),
        ("DELETE", "/api/v1/admin/word-filters", {"word": "blocked"}),
        ("DELETE", "/api/v1/admin/word-filters/blocked", None),
        ("POST", "/api/v1/admin/word-filters/remove", {"word": "blocked"}),
        ("GET", "/api/v1/admin/filters", None),
        ("POST", "/api/v1/admin/filters", {"word": "blocked"}),
        ("DELETE", "/api/v1/admin/filters", {"word": "blocked"}),
        ("DELETE", "/api/v1/admin/filters/blocked", None),
        ("POST", "/api/v1/admin/filters/remove", {"word": "blocked"}),
    )
    for method, path, body in checks:
        kwargs = {"json": body} if body is not None else {}
        for headers in ({}, _auth(child_token)):
            response = client.request(method, path, headers=headers, **kwargs)
            assert response.status_code == 401, (method, path, response.text)

    _cookie_login(client)
    for method, path, body in checks:
        kwargs = {"json": body} if body is not None else {}
        response = client.request(method, path, **kwargs)
        assert response.status_code == 401, (method, path, response.text)
    assert store.get_word_filters() == []


def test_profile_settings_writes_and_shorts_cache_invalidation(client, store, monkeypatch):
    calls = []
    monkeypatch.setattr(
        api_admin, "invalidate_channel_cache",
        lambda state, profile_id="": calls.append(profile_id),
    )
    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/settings",
        json={"shorts_enabled": True, "autoload_enabled": True}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert response.json()["shorts_enabled"] is True
    assert response.json()["autoload_enabled"] is True
    child = ChildStore(store, "default")
    assert child.get_setting("shorts_enabled") == "true"
    assert child.get_setting("autoload_enabled") == "true"
    assert calls == ["default"]

    response = client.request(
        "PATCH", "/api/v1/admin/profiles/default/settings",
        json={"autoload_enabled": False}, headers=_auth(),
    )
    assert response.status_code == 200
    assert response.json()["autoload_enabled"] is False
    assert calls == ["default"]

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/settings",
        json={"shorts_enabled": None}, headers=_auth(),
    )
    assert response.status_code == 200
    assert child.get_setting("shorts_enabled") == ""


def test_time_writes_distinguish_global_off_from_day_off(client, store):
    child = ChildStore(store, "default")
    child.set_setting("daily_limit_minutes", "60")
    child.set_setting("mon_daily_limit_minutes", "30")

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={"daily_limit_minutes": "off"}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("daily_limit_minutes") == "0"
    assert child.get_setting("mon_daily_limit_minutes") == "30"

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time/mon",
        json={"daily_limit_minutes": "off"}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("mon_daily_limit_minutes") == ""
    assert child.get_setting("daily_limit_minutes") == "0"

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={"daily_limit_minutes": 60, "schedule_start": "8am", "schedule_end": "8pm"},
        headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("daily_limit_minutes") == "60"
    assert child.get_setting("edu_limit_minutes") == "0"
    assert child.get_setting("fun_limit_minutes") == "0"
    assert child.get_setting("schedule_start") == "08:00"
    assert child.get_setting("schedule_end") == "20:00"

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time/mon",
        json={"edu_limit_minutes": 20}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("mon_edu_limit_minutes") == "20"
    assert child.get_setting("mon_daily_limit_minutes") == "0"

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time/tue",
        json={"daily_limit_minutes": 0}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("tue_daily_limit_minutes") == ""

    child.set_setting("mon_schedule_start", "07:00")
    response = client.request(
        "POST", "/api/v1/admin/profiles/default/time/mon",
        json={"off": True}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("mon_schedule_start") == ""
    assert child.get_setting("mon_edu_limit_minutes") == ""
    assert child.get_setting("daily_limit_minutes") == "60"
    assert child.get_setting("schedule_start") == "08:00"

    # A body day is accepted too, and invalid equal schedules do not partially write.
    response = client.request(
        "POST", "/api/v1/admin/profiles/default/time",
        json={"day": "tue", "schedule_start": "09:00", "schedule_end": "09:00"},
        headers=_auth(),
    )
    assert response.status_code == 400
    assert child.get_setting("tue_schedule_start") == ""


def test_time_null_limit_clears_override_and_restores_default(client, store):
    child = ChildStore(store, "default")
    child.set_setting("daily_limit_minutes", "30")
    client.app.state.wl_config.daily_limit_minutes = 120

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={"daily_limit_minutes": None}, headers=_auth(),
    )

    assert response.status_code == 200, response.text
    assert child.get_setting("daily_limit_minutes", "") == ""
    assert "daily_limit_minutes" not in response.json()["settings"]
    status = client.get("/api/v1/admin/profiles/default/time", headers=_auth())
    assert status.status_code == 200, status.text
    assert status.json()["time"]["daily"]["limit_min"] == 120


@pytest.mark.parametrize("day", [None, "mon"], ids=["global", "day"])
def test_time_null_limit_with_positive_category_preserves_clear(client, store, day):
    child = ChildStore(store, "default")
    prefix = f"{day}_" if day else ""
    child.set_setting("daily_limit_minutes", "60")
    child.set_setting(f"{prefix}daily_limit_minutes", "30")
    path = "/api/v1/admin/profiles/default/time"
    if day:
        path += f"/{day}"

    response = client.request(
        "PUT", path,
        json={"daily_limit_minutes": None, "edu_limit_minutes": 20},
        headers=_auth(),
    )

    assert response.status_code == 200, response.text
    assert child.get_setting(f"{prefix}daily_limit_minutes", "") == ""
    assert child.get_setting(f"{prefix}edu_limit_minutes") == "20"
    if day:
        status = client.get(path, headers=_auth())
        assert status.status_code == 200, status.text
        assert "daily_limit_minutes" not in status.json()["overrides"]
        assert status.json()["effective"]["daily_limit_minutes"] == "60"
    else:
        assert "daily_limit_minutes" not in response.json()["settings"]


def test_time_null_category_with_positive_flat_rejects_fallback_conflict(client, store):
    child = ChildStore(store, "default")
    child.set_setting("daily_limit_minutes", "60")
    child.set_setting("edu_limit_minutes", "20")
    child.set_setting("fun_limit_minutes", "10")
    child.set_setting("mon_daily_limit_minutes", "30")
    child.set_setting("mon_edu_limit_minutes", "5")
    child.set_setting("mon_fun_limit_minutes", "7")
    keys = (
        "mon_daily_limit_minutes",
        "mon_edu_limit_minutes",
        "mon_fun_limit_minutes",
    )
    before = {key: child.get_setting(key, "") for key in keys}

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time/mon",
        json={"daily_limit_minutes": 60, "edu_limit_minutes": None},
        headers=_auth(),
    )

    assert response.status_code == 400, response.text
    assert response.json() == {"error": "conflicting_limits"}
    assert {key: child.get_setting(key, "") for key in keys} == before


def test_day_null_clears_limit_and_schedule_and_reads_fallback(client, store):
    child = ChildStore(store, "default")
    child.set_setting("daily_limit_minutes", "60")
    child.set_setting("schedule_start", "08:00")
    child.set_setting("schedule_end", "20:00")
    child.set_setting("mon_daily_limit_minutes", "30")
    child.set_setting("mon_schedule_start", "07:00")
    child.set_setting("mon_schedule_end", "19:00")

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time/mon",
        json={
            "daily_limit_minutes": None,
            "schedule_start": None,
            "schedule_end": None,
        },
        headers=_auth(),
    )

    assert response.status_code == 200, response.text
    assert child.get_setting("mon_daily_limit_minutes", "") == ""
    assert child.get_setting("mon_schedule_start", "") == ""
    assert child.get_setting("mon_schedule_end", "") == ""
    day = client.get("/api/v1/admin/profiles/default/time/mon", headers=_auth())
    assert day.status_code == 200, day.text
    assert day.json()["overrides"] == {}
    assert day.json()["effective"]["daily_limit_minutes"] == "60"
    assert day.json()["effective"]["schedule_start"] == "08:00"
    assert day.json()["effective"]["schedule_end"] == "20:00"
    all_days = client.get("/api/v1/admin/profiles/default/time", headers=_auth())
    assert all_days.status_code == 200, all_days.text
    assert "mon" not in all_days.json()["days"]

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={"schedule_start": None, "schedule_end": None}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("schedule_start", "") == ""
    assert child.get_setting("schedule_end", "") == ""
    status = client.get("/api/v1/admin/profiles/default/time", headers=_auth())
    assert status.json()["time"]["schedule"] is None


def test_day_schedule_clear_validates_effective_fallback(client, store):
    child = ChildStore(store, "default")
    child.set_setting("schedule_start", "08:00")
    child.set_setting("schedule_end", "20:00")
    child.set_setting("mon_schedule_start", "07:00")
    child.set_setting("mon_schedule_end", "19:00")

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time/mon",
        json={"schedule_start": None, "schedule_end": "08:00"},
        headers=_auth(),
    )

    assert response.status_code == 400, response.text
    assert child.get_setting("mon_schedule_start") == "07:00"
    assert child.get_setting("mon_schedule_end") == "19:00"


def test_time_zero_and_off_keep_global_and_day_semantics(client, store):
    child = ChildStore(store, "default")
    child.set_setting("daily_limit_minutes", "60")
    child.set_setting("mon_daily_limit_minutes", "30")
    client.app.state.wl_config.daily_limit_minutes = 120

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={"daily_limit_minutes": 0}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("daily_limit_minutes") == "0"
    assert child.get_setting("mon_daily_limit_minutes") == "30"
    status = client.get("/api/v1/admin/profiles/default/time", headers=_auth())
    assert status.json()["time"]["daily"] is None

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={"daily_limit_minutes": 60}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time/mon",
        json={"daily_limit_minutes": 0}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("mon_daily_limit_minutes", "") == ""
    day = client.get("/api/v1/admin/profiles/default/time/mon", headers=_auth())
    assert day.json()["overrides"] == {}
    assert day.json()["effective"]["daily_limit_minutes"] == "60"

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={"daily_limit_minutes": "off"}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("daily_limit_minutes") == "0"


def test_time_mode_switch_writes_explicit_zero_for_other_mode(client, store):
    child = ChildStore(store, "default")
    # Keep both global modes populated so an empty day override would expose
    # the fallback bug rather than accidentally passing the test.
    child.set_setting("daily_limit_minutes", "60")
    child.set_setting("edu_limit_minutes", "20")
    child.set_setting("fun_limit_minutes", "10")

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time/mon",
        json={"daily_limit_minutes": 60, "edu_limit_minutes": "off"},
        headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("mon_daily_limit_minutes") == "60"
    assert child.get_setting("mon_edu_limit_minutes") == "0"
    assert child.get_setting("mon_fun_limit_minutes") == "0"

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time/tue",
        json={"edu_limit_minutes": 20, "daily_limit_minutes": "off"},
        headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert child.get_setting("tue_daily_limit_minutes") == "0"
    assert child.get_setting("tue_edu_limit_minutes") == "20"


def test_admin_validation_rejects_coercions_without_writes(client, store):
    child = ChildStore(store, "default")
    child.set_setting("shorts_enabled", "false")
    child.set_setting("daily_limit_minutes", "60")
    checks = (
        ("PUT", "/api/v1/admin/profiles/default/settings", {"shorts_enabled": 1}),
        ("PUT", "/api/v1/admin/profiles/default/time", {"daily_limit_minutes": True}),
        ("PUT", "/api/v1/admin/profiles/default/time", {"off": 1}),
        ("POST", "/api/v1/admin/profiles/default/time/bonus", {"minutes": "30"}),
    )
    for method, path, payload in checks:
        response = client.request(method, path, json=payload, headers=_auth())
        assert response.status_code == 422, (method, path, response.text)
    assert child.get_setting("shorts_enabled") == "false"
    assert child.get_setting("daily_limit_minutes") == "60"
    assert child.get_setting("schedule_start") == ""
    assert child.get_setting("daily_bonus_minutes") == ""


def test_global_invalidation_covers_catalogs_without_timestamps(client, store):
    client.app.state.catalog_caches["bob"] = {"stale": True}
    client.app.state.catalog_cache_times.pop("bob", None)
    response = client.post(
        "/api/v1/admin/word-filters", json={"word": "cache-test"}, headers=_auth()
    )
    assert response.status_code == 200, response.text
    assert client.app.state.catalog_cache_times["bob"] == 0.0


def test_bonus_accumulates_for_today_and_validates_input(client, store, monkeypatch):
    monkeypatch.setattr(api_admin, "get_today_str", lambda _tz: "2026-12-30")
    path = "/api/v1/admin/profiles/default/time/bonus"
    first = client.post(path, json={"minutes": 30}, headers=_auth())
    second = client.post(path, json={"bonus_minutes": 15}, headers=_auth())
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json()["bonus"] == {"date": "2026-12-30", "minutes": 45}
    child = ChildStore(store, "default")
    assert child.get_setting("daily_bonus_date") == "2026-12-30"
    assert child.get_setting("daily_bonus_minutes") == "45"
    assert client.post(path, json={"minutes": 0}, headers=_auth()).status_code == 400
    assert client.post(path, json={"minutes": 481}, headers=_auth()).status_code == 400
    assert child.get_setting("daily_bonus_minutes") == "45"


def test_bonus_endpoint_null_clears_override(client, store, monkeypatch):
    monkeypatch.setattr(api_admin, "get_today_str", lambda _tz: "2026-12-30")
    child = ChildStore(store, "default")
    child.set_setting("daily_bonus_date", "2026-12-30")
    child.set_setting("daily_bonus_minutes", "30")

    response = client.post(
        "/api/v1/admin/profiles/default/time/bonus",
        json={"minutes": None}, headers=_auth(),
    )

    assert response.status_code == 200, response.text
    assert child.get_setting("daily_bonus_date", "") == ""
    assert child.get_setting("daily_bonus_minutes", "") == ""
    assert "daily_bonus_date" not in response.json()["settings"]
    assert "daily_bonus_minutes" not in response.json()["settings"]


def test_time_null_bonus_clears_override(client, store, monkeypatch):
    monkeypatch.setattr(api_admin, "get_today_str", lambda _tz: "2026-12-30")
    child = ChildStore(store, "default")
    child.set_setting("daily_limit_minutes", "60")
    child.set_setting("daily_bonus_date", "2026-12-30")
    child.set_setting("daily_bonus_minutes", "30")

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={"bonus_minutes": None}, headers=_auth(),
    )

    assert response.status_code == 200, response.text
    assert child.get_setting("daily_limit_minutes") == "60"
    assert child.get_setting("daily_bonus_date", "") == ""
    assert child.get_setting("daily_bonus_minutes", "") == ""
    assert "daily_bonus_date" not in response.json()["settings"]
    assert "daily_bonus_minutes" not in response.json()["settings"]


def test_time_null_updates_do_not_partially_write_on_validation_error(
    client, store, monkeypatch
):
    monkeypatch.setattr(api_admin, "get_today_str", lambda _tz: "2026-12-30")
    child = ChildStore(store, "default")
    child.set_setting("daily_limit_minutes", "60")
    child.set_setting("schedule_start", "08:00")
    child.set_setting("schedule_end", "20:00")
    child.set_setting("daily_bonus_date", "2026-12-30")
    child.set_setting("daily_bonus_minutes", "not-a-number")

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={
            "daily_limit_minutes": None,
            "schedule_start": None,
            "bonus_minutes": 10,
        },
        headers=_auth(),
    )

    assert response.status_code == 400, response.text
    assert child.get_setting("daily_limit_minutes") == "60"
    assert child.get_setting("schedule_start") == "08:00"
    assert child.get_setting("schedule_end") == "20:00"
    assert child.get_setting("daily_bonus_minutes") == "not-a-number"


def test_time_bonus_validation_does_not_partially_write(client, store, monkeypatch):
    monkeypatch.setattr(api_admin, "get_today_str", lambda _tz: "2026-12-30")
    child = ChildStore(store, "default")
    child.set_setting("daily_bonus_date", "2026-12-30")
    child.set_setting("daily_bonus_minutes", "not-a-number")

    response = client.request(
        "PUT", "/api/v1/admin/profiles/default/time",
        json={"daily_limit_minutes": 90, "schedule_start": "08:00", "bonus_minutes": 10},
        headers=_auth(),
    )
    assert response.status_code == 400, response.text
    assert child.get_setting("daily_limit_minutes") == ""
    assert child.get_setting("schedule_start") == ""
    assert child.get_setting("daily_bonus_minutes") == "not-a-number"


def test_approved_video_list_search_and_pagination(client, store):
    _add_video(store, "default", VID_APPROVED, status="approved", category="edu")
    _add_video(store, "default", VID_PENDING)
    _add_video(store, "bob", VID_BOB, status="approved")
    child = ChildStore(store, "default")
    for video_id, title in (("search123456", "Dinosaur Adventures"), ("search234567", "Cat Videos")):
        child.add_video(video_id, title, "Search Channel")
        store.update_status(video_id, "approved", profile_id="default")

    response = client.get(
        "/api/v1/admin/profiles/default/videos/approved", headers=_auth()
    )
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 3
    assert response.json()["count"] == 3
    assert all(row["status"] == "approved" for row in response.json()["videos"])
    assert all(row["profile_id"] == "default" for row in response.json()["videos"])

    search = client.get(
        "/api/v1/admin/profiles/default/videos/approved?q=dinosaur", headers=_auth()
    )
    assert search.status_code == 200, search.text
    assert search.json()["total"] == 1
    assert search.json()["videos"][0]["title"] == "Dinosaur Adventures"
    page = client.get(
        "/api/v1/admin/profiles/default/videos/approved?limit=1&offset=1", headers=_auth()
    )
    assert page.status_code == 200, page.text
    assert page.json()["total"] == 3
    assert page.json()["count"] == 1
    assert page.json()["has_more"] is True
    all_ids = [row["video_id"] for row in response.json()["videos"]]
    assert [row["video_id"] for row in page.json()["videos"]] == all_ids[1:2]
    second_page = client.get(
        "/api/v1/admin/profiles/default/videos/approved?limit=2&offset=1",
        headers=_auth(),
    )
    assert [row["video_id"] for row in second_page.json()["videos"]] == all_ids[1:3]
    assert "pin" not in page.text and PIN not in page.text


def test_approved_video_alias_search_pages_are_coherent(client, store):
    child = ChildStore(store, "default")
    video_ids = ["stable12345", "stable23456", "stable34567"]
    for video_id in video_ids:
        child.add_video(video_id, "Stable match", "Stable Channel")
        store.update_status(video_id, "approved", profile_id="default")
    _add_video(store, "bob", "bobstable12", status="approved")
    store.conn.execute(
        "UPDATE videos SET requested_at = ? WHERE profile_id = ?",
        ("2026-01-01 00:00:00", "default"),
    )
    store.conn.commit()

    canonical = client.get(
        "/api/v1/admin/profiles/default/videos/approved?q=stable&limit=2&offset=1",
        headers=_auth(),
    )
    alias = client.get(
        "/api/v1/admin/profiles/default/approved-videos?q=stable&limit=2&offset=1",
        headers=_auth(),
    )
    assert canonical.status_code == 200, canonical.text
    assert alias.status_code == 200, alias.text
    assert alias.json() == canonical.json()
    payload = canonical.json()
    assert payload["total"] == 3
    assert payload["count"] == 2
    assert payload["has_more"] is False
    assert [row["video_id"] for row in payload["videos"]] == [
        "stable23456", "stable12345"
    ]


def test_channel_category_propagation_and_removal(client, store, monkeypatch):
    monkeypatch.setattr(
        api_admin, "invalidate_channel_cache", lambda state, profile_id="": None
    )
    child = ChildStore(store, "default")
    child.add_channel("Allowed", "allowed", channel_id="UC1", handle="@allowed")
    for video_id, channel_id in (("chanvid123456", "UC1"), ("chanvid234567", ""), ("chanvid345678", "UCother")):
        child.add_video(video_id, video_id, "Allowed", channel_id=channel_id)
        store.update_status(video_id, "approved", profile_id="default")

    response = client.post(
        "/api/v1/admin/profiles/default/channels",
        json={"name": "Allowed", "status": "allowed", "category": "edu"}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert response.json()["videos_updated"] == 2
    assert child.get_video("chanvid123456")["category"] == "edu"
    assert child.get_video("chanvid234567")["category"] == "edu"
    assert child.get_video("chanvid345678")["category"] is None

    response = client.request(
        "PATCH", "/api/v1/admin/profiles/default/channels/Allowed",
        json={"category": "fun"}, headers=_auth(),
    )
    assert response.status_code == 200, response.text
    assert response.json()["videos_updated"] == 2
    assert child.get_video("chanvid123456")["category"] == "fun"

    response = client.request(
        "DELETE", "/api/v1/admin/profiles/default/channels/@allowed", headers=_auth()
    )
    assert response.status_code == 200, response.text
    assert response.json()["deleted_videos"] == 2
    assert child.get_video("chanvid123456") is None
    assert child.get_video("chanvid234567") is None
    assert child.get_video("chanvid345678") is not None
    assert child.get_channels("allowed") == []


@pytest.mark.parametrize("payload", (
    {"channel_id": "UCalias"},
    {"name": "AliasChannel"},
    {"channel": "AliasChannel"},
    {"handle": "@alias"},
    {"name": "AliasChannel", "handle": "@alias"},
))
@pytest.mark.parametrize("remove_style", ("body", "action"))
def test_channel_remove_body_identifiers(client, store, monkeypatch, payload, remove_style):
    monkeypatch.setattr(
        api_admin, "invalidate_channel_cache", lambda state, profile_id="": None
    )
    child = ChildStore(store, "default")
    child.add_channel("AliasChannel", "allowed", channel_id="UCalias", handle="@alias")
    if remove_style == "body":
        response = client.request(
            "DELETE", "/api/v1/admin/profiles/default/channels",
            json=payload, headers=_auth(),
        )
    else:
        response = client.post(
            "/api/v1/admin/profiles/default/channels/remove",
            json=payload, headers=_auth(),
        )

    assert response.status_code == 200, response.text
    assert child.get_channels("allowed") == []


def test_channel_remove_rejects_conflicting_canonical_and_alias(client, store, monkeypatch):
    monkeypatch.setattr(
        api_admin, "invalidate_channel_cache", lambda state, profile_id="": None
    )
    child = ChildStore(store, "default")
    child.add_channel("One", "allowed", channel_id="UCone", handle="@one")
    child.add_channel("Two", "allowed", channel_id="UCtwo", handle="@two")

    response = client.request(
        "POST",
        "/api/v1/admin/profiles/default/channels/remove",
        json={"channel_id": "UCone", "name": "Two"},
        headers=_auth(),
    )

    assert response.status_code == 400, response.text
    assert response.json() == {"error": "invalid_channel_name"}
    assert child.get_channels("allowed") == ["One", "Two"]


def test_channel_remove_rejects_ambiguous_alias_without_deletion(client, store, monkeypatch):
    monkeypatch.setattr(
        api_admin, "invalidate_channel_cache", lambda state, profile_id="": None
    )
    child = ChildStore(store, "default")
    child.add_channel("First", "allowed", channel_id="UCfirst", handle="@shared")
    child.add_channel("Second", "allowed", channel_id="UCsecond", handle="@shared")

    response = client.request(
        "DELETE", "/api/v1/admin/profiles/default/channels/@shared", headers=_auth()
    )

    assert response.status_code == 400, response.text
    assert response.json() == {"error": "invalid_channel_name"}
    assert child.get_channels("allowed") == ["First", "Second"]


def test_channel_remove_canonical_id_cascades_only_target_profile(client, store, monkeypatch):
    monkeypatch.setattr(
        api_admin, "invalidate_channel_cache", lambda state, profile_id="": None
    )
    target = ChildStore(store, "default")
    other = ChildStore(store, "bob")
    target.add_channel(
        "Target Channel", "allowed", channel_id="UCtarget", handle="@target", category="edu"
    )
    other.add_channel(
        "Target Channel", "allowed", channel_id="UCtarget", handle="@target", category="fun"
    )
    for profile, prefix in ((target, "target"), (other, "other")):
        profile.add_video(f"{prefix}id123456", f"{prefix} ID", "Target Channel", channel_id="UCtarget")
        profile.add_video(f"{prefix}legacy123", f"{prefix} legacy", "Target Channel")
        profile.add_video(f"{prefix}other123", f"{prefix} other", "Target Channel", channel_id="UCother")
        store.update_status(f"{prefix}id123456", "approved", profile_id=profile.profile_id)
        store.update_status(f"{prefix}legacy123", "approved", profile_id=profile.profile_id)
        store.update_status(f"{prefix}other123", "approved", profile_id=profile.profile_id)

    response = client.request(
        "DELETE",
        "/api/v1/admin/profiles/default/channels",
        json={"channel_id": "UCtarget"},
        headers=_auth(),
    )

    assert response.status_code == 200, response.text
    assert response.json()["deleted_videos"] == 2
    assert target.get_channels("allowed") == []
    assert target.get_channel_category("Target Channel") is None
    assert target.get_video("targetid123456") is None
    assert target.get_video("targetlegacy123") is None
    assert target.get_video("targetother123") is not None
    assert other.get_channels("allowed") == ["Target Channel"]
    assert other.get_channel_category("Target Channel") == "fun"
    assert other.get_video("otherid123456") is not None
    assert other.get_video("otherlegacy123") is not None
    assert other.get_video("otherother123") is not None


def test_channel_remove_canonical_id_ignores_name_collision(client, store, monkeypatch):
    monkeypatch.setattr(
        api_admin, "invalidate_channel_cache", lambda state, profile_id="": None
    )
    child = ChildStore(store, "default")
    child.add_channel("Target", "allowed", channel_id="UCtarget")
    child.add_channel("UCtarget", "allowed", channel_id="UCother")

    response = client.request(
        "DELETE",
        "/api/v1/admin/profiles/default/channels",
        json={"channel_id": "UCtarget"},
        headers=_auth(),
    )

    assert response.status_code == 200, response.text
    assert child.get_channels("allowed") == ["UCtarget"]


def test_channel_remove_invalidates_only_target_profile_caches(client, store, monkeypatch):
    monkeypatch.setattr("web.cache._refresh_channel_cache_for_profile", AsyncMock())
    child = ChildStore(store, "default")
    child.add_channel("Target", "allowed", channel_id="UCtarget")
    ChildStore(store, "bob").add_channel("Other", "allowed", channel_id="UCother")
    state = client.app.state
    state.catalog_cache_times.update({"default": 123.0, "bob": 456.0})
    state.channel_caches.update({
        "default": {"updated_at": 123.0},
        "bob": {"updated_at": 456.0},
    })

    response = client.request(
        "DELETE", "/api/v1/admin/profiles/default/channels/UCtarget", headers=_auth()
    )

    assert response.status_code == 200, response.text
    assert state.catalog_cache_times["default"] == 0.0
    assert state.catalog_cache_times["bob"] == 456.0
    assert state.channel_caches["default"]["updated_at"] == 0.0
    assert state.channel_caches["bob"]["updated_at"] == 456.0


def test_extended_routes_require_dedicated_bearer_auth(client, store):
    child_token, _ = store.create_device_token("default", "TV")
    checks = (
        ("GET", "/api/v1/admin/word-filters", {}),
        ("POST", "/api/v1/admin/profiles", {"json": {"display_name": "No Auth"}}),
        ("GET", "/api/v1/admin/profiles/default/videos/approved", {}),
        ("PUT", "/api/v1/admin/profiles/default/settings", {"json": {"shorts_enabled": True}}),
    )
    for method, path, kwargs in checks:
        response = client.request(method, path, headers=_auth(child_token), **kwargs)
        assert response.status_code == 401, (method, path, response.text)

    # Body validation must not run before the embedded router's auth guard.
    invalid_checks = (
        ("PUT", "/api/v1/admin/profiles/default/settings", {"shorts_enabled": 1}),
        ("PUT", "/api/v1/admin/profiles/default/time", {"daily_limit_minutes": True}),
        ("POST", "/api/v1/admin/profiles/default/time/bonus", {"minutes": "30"}),
        ("POST", "/api/v1/admin/word-filters", {"word": ""}),
    )
    for method, path, payload in invalid_checks:
        response = client.request(
            method, path, json=payload, headers=_auth(child_token)
        )
        assert response.status_code == 401, (method, path, response.text)

    _cookie_login(client)
    assert client.get("/api/v1/admin/word-filters").status_code == 401


def test_admin_activity_report_is_stable_paginated_and_profile_scoped(client, store):
    video_ids = ["actvid00001", "actvid00002", "actvid00003"]
    for video_id in video_ids:
        ChildStore(store, "default").add_video(video_id, video_id, "Activity Channel")
    ChildStore(store, "bob").add_video("actbob000001", "Bob only", "Bob Channel")
    store.conn.execute(
        "UPDATE videos SET requested_at = datetime('now')"
    )
    store.conn.commit()

    path = "/api/v1/admin/profiles/default/activity?days=7&limit=2"
    first = client.get(path, headers=_auth())
    second = client.get(path + "&offset=2", headers=_auth())
    all_items = client.get(
        "/api/v1/admin/profiles/default/activity?days=7&limit=10", headers=_auth()
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert all_items.status_code == 200, all_items.text
    first_body = first.json()
    second_body = second.json()
    assert first_body["total"] == 3
    assert first_body["count"] == 2
    assert first_body["limit"] == 2
    assert first_body["offset"] == 0
    assert first_body["has_more"] is True
    assert second_body["total"] == 3
    assert second_body["count"] == 1
    assert second_body["offset"] == 2
    assert second_body["has_more"] is False
    paged_ids = [
        row["video_id"]
        for body in (first_body, second_body)
        for row in body["items"]
    ]
    assert paged_ids == [row["video_id"] for row in all_items.json()["items"]]
    assert len(paged_ids) == len(set(paged_ids)) == 3
    assert set(paged_ids) == set(video_ids)
    assert "actbob000001" not in paged_ids
    assert all(row["profile_id"] == "default" for row in all_items.json()["items"])
    assert PIN not in first.text and OTHER_PIN not in first.text
    assert ADMIN_TOKEN not in first.text


def test_admin_watch_history_is_stable_paginated_and_profile_scoped(client, store):
    video_ids = ["watchvid0001", "watchvid0002", "watchvid0003"]
    for video_id in video_ids:
        child = ChildStore(store, "default")
        child.add_video(video_id, video_id, "Watch Channel")
        child.update_status(video_id, "approved")
        child.record_view(video_id)
    other = ChildStore(store, "bob")
    other.add_video("watchbob00001", "Bob only", "Bob Channel")
    other.update_status("watchbob00001", "approved")
    other.record_view("watchbob00001")
    store.conn.execute(
        "UPDATE videos SET last_viewed_at = datetime('now'), requested_at = datetime('now')"
    )
    store.conn.commit()

    path = "/api/v1/admin/profiles/default/watch-history?limit=2"
    first = client.get(path, headers=_auth())
    second = client.get(path + "&offset=2", headers=_auth())
    all_items = client.get(
        "/api/v1/admin/profiles/default/watch-history?limit=10", headers=_auth()
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert all_items.status_code == 200, all_items.text
    first_body = first.json()
    second_body = second.json()
    assert first_body["total"] == 3
    assert first_body["count"] == 2
    assert first_body["limit"] == 2
    assert first_body["offset"] == 0
    assert first_body["has_more"] is True
    assert second_body["total"] == 3
    assert second_body["count"] == 1
    assert second_body["offset"] == 2
    assert second_body["has_more"] is False
    paged_ids = [
        row["video_id"]
        for body in (first_body, second_body)
        for row in body["items"]
    ]
    assert paged_ids == [row["video_id"] for row in all_items.json()["items"]]
    assert paged_ids == list(reversed(video_ids))
    assert len(paged_ids) == len(set(paged_ids)) == 3
    assert "watchbob00001" not in paged_ids
    assert all(row["profile_id"] == "default" for row in all_items.json()["items"])
    assert all(row["last_viewed_at"] for row in all_items.json()["items"])
    assert PIN not in first.text and OTHER_PIN not in first.text
    assert ADMIN_TOKEN not in first.text


def test_admin_search_history_is_stable_paginated_and_profile_scoped(client, store):
    queries = ["first query", "second query", "third query"]
    for index, query in enumerate(queries, start=1):
        ChildStore(store, "default").record_search(query, index)
    ChildStore(store, "bob").record_search("bob private query", 99)
    store.conn.execute("UPDATE search_log SET searched_at = datetime('now')")
    store.conn.commit()

    path = "/api/v1/admin/profiles/default/search-history?days=7&limit=2"
    first = client.get(path, headers=_auth())
    second = client.get(path + "&offset=2", headers=_auth())
    all_items = client.get(
        "/api/v1/admin/profiles/default/search-history?days=7&limit=10", headers=_auth()
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert all_items.status_code == 200, all_items.text
    first_body = first.json()
    second_body = second.json()
    assert first_body["total"] == 3
    assert first_body["count"] == 2
    assert first_body["limit"] == 2
    assert first_body["offset"] == 0
    assert first_body["has_more"] is True
    assert second_body["total"] == 3
    assert second_body["count"] == 1
    assert second_body["offset"] == 2
    assert second_body["has_more"] is False
    paged_queries = [
        row["query"]
        for body in (first_body, second_body)
        for row in body["items"]
    ]
    assert paged_queries == list(reversed(queries))
    assert paged_queries == [row["query"] for row in all_items.json()["items"]]
    assert len(paged_queries) == len(set(paged_queries)) == 3
    assert "bob private query" not in paged_queries
    assert all(row["profile_id"] == "default" for row in all_items.json()["items"])
    assert [row["result_count"] for row in all_items.json()["items"]] == [3, 2, 1]
    assert PIN not in first.text and OTHER_PIN not in first.text
    assert ADMIN_TOKEN not in first.text


@pytest.mark.parametrize("suffix", ("activity", "watch-history", "search-history"))
def test_admin_report_routes_require_auth_and_existing_profile(client, store, suffix):
    path = f"/api/v1/admin/profiles/default/{suffix}"
    child_token, _ = store.create_device_token("default", "TV")

    for headers in ({}, _auth("wrong"), _auth(child_token)):
        response = client.get(path, headers=headers)
        assert response.status_code == 401, response.text
        assert response.json() == {"error": "invalid_token"}
    # Authentication runs before query validation, including for embedded apps.
    assert client.get(path + "?limit=0").status_code == 401

    _cookie_login(client)
    assert client.get(path).status_code == 401
    missing = client.get(
        f"/api/v1/admin/profiles/missing/{suffix}", headers=_auth()
    )
    assert missing.status_code == 404, missing.text
    assert missing.json() == {"error": "profile_not_found"}


@pytest.mark.parametrize("suffix", ("activity", "watch-history", "search-history"))
def test_admin_report_defaults_and_query_validation(client, suffix):
    path = f"/api/v1/admin/profiles/default/{suffix}"
    response = client.get(path, headers=_auth())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["items"] == []
    assert body["total"] == body["count"] == 0
    assert body["limit"] == 50
    assert body["offset"] == 0
    assert body["has_more"] is False
    if suffix in ("activity", "search-history"):
        assert body["days"] == 7

    for query in ("limit=0", "limit=201", "offset=-1", "offset=100001"):
        invalid = client.get(path + "?" + query, headers=_auth())
        assert invalid.status_code == 422, (query, invalid.text)
    if suffix in ("activity", "search-history"):
        for query in ("days=0", "days=366", "days=not-a-number"):
            invalid = client.get(path + "?" + query, headers=_auth())
            assert invalid.status_code == 422, (query, invalid.text)


def test_admin_days_filters_are_read_only(client, store):
    child = ChildStore(store, "default")
    child.add_video("recentact001", "Recent", "Activity Channel")
    child.add_video("oldact000001", "Old", "Activity Channel")
    child.record_search("recent search", 1)
    child.record_search("old search", 2)
    store.conn.execute(
        """UPDATE videos SET requested_at =
           CASE WHEN video_id = 'oldact000001'
                THEN datetime('now', '-29 days') ELSE datetime('now') END
           WHERE profile_id = 'default'"""
    )
    store.conn.execute(
        """UPDATE search_log SET searched_at =
           CASE WHEN query = 'old search'
                THEN datetime('now', '-29 days') ELSE datetime('now') END
           WHERE profile_id = 'default'"""
    )
    store.conn.commit()

    for suffix in ("activity", "search-history"):
        path = f"/api/v1/admin/profiles/default/{suffix}"
        default = client.get(path, headers=_auth())
        month = client.get(path + "?days=30", headers=_auth())
        assert default.status_code == 200, default.text
        assert month.status_code == 200, month.text
        assert default.json()["total"] == 1
        assert month.json()["total"] == 2
        assert month.json()["days"] == 30

    # Reads and day filters do not prune old rows or alter retention.
    assert store.get_video("oldact000001", profile_id="default") is not None
    assert any(
        row["query"] == "old search"
        for row in child.get_recent_searches(days=365)
    )


def test_admin_report_items_are_allowlisted(client, store, monkeypatch):
    secrets = {"pin": PIN, "token_hash": "hash-secret", "session_secret": "session-secret"}
    video = {
        "video_id": "safevid00001", "title": "Safe", "channel_name": "Channel",
        "status": "approved", "requested_at": "2026-01-01 00:00:00",
        "last_viewed_at": "2026-01-01 00:00:00", "profile_id": "default",
        **secrets,
    }
    search = {
        "query": "safe query", "result_count": 1,
        "searched_at": "2026-01-01 00:00:00", "profile_id": "default",
        **secrets,
    }
    monkeypatch.setattr(
        ChildStore, "get_recent_activity_page",
        lambda self, **kwargs: ([video], 1),
    )
    monkeypatch.setattr(
        ChildStore, "get_watch_history_page",
        lambda self, **kwargs: ([video], 1),
    )
    monkeypatch.setattr(
        ChildStore, "get_recent_searches_page",
        lambda self, **kwargs: ([search], 1),
    )

    for suffix in ("activity", "watch-history", "search-history"):
        response = client.get(
            f"/api/v1/admin/profiles/default/{suffix}", headers=_auth()
        )
        assert response.status_code == 200, response.text
        assert not (set(response.json()["items"][0]) & set(secrets))
        for value in secrets.values():
            assert value not in response.text


def test_starter_catalog_requires_admin_and_uses_yaml_loader(client, monkeypatch):
    expected = [{
        "handle": "@scishow",
        "name": "SciShow",
        "category": "edu",
        "description": "Science explainers",
    }]
    loaded = []

    def fake_loader(path):
        loaded.append(path)
        return expected

    monkeypatch.setattr(api_admin, "load_starter_channels", fake_loader, raising=False)
    path = "/api/v1/admin/starter-channels"

    assert client.get(path).status_code == 401
    response = client.get(path, headers=_auth())

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "channels": expected}
    assert len(loaded) == 1
    assert loaded[0].name == "starter-channels.yaml"


def test_starter_catalog_reads_repository_yaml(client):
    response = client.get("/api/v1/admin/starter-channels", headers=_auth())

    assert response.status_code == 200, response.text
    assert {
        "handle": "@scishow",
        "name": "SciShow",
        "category": "edu",
        "description": "Science explainers for all ages",
    } in response.json()["channels"]


def test_starter_catalog_invalid_channels_returns_empty_list(
    client, monkeypatch, tmp_path
):
    catalog = tmp_path / "starter.yaml"
    catalog.write_text("channels: null\n")
    monkeypatch.setattr(api_admin, "_STARTER_CHANNELS_PATH", catalog)

    response = client.get("/api/v1/admin/starter-channels", headers=_auth())

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "channels": []}


def test_starter_import_writes_canonical_metadata_to_target_profile(client, store, monkeypatch):
    starter = {
        "handle": "@scishow",
        "name": "Catalog name",
        "category": "edu",
        "description": "Science explainers",
    }
    monkeypatch.setattr(api_admin, "load_starter_channels", lambda _path: [starter])
    resolver = AsyncMock(return_value={
        "channel_name": "SciShow",
        "channel_id": "UCscience",
        "handle": "@SciShow",
    })
    monkeypatch.setattr("youtube.extractor.resolve_channel_handle", resolver)
    monkeypatch.setattr("web.cache._refresh_channel_cache_for_profile", AsyncMock())

    response = client.post(
        "/api/v1/admin/profiles/default/starter-channels",
        json={"handle": "@scishow"},
        headers=_auth(),
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "ok": True,
        "profile_id": "default",
        "imported": True,
        "already_imported": False,
        "channel": {
            "name": "SciShow",
            "status": "allowed",
            "channel_id": "UCscience",
            "handle": "@SciShow",
            "category": "edu",
        },
    }
    assert store.get_channels_with_ids("allowed", profile_id="default") == [
        ("SciShow", "UCscience", "@SciShow", "edu")
    ]
    assert store.get_channels_with_ids("allowed", profile_id="bob") == []
    resolver.assert_awaited_once_with("@scishow")


@pytest.mark.parametrize(
    "resolver_outcome",
    [
        None,
        RuntimeError("resolver unavailable"),
        {},
        {"channel_id": "UCscience", "handle": "@SciShow"},
        {"channel_name": "SciShow", "handle": "@SciShow"},
        {"channel_name": "SciShow", "channel_id": "UCscience"},
        {"channel_name": "", "channel_id": "UCscience", "handle": "@SciShow"},
        {"channel_name": "SciShow", "channel_id": "", "handle": "@SciShow"},
        {"channel_name": "SciShow", "channel_id": "UCscience", "handle": ""},
        {"channel_name": "Wrong", "channel_id": "UCwrong", "handle": "@wrong"},
    ],
    ids=(
        "none", "exception", "empty", "missing-name", "missing-id",
        "missing-handle", "blank-name", "blank-id", "blank-handle", "wrong-handle",
    ),
)
def test_starter_import_resolution_failure_is_atomic(
    client, store, monkeypatch, resolver_outcome
):
    starter = {
        "handle": "@scishow", "name": "Catalog name",
        "category": "edu", "description": "Science explainers",
    }
    monkeypatch.setattr(api_admin, "load_starter_channels", lambda _path: [starter])
    if isinstance(resolver_outcome, Exception):
        resolver = AsyncMock(side_effect=resolver_outcome)
    else:
        resolver = AsyncMock(return_value=resolver_outcome)
    monkeypatch.setattr("youtube.extractor.resolve_channel_handle", resolver)
    monkeypatch.setattr("web.cache._refresh_channel_cache_for_profile", AsyncMock())

    ChildStore(store, "default").add_channel("Existing", "allowed", channel_id="UCexisting")
    ChildStore(store, "bob").add_channel("Other", "blocked", channel_id="UCother")
    before = {
        profile_id: {
            status: store.get_channels_with_ids(status, profile_id=profile_id)
            for status in ("allowed", "blocked")
        }
        for profile_id in ("default", "bob")
    }
    state = client.app.state
    state.catalog_cache_times.update({"default": 123.0, "bob": 456.0})
    state.catalog_caches.update({
        "default": {"stale": True}, "bob": {"stale": True},
    })
    state.channel_caches.update({
        "default": {"updated_at": 123.0}, "bob": {"updated_at": 456.0},
    })
    state.word_filter_cache = ["cached-pattern"]

    response = client.post(
        "/api/v1/admin/profiles/default/starter-channels",
        json={"handle": "@scishow"}, headers=_auth(),
    )

    assert response.status_code == 502, response.text
    assert response.json() == {"error": "starter_resolution_failed"}
    after = {
        profile_id: {
            status: store.get_channels_with_ids(status, profile_id=profile_id)
            for status in ("allowed", "blocked")
        }
        for profile_id in ("default", "bob")
    }
    assert after == before
    assert state.catalog_cache_times == {"default": 123.0, "bob": 456.0}
    assert state.catalog_caches == {
        "default": {"stale": True}, "bob": {"stale": True},
    }
    assert state.channel_caches == {
        "default": {"updated_at": 123.0}, "bob": {"updated_at": 456.0},
    }
    assert state.word_filter_cache == ["cached-pattern"]


def test_starter_import_is_idempotent_without_reinvalidating(client, store, monkeypatch):
    starter = {
        "handle": "@scishow", "name": "Catalog name",
        "category": "edu", "description": "Science explainers",
    }
    monkeypatch.setattr(api_admin, "load_starter_channels", lambda _path: [starter])
    resolver = AsyncMock(return_value={
        "channel_name": "SciShow", "channel_id": "UCscience", "handle": "@SciShow",
    })
    monkeypatch.setattr("youtube.extractor.resolve_channel_handle", resolver)
    monkeypatch.setattr("web.cache._refresh_channel_cache_for_profile", AsyncMock())
    path = "/api/v1/admin/profiles/default/starter-channels"

    first = client.post(path, json={"handle": "@scishow"}, headers=_auth())
    assert first.status_code == 200, first.text
    assert first.json()["imported"] is True
    assert resolver.await_count == 1

    state = client.app.state
    state.catalog_cache_times.update({"default": 123.0, "bob": 456.0})
    state.channel_caches.update({
        "default": {"updated_at": 123.0}, "bob": {"updated_at": 456.0},
    })
    second = client.post(path, json={"handle": "@SCISHOW"}, headers=_auth())

    assert second.status_code == 200, second.text
    assert second.json()["imported"] is False
    assert second.json()["already_imported"] is True
    assert second.json()["channel"]["channel_id"] == "UCscience"
    assert resolver.await_count == 1
    assert len(store.get_channels_with_ids("allowed", profile_id="default")) == 1
    assert state.catalog_cache_times == {"default": 123.0, "bob": 456.0}
    assert state.channel_caches["default"]["updated_at"] == 123.0
    assert state.channel_caches["bob"]["updated_at"] == 456.0


def test_starter_import_idempotency_does_not_hide_blocked_channel_id(
    client, store, monkeypatch
):
    starter = {
        "handle": "@scishow", "name": "Catalog name",
        "category": "edu", "description": "Science explainers",
    }
    monkeypatch.setattr(api_admin, "load_starter_channels", lambda _path: [starter])
    resolver = AsyncMock()
    monkeypatch.setattr("youtube.extractor.resolve_channel_handle", resolver)
    ChildStore(store, "default").add_channel(
        "SciShow", "allowed", channel_id="UCscience", handle="@SciShow", category="edu"
    )
    ChildStore(store, "default").add_channel(
        "Other", "blocked", channel_id="UCscience", handle="@other"
    )
    before = {
        status: store.get_channels_with_ids(status, profile_id="default")
        for status in ("allowed", "blocked")
    }
    state = client.app.state
    state.catalog_cache_times.update({"default": 123.0, "bob": 456.0})
    state.channel_caches.update({
        "default": {"updated_at": 123.0}, "bob": {"updated_at": 456.0},
    })

    response = client.post(
        "/api/v1/admin/profiles/default/starter-channels",
        json={"handle": "@scishow"}, headers=_auth(),
    )

    assert response.status_code == 409, response.text
    assert response.json() == {"error": "channel_blocked"}
    resolver.assert_not_awaited()
    assert before == {
        status: store.get_channels_with_ids(status, profile_id="default")
        for status in ("allowed", "blocked")
    }
    assert state.catalog_cache_times == {"default": 123.0, "bob": 456.0}
    assert state.channel_caches["default"]["updated_at"] == 123.0
    assert state.channel_caches["bob"]["updated_at"] == 456.0


def test_starter_import_is_profile_scoped_and_invalidates_only_target_caches(
    client, store, monkeypatch
):
    starter = {
        "handle": "@scishow", "name": "Catalog name",
        "category": "edu", "description": "Science explainers",
    }
    monkeypatch.setattr(api_admin, "load_starter_channels", lambda _path: [starter])
    resolver = AsyncMock(return_value={
        "channel_name": "SciShow", "channel_id": "UCscience", "handle": "@SciShow",
    })
    monkeypatch.setattr("youtube.extractor.resolve_channel_handle", resolver)
    monkeypatch.setattr("web.cache._refresh_channel_cache_for_profile", AsyncMock())
    ChildStore(store, "bob").add_channel(
        "SciShow", "allowed", channel_id="UCscience", handle="@SciShow", category="fun"
    )
    state = client.app.state
    state.word_filter_cache = ["cached-pattern"]
    state.catalog_cache_times.update({"default": 123.0, "bob": 456.0})
    state.catalog_caches.update({
        "default": {"stale": True}, "bob": {"stale": True},
    })
    state.channel_caches.update({
        "default": {"updated_at": 123.0}, "bob": {"updated_at": 456.0},
    })

    response = client.post(
        "/api/v1/admin/profiles/default/starter-channels",
        json={"handle": "@scishow"}, headers=_auth(),
    )

    assert response.status_code == 200, response.text
    assert response.json()["imported"] is True
    assert store.get_channels_with_ids("allowed", profile_id="default") == [
        ("SciShow", "UCscience", "@SciShow", "edu")
    ]
    assert store.get_channels_with_ids("allowed", profile_id="bob") == [
        ("SciShow", "UCscience", "@SciShow", "fun")
    ]
    assert state.catalog_cache_times["default"] == 0.0
    assert state.catalog_cache_times["bob"] == 456.0
    assert state.channel_caches["default"]["updated_at"] == 0.0
    assert state.channel_caches["bob"]["updated_at"] == 456.0
    assert state.catalog_caches["bob"] == {"stale": True}
    assert state.word_filter_cache == ["cached-pattern"]


def test_starter_import_failed_write_does_not_invalidate_or_report_success(
    client, store, monkeypatch
):
    starter = {
        "handle": "@scishow", "name": "Catalog name",
        "category": "edu", "description": "Science explainers",
    }
    monkeypatch.setattr(api_admin, "load_starter_channels", lambda _path: [starter])
    monkeypatch.setattr(
        "youtube.extractor.resolve_channel_handle",
        AsyncMock(return_value={
            "channel_name": "SciShow", "channel_id": "UCscience", "handle": "@SciShow",
        }),
    )
    monkeypatch.setattr(store, "add_channel", lambda *args, **kwargs: False)
    state = client.app.state
    state.catalog_cache_times.update({"default": 123.0, "bob": 456.0})
    state.channel_caches.update({
        "default": {"updated_at": 123.0}, "bob": {"updated_at": 456.0},
    })

    response = client.post(
        "/api/v1/admin/profiles/default/starter-channels",
        json={"handle": "@scishow"}, headers=_auth(),
    )

    assert response.status_code == 503, response.text
    assert response.json() == {"error": "store_unavailable"}
    assert state.catalog_cache_times == {"default": 123.0, "bob": 456.0}
    assert state.channel_caches["default"]["updated_at"] == 123.0
    assert state.channel_caches["bob"]["updated_at"] == 456.0


def test_starter_import_does_not_overwrite_same_name_different_channel(
    client, store, monkeypatch
):
    starter = {
        "handle": "@scishow", "name": "Catalog name",
        "category": "edu", "description": "Science explainers",
    }
    monkeypatch.setattr(api_admin, "load_starter_channels", lambda _path: [starter])
    resolver = AsyncMock(return_value={
        "channel_name": "SciShow", "channel_id": "UCscience", "handle": "@SciShow",
    })
    monkeypatch.setattr("youtube.extractor.resolve_channel_handle", resolver)
    monkeypatch.setattr("web.cache._refresh_channel_cache_for_profile", AsyncMock())
    ChildStore(store, "default").add_channel(
        "SciShow", "allowed", channel_id="UCold", handle="@old", category="fun"
    )
    before = store.get_channels_with_ids("allowed", profile_id="default")
    state = client.app.state
    state.catalog_cache_times.update({"default": 123.0, "bob": 456.0})
    state.channel_caches.update({
        "default": {"updated_at": 123.0}, "bob": {"updated_at": 456.0},
    })

    response = client.post(
        "/api/v1/admin/profiles/default/starter-channels",
        json={"handle": "@scishow"}, headers=_auth(),
    )

    assert response.status_code == 409, response.text
    assert response.json() == {"error": "channel_conflict"}
    assert store.get_channels_with_ids("allowed", profile_id="default") == before
    assert state.catalog_cache_times == {"default": 123.0, "bob": 456.0}
    assert state.channel_caches["default"]["updated_at"] == 123.0
    assert state.channel_caches["bob"]["updated_at"] == 456.0


def test_starter_routes_validate_auth_profile_and_payload(client, store, monkeypatch):
    starter = {
        "handle": "@scishow", "name": "SciShow",
        "category": "edu", "description": "Science explainers",
    }
    monkeypatch.setattr(api_admin, "load_starter_channels", lambda _path: [starter])
    resolver = AsyncMock(return_value={
        "channel_name": "SciShow", "channel_id": "UCscience", "handle": "@SciShow",
    })
    monkeypatch.setattr("youtube.extractor.resolve_channel_handle", resolver)
    child_token, _ = store.create_device_token("default", "TV")
    import_path = "/api/v1/admin/profiles/default/starter-channels"

    for headers in ({}, _auth("wrong"), _auth(child_token)):
        assert client.get("/api/v1/admin/starter-channels", headers=headers).status_code == 401
        response = client.post(import_path, json={"handle": "@scishow"}, headers=headers)
        assert response.status_code == 401, response.text
        assert response.json() == {"error": "invalid_token"}

    missing_profile = client.post(
        "/api/v1/admin/profiles/missing/starter-channels",
        json={"handle": "@scishow"}, headers=_auth(),
    )
    assert missing_profile.status_code == 404
    assert missing_profile.json() == {"error": "profile_not_found"}

    unknown = client.post(import_path, json={"handle": "@unknown"}, headers=_auth())
    assert unknown.status_code == 404
    assert unknown.json() == {"error": "starter_not_found"}

    for payload in ({}, {"handle": ""}, {"handle": 123}):
        response = client.post(import_path, json=payload, headers=_auth())
        assert response.status_code == 400, response.text
        assert response.json() == {"error": "invalid_handle"}
    malformed = client.post(
        import_path, content="{", headers={**_auth(), "Content-Type": "application/json"}
    )
    assert malformed.status_code == 400
    assert malformed.json() == {"error": "invalid_json"}
    resolver.assert_not_awaited()
    assert store.get_channels_with_ids("allowed", profile_id="default") == []


def test_starter_import_does_not_treat_blocked_target_row_as_imported(client, store, monkeypatch):
    starter = {
        "handle": "@scishow", "name": "Catalog name",
        "category": "edu", "description": "Science explainers",
    }
    monkeypatch.setattr(api_admin, "load_starter_channels", lambda _path: [starter])
    resolver = AsyncMock(return_value={
        "channel_name": "SciShow", "channel_id": "UCscience", "handle": "@SciShow",
    })
    monkeypatch.setattr("youtube.extractor.resolve_channel_handle", resolver)
    monkeypatch.setattr("web.cache._refresh_channel_cache_for_profile", AsyncMock())
    ChildStore(store, "default").add_channel(
        "SciShow", "blocked", channel_id="UCscience", handle="@scishow", category="fun"
    )
    ChildStore(store, "bob").add_channel(
        "SciShow", "allowed", channel_id="UCscience", handle="@SciShow", category="edu"
    )
    state = client.app.state
    state.catalog_cache_times.update({"default": 123.0, "bob": 456.0})
    state.channel_caches.update({
        "default": {"updated_at": 123.0}, "bob": {"updated_at": 456.0},
    })

    response = client.post(
        "/api/v1/admin/profiles/default/starter-channels",
        json={"handle": "@scishow"}, headers=_auth(),
    )

    assert response.status_code == 409, response.text
    assert response.json() == {"error": "channel_blocked"}
    assert store.get_channels_with_ids("allowed", profile_id="default") == []
    assert store.get_channels_with_ids("blocked", profile_id="default") == [
        ("SciShow", "UCscience", "@scishow", "fun")
    ]
    assert store.get_channels_with_ids("allowed", profile_id="bob") == [
        ("SciShow", "UCscience", "@SciShow", "edu")
    ]
    resolver.assert_not_awaited()
    assert state.catalog_cache_times == {"default": 123.0, "bob": 456.0}
    assert state.channel_caches["default"]["updated_at"] == 123.0
    assert state.channel_caches["bob"]["updated_at"] == 456.0
