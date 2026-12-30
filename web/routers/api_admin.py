"""Dedicated Home Assistant administration API.

Contract (all routes require the dedicated admin bearer credential):

* ``GET /api/v1/admin/snapshot`` returns ``server`` (name, app, version and
  local-playback state), one safe dictionary per profile, and a global
  ``pending_requests`` list.  Profile dictionaries contain only id,
  display_name, has_pin, stats, pending_requests, channels, devices, safe
  settings, typed Shorts state and time/schedule status.  Raw profile/device
  rows are never serialized: in particular PINs, device-token hashes and
  session secrets cannot leak through this endpoint.
* ``POST /api/v1/admin/profiles/{profile_id}/videos/{video_id}/status`` accepts
  ``{status: approved|denied|pending, category?: edu|fun}``.  ``denied`` covers
  both refusing and revoking an approved video; ``pending`` resets it.
* ``POST /api/v1/admin/profiles/{profile_id}/channels`` accepts
  ``{name, status: allowed|blocked, channel_id?, handle?, category?}``.
* ``DELETE /api/v1/admin/devices/{device_id}`` revokes a device token by its
  public row id.

The middleware performs the primary authentication check.  The small guard in
this module also keeps the router safe if it is mounted without that middleware;
it never falls back to a child cookie or child device token.
"""

import inspect
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from data.child_store import ChildStore
from version import __version__
from web.cache import invalidate_catalog_cache, invalidate_channel_cache
from web.helpers import (
    get_category_time_info,
    get_next_start_time,
    get_schedule_info,
    get_time_limit_info,
    shorts_enabled as shorts_enabled_for_profile,
)
from web.middleware import admin_token_matches, bearer_token

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


class VideoStatusBody(BaseModel):
    status: Literal["approved", "denied", "pending"]
    category: Literal["edu", "fun"] | None = None


class ChannelBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    status: Literal["allowed", "blocked"]
    channel_id: str | None = Field(default=None, max_length=200)
    handle: str | None = Field(default=None, max_length=200)
    category: Literal["edu", "fun"] | None = None


# These are settings, not secrets.  Keep this list explicit: dumping the whole
# settings table would disclose session_secret and other internal bookkeeping.
_SAFE_SETTING_KEYS = (
    "shorts_enabled",
    "autoload_enabled",
    "daily_limit_minutes",
    "edu_limit_minutes",
    "fun_limit_minutes",
    "schedule_start",
    "schedule_end",
    "daily_bonus_date",
    "daily_bonus_minutes",
)
_DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_SETTING_KEYS = (
    "daily_limit_minutes",
    "edu_limit_minutes",
    "fun_limit_minutes",
    "schedule_start",
    "schedule_end",
)


def _unauthorized() -> JSONResponse:
    return JSONResponse({"error": "invalid_token"}, status_code=401)


def _configured_admin_token(request: Request) -> str:
    """Read the configured credential without exposing it in responses/logs."""
    state = request.app.state
    config = getattr(state, "homeassistant_config", None)
    if config is not None:
        if isinstance(config, dict):
            return str(config.get("admin_token", "") or "")
        return str(getattr(config, "admin_token", "") or "")
    # Useful for small embedded apps/tests which do not use Config object.
    return str(getattr(state, "admin_token", "") or "")


def _admin_authorized(request: Request) -> bool:
    if getattr(request.state, "admin_authenticated", False) or request.scope.get("admin_authenticated", False):
        return True
    # Do not inspect request.session here: admin authentication is exclusively
    # the dedicated bearer credential, never a child cookie fallback.
    if admin_token_matches(bearer_token(request), _configured_admin_token(request)):
        request.state.admin_authenticated = True
        return True
    return False


def _video(row: dict, profile_id: str = "") -> dict:
    """Return an allowlisted video representation, never a raw database row."""
    return {
        "video_id": row.get("video_id", ""),
        "title": row.get("title") or "",
        "channel_name": row.get("channel_name") or "",
        "channel_id": row.get("channel_id") or "",
        "status": row.get("status") or "",
        "category": row.get("category") or "",
        "requested_at": row.get("requested_at") or "",
        "decided_at": row.get("decided_at"),
        "duration": int(row.get("duration") or 0),
        "is_short": bool(row.get("is_short")),
        "profile_id": row.get("profile_id") or profile_id,
    }


def _stats(store: ChildStore) -> dict:
    raw = store.get_stats()
    return {
        key: int(raw.get(key, 0) or 0)
        for key in ("total", "pending", "approved", "denied", "total_views")
    }


def _channels(store: ChildStore) -> list[dict]:
    channels = []
    for status in ("allowed", "blocked"):
        for name, channel_id, handle, category in store.get_channels_with_ids(status):
            channels.append({
                "name": name,
                "status": status,
                "channel_id": channel_id or "",
                "handle": handle or "",
                "category": category or "",
            })
    channels.sort(key=lambda channel: (channel["name"].casefold(), channel["status"]))
    return channels


def _devices(video_store, profile_id: str) -> list[dict]:
    # list_device_tokens already omits token_hash; whitelist anyway so a future
    # store change cannot accidentally expose a hash through this API.
    fields = ("id", "profile_id", "device_name", "created_at", "expires_at", "last_used_at")
    return [
        {key: device.get(key) for key in fields}
        for device in video_store.list_device_tokens(profile_id=profile_id)
    ]


def _settings(store: ChildStore) -> dict:
    settings = {}
    keys = list(_SAFE_SETTING_KEYS)
    keys.extend(f"{day}_{key}" for day in _DAY_NAMES for key in _DAY_SETTING_KEYS)
    for key in keys:
        value = store.get_setting(key, "")
        if value != "":
            settings[key] = value
    return settings


def _time_status(request: Request, store: ChildStore) -> dict:
    """Return the native time status plus booleans for HA binary sensors."""
    wl_cfg = getattr(request.app.state, "wl_config", None)
    cat_info = get_category_time_info(store=store, wl_cfg=wl_cfg)
    categories = cat_info["categories"] if cat_info else None
    daily = None if cat_info else get_time_limit_info(store=store, wl_cfg=wl_cfg)
    schedule = get_schedule_info(store=store, wl_cfg=wl_cfg)
    if categories is not None:
        exceeded = any(bool(info.get("exceeded")) for info in categories.values())
    else:
        exceeded = bool(daily and daily.get("exceeded"))
    return {
        "categories": categories,
        "daily": daily,
        "schedule": schedule,
        "next_start": get_next_start_time(store=store, wl_cfg=wl_cfg),
        # No schedule means unrestricted viewing; no limit means not exceeded.
        "allowed": True if schedule is None else bool(schedule.get("allowed")),
        "exceeded": exceeded,
    }


async def _callback(state, name: str, *args) -> None:
    callback = getattr(state, name, None)
    if callback is None:
        return
    result = callback(*args)
    if inspect.isawaitable(result):
        await result


def _ensure_cache_state(state) -> None:
    """Support small embedded apps which have not run ``init_app_state``."""
    if not hasattr(state, "catalog_cache_times"):
        state.catalog_cache_times = {}
    if not hasattr(state, "channel_caches"):
        state.channel_caches = {}
    if not hasattr(state, "word_filter_cache"):
        state.word_filter_cache = None


def _invalidate_video(state, profile_id: str) -> None:
    _ensure_cache_state(state)
    invalidate_catalog_cache(state, profile_id)


def _invalidate_channel(state, profile_id: str) -> None:
    _ensure_cache_state(state)
    # invalidate_channel_cache also invalidates catalog caches.  Keep the
    # profile-scoped catalog invalidation explicit for embedded app states.
    invalidate_catalog_cache(state, profile_id)
    invalidate_channel_cache(state, profile_id)


@router.get("/snapshot")
async def admin_snapshot(request: Request):
    if not _admin_authorized(request):
        return _unauthorized()
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None:
        return JSONResponse({"error": "store_unavailable"}, status_code=503)

    profiles = []
    global_pending = []
    for profile in video_store.get_profiles():
        profile_id = profile["id"]
        store = ChildStore(video_store, profile_id)
        pending = [_video(row, profile_id) for row in store.get_pending()]
        global_pending.extend(pending)
        profiles.append({
            "id": profile_id,
            "display_name": profile.get("display_name") or "",
            "has_pin": bool(profile.get("pin")),
            "stats": _stats(store),
            "pending_requests": pending,
            "channels": _channels(store),
            "devices": _devices(video_store, profile_id),
            "settings": _settings(store),
            "shorts_enabled": shorts_enabled_for_profile(request, store),
            "time": _time_status(request, store),
        })

    global_pending.sort(
        key=lambda row: (row.get("requested_at") or "", row.get("profile_id") or ""),
        reverse=True,
    )
    return {
        "server": {
            "name": "TubeTamer",
            "app": "tubetamer",
            "version": __version__,
            "local_playback": bool(getattr(request.app.state, "local_playback_enabled", False)),
        },
        "profiles": profiles,
        "pending_requests": global_pending,
    }


@router.post("/profiles/{profile_id}/videos/{video_id}/status")
async def admin_video_status(
    request: Request,
    profile_id: str,
    video_id: str,
    body: VideoStatusBody,
):
    if not _admin_authorized(request):
        return _unauthorized()
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None or video_store.get_profile(profile_id) is None:
        return JSONResponse({"error": "profile_not_found"}, status_code=404)
    store = ChildStore(video_store, profile_id)
    video = store.get_video(video_id)
    if video is None:
        return JSONResponse({"error": "video_not_found"}, status_code=404)

    previous_status = video.get("status") or "pending"
    if previous_status != body.status:
        if not store.update_status(video_id, body.status):
            return JSONResponse({"error": "video_not_found"}, status_code=404)
    if body.category is not None:
        store.set_video_category(video_id, body.category)

    state = request.app.state
    _invalidate_video(state, profile_id)
    if previous_status != "approved" and body.status == "approved":
        await _callback(state, "download_on_approve", video_id, profile_id)
    elif previous_status == "approved" and body.status != "approved":
        # Local files are shared by profiles.  Delete only when no other profile
        # still has this video approved, matching the Telegram action behavior.
        if not video_store.find_video_approved_for_others(video_id, profile_id):
            await _callback(state, "delete_on_revoke", video_id)

    updated = store.get_video(video_id) or {}
    return {
        "ok": True,
        "profile_id": profile_id,
        "video_id": video_id,
        "status": updated.get("status", body.status),
        "category": updated.get("category") or "",
        "video": _video(updated, profile_id),
    }


@router.post("/profiles/{profile_id}/channels")
async def admin_channel(request: Request, profile_id: str, body: ChannelBody):
    if not _admin_authorized(request):
        return _unauthorized()
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None or video_store.get_profile(profile_id) is None:
        return JSONResponse({"error": "profile_not_found"}, status_code=404)
    store = ChildStore(video_store, profile_id)
    name = body.name.strip()
    if not name:
        return JSONResponse({"error": "invalid_channel_name"}, status_code=400)
    # Accept a handle as well as a display name without creating a duplicate row.
    name = store.resolve_channel_name(name) or name
    store.add_channel(
        name,
        body.status,
        channel_id=body.channel_id,
        handle=body.handle,
        category=body.category,
    )
    _invalidate_channel(request.app.state, profile_id)
    channel = next(
        (row for row in _channels(store) if row["name"].casefold() == name.casefold()),
        {"name": name, "status": body.status, "channel_id": body.channel_id or "",
         "handle": body.handle or "", "category": body.category or ""},
    )
    return {
        "ok": True,
        "profile_id": profile_id,
        "name": name,
        "status": body.status,
        "channel": channel,
    }


@router.delete("/devices/{device_id}")
async def admin_revoke_device(request: Request, device_id: int):
    if not _admin_authorized(request):
        return _unauthorized()
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None:
        return JSONResponse({"error": "store_unavailable"}, status_code=503)
    if not video_store.revoke_device_token_by_id(device_id):
        return JSONResponse({"error": "device_not_found"}, status_code=404)
    return {"ok": True, "device_id": device_id}
