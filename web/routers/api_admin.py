"""Dedicated Home Assistant administration API.

Contract (all routes require the dedicated admin bearer credential):

* ``GET /api/v1/admin/snapshot`` returns ``server`` (name, app, version and
  local-playback state), one safe dictionary per profile, and a global
  ``pending_requests`` list.  Profile dictionaries contain only id,
  display_name, has_pin, stats, pending_requests, channels, devices, safe
  settings, avatar fields, typed Shorts/autoload state and time/schedule
  status.  Raw profile/device rows are never serialized: in particular PINs,
  device-token hashes and session secrets cannot leak through this endpoint.
* ``POST /api/v1/admin/profiles/{profile_id}/videos/{video_id}/status`` accepts
  ``{status: approved|denied|pending, category?: edu|fun}``.  ``denied`` covers
  both refusing and revoking an approved video; ``pending`` resets it.
* ``POST /api/v1/admin/profiles/{profile_id}/channels`` accepts
  ``{name, status: allowed|blocked, channel_id?, handle?, category?}``.
* ``DELETE /api/v1/admin/devices/{device_id}`` revokes a device token by its
  public row id.
* ``POST /api/v1/admin/profiles`` creates a profile with optional avatar
  fields; ``PATCH /api/v1/admin/profiles/{profile_id}`` or ``POST .../rename``
  updates name, PIN, and/or avatar. ``PUT``/``PATCH``/``POST
  /profiles/{profile_id}/avatar`` updates only avatar fields. Avatar names are
  ``avatar_icon``/``avatar_color`` (with ``icon``/``color`` aliases). PINs are
  write-only: ``PUT``/``POST /profiles/{profile_id}/pin`` sets one and
  ``DELETE`` clears it.
* ``GET``, ``POST`` and ``DELETE /api/v1/admin/word-filters`` list, add and
  remove global filters.  ``/api/v1/admin/filters`` is a supported alias for
  every operation, including ``/{word}`` and ``/remove`` removal forms; all
  routes require the same dedicated authentication.  ``GET``, ``PUT``,
  ``PATCH`` and ``POST /profiles/{profile_id}/settings`` read or write
  Shorts/autoload overrides.
* ``GET``/``PUT``/``PATCH``/``POST /profiles/{profile_id}/time`` and the same
  methods under ``/time/{day}`` read/write limits, schedules and day overrides;
  ``POST``/``PUT .../time/bonus`` adds today's bonus.  Approved videos are
  available from ``GET .../videos/approved``; the supported alias is
  ``GET .../approved-videos``. Both accept ``q``, ``limit`` and ``offset``.
  Profile report reads are available at ``.../activity`` (recent requests),
  ``.../watch-history`` (stable watch pages), and ``.../search-history``
  (recent searches); all accept ``limit``/``offset``, and the first and last
  also accept ``days``. Channel category and removal actions are under
  ``.../channels/{channel}``.
  Removal uses ``channel_id`` as the canonical JSON identifier (also accepted
  in the path). The legacy JSON keys ``name``, ``channel`` and ``handle`` are
  supported aliases; when combined, they must identify the same unique channel.

The middleware performs the primary authentication check.  The small guard in
this module also keeps the router safe if it is mounted without that middleware;
it never falls back to a child cookie or child device token.
"""

import inspect
import re
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from data.child_store import ChildStore
from data.starter_channels import load_starter_channels
from utils import DAY_NAMES, get_bonus_minutes, get_today_str, parse_time_input
from version import __version__
from web.cache import invalidate_catalog_cache, invalidate_channel_cache
from web.helpers import (
    AVATAR_COLORS,
    AVATAR_ICONS,
    VIDEO_ID_RE,
    autoload_enabled as autoload_enabled_for_profile,
    get_category_time_info,
    get_next_start_time,
    get_schedule_info,
    get_time_limit_info,
    shorts_enabled as shorts_enabled_for_profile,
)
from web.middleware import (
    admin_token_matches,
    bearer_token,
    configured_admin_token,
    security_headers,
)


class VideoStatusBody(BaseModel):
    status: Literal["approved", "denied", "pending"]
    category: Literal["edu", "fun"] | None = None


class ChannelBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    status: Literal["allowed", "blocked"]
    channel_id: str | None = Field(default=None, max_length=200)
    handle: str | None = Field(default=None, max_length=200)
    category: Literal["edu", "fun"] | None = None


class WordFilterBody(BaseModel):
    word: str = Field(min_length=1, max_length=200)


class ProfileSettingsBody(BaseModel):
    model_config = ConfigDict(strict=True)

    # Null explicitly clears a per-profile override; omission leaves it unchanged.
    shorts_enabled: bool | None = None
    autoload_enabled: bool | None = None


class TimeSettingsBody(BaseModel):
    model_config = ConfigDict(strict=True)

    # Strings are accepted for the Telegram-compatible ``off`` spelling and
    # flexible time values such as ``8am``.  Validation is done after auth and
    # before any write so a bad field cannot leave a partial update behind.
    daily_limit_minutes: int | str | None = None
    edu_limit_minutes: int | str | None = None
    fun_limit_minutes: int | str | None = None
    schedule_start: str | int | None = None
    schedule_end: str | int | None = None
    bonus_minutes: int | None = None
    day: str | None = None
    off: bool = False


class BonusBody(BaseModel):
    model_config = ConfigDict(strict=True)

    minutes: int | None = None
    bonus_minutes: int | None = None


class ChannelCategoryBody(BaseModel):
    category: Literal["edu", "fun"]


class ChannelRemoveBody(BaseModel):
    channel_id: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=200)
    channel: str | None = Field(default=None, max_length=200)
    handle: str | None = Field(default=None, max_length=200)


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
_DAY_NAMES = DAY_NAMES
_DAY_SETTING_KEYS = (
    "daily_limit_minutes",
    "edu_limit_minutes",
    "fun_limit_minutes",
    "schedule_start",
    "schedule_end",
)


def _unauthorized() -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_token"}, status_code=401, headers=security_headers()
    )


def _admin_authorized(request: Request) -> bool:
    if getattr(request.state, "admin_authenticated", False) or request.scope.get("admin_authenticated", False):
        return True
    # Do not inspect request.session here: admin authentication is exclusively
    # the dedicated bearer credential, never a child cookie fallback.
    if admin_token_matches(bearer_token(request), configured_admin_token(request)):
        request.state.admin_authenticated = True
        return True
    return False


def _error(code: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status_code)


class AdminRoute(APIRoute):
    """Authenticate before FastAPI parses or validates a request body.

    The production middleware already does this, but the router is also usable
    as a small embedded application.  Without this wrapper an invalid body
    could produce a validation response before the route's bearer guard runs.
    """

    def get_route_handler(self):
        original_handler = super().get_route_handler()

        async def admin_handler(request: Request):
            if not _admin_authorized(request):
                return _unauthorized()
            return await original_handler(request)

        return admin_handler


router = APIRouter(
    prefix="/api/v1/admin", tags=["admin"], route_class=AdminRoute
)

_STARTER_CHANNELS_PATH = Path(__file__).resolve().parents[2] / "starter-channels.yaml"


async def _json_object(request: Request) -> dict | None:
    """Read a JSON object without ever including its values in an error.

    Profile/PIN routes use this deliberately: FastAPI's default validation
    errors can contain the submitted ``input`` value, which would violate the
    write-only PIN contract for malformed requests.
    """
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _profile_public(profile: dict) -> dict:
    """Safe profile representation for the new profile read/write models."""
    return {
        "id": profile.get("id", ""),
        "display_name": profile.get("display_name") or "",
        "has_pin": bool(profile.get("pin")),
        "avatar_icon": profile.get("avatar_icon") or "",
        "avatar_color": profile.get("avatar_color") or "",
    }


def _profile_context(request: Request, profile_id: str) -> tuple[ChildStore | None, JSONResponse | None]:
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None:
        return None, _error("store_unavailable", 503)
    if video_store.get_profile(profile_id) is None:
        return None, _error("profile_not_found", 404)
    return ChildStore(video_store, profile_id), None


def _clean_profile_name(value) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or len(name) > 200:
        return None
    return name


def _valid_pin(value) -> bool:
    # Match the existing parent/child PIN contract: ASCII digits only, one to
    # eight characters.  Empty/null is the explicit no-PIN representation.
    return value is None or value == "" or (
        isinstance(value, str) and re.fullmatch(r"[0-9]{1,8}", value) is not None
    )


def _avatar_updates(body: dict) -> dict:
    """Validate canonical avatar fields and their web-compatible aliases.

    Missing fields are absent from the result.  Empty strings and null both
    represent an explicitly cleared value; every other value must be an exact
    allowlist member.  Alias conflicts are rejected before any write occurs.
    """
    updates = {}
    fields = (
        ("avatar_icon", "icon", AVATAR_ICONS, "invalid_avatar_icon"),
        ("avatar_color", "color", AVATAR_COLORS, "invalid_avatar_color"),
    )
    for canonical, alias, allowed, error in fields:
        keys = [key for key in (canonical, alias) if key in body]
        if not keys:
            continue
        values = []
        for key in keys:
            value = body[key]
            if value is None or value == "":
                value = ""
            elif not isinstance(value, str) or value not in allowed:
                raise ValueError(error)
            values.append(value)
        if any(value != values[0] for value in values[1:]):
            raise ValueError(error)
        updates[canonical] = values[0]
    return updates


def _profile_id_from_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())[:20]


def _find_channel_matches(store: ChildStore, name_or_handle: str,
                          include_channel_id: bool = False,
                          channel_id: str | None = None) -> list[dict]:
    channels = _channels(store)
    if channel_id is not None:
        folded = channel_id.strip().casefold()
        if not folded:
            return []
        return [
            channel for channel in channels
            if channel["channel_id"].casefold() == folded
        ]
    raw = name_or_handle.strip()
    if not raw:
        return []
    folded = raw.casefold()
    return [
        channel for channel in channels
        if (include_channel_id and channel["channel_id"].casefold() == folded)
        or channel["name"].casefold() == folded
        or channel["handle"].casefold() == folded
    ]


def _find_channel(store: ChildStore, name_or_handle: str,
                  include_channel_id: bool = False) -> dict | None:
    matches = _find_channel_matches(store, name_or_handle, include_channel_id)
    return matches[0] if len(matches) == 1 else None


def _invalidate_all_caches(state) -> None:
    """Invalidate every catalog without starting a network refresh."""
    _ensure_cache_state(state)
    invalidate_catalog_cache(state)
    for cache in state.channel_caches.values():
        cache["updated_at"] = 0.0


def _invalidate_deleted_profile(state, profile_id: str) -> None:
    """Drop only the deleted profile's caches."""
    _ensure_cache_state(state)
    state.catalog_caches.pop(profile_id, None)
    state.channel_caches.pop(profile_id, None)
    state.catalog_cache_times.pop(profile_id, None)


def _invalidate_word_filters(state) -> None:
    # Catalog builders and Shorts/search/read models all consult this cache.
    # Channel rows themselves are unfiltered and need not be fetched again.
    _ensure_cache_state(state)
    invalidate_catalog_cache(state)
    state.word_filter_cache = None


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


def _approved_video(row: dict, profile_id: str) -> dict:
    result = _video(row, profile_id)
    result.update({
        "view_count": int(row.get("view_count") or 0),
        "last_viewed_at": row.get("last_viewed_at"),
        "download_status": row.get("download_status") or "",
    })
    return result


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
    if not hasattr(state, "catalog_caches"):
        state.catalog_caches = {}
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


@router.post("/profiles")
async def admin_create_profile(request: Request):
    """Create a profile; ``pin`` is accepted only in the request body."""
    if not _admin_authorized(request):
        return _unauthorized()
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None:
        return _error("store_unavailable", 503)
    body = await _json_object(request)
    if body is None:
        return _error("invalid_json")

    raw_name = body.get("display_name", body.get("name"))
    if "display_name" in body and "name" in body and body["display_name"] != body["name"]:
        return _error("invalid_profile_name")
    name = _clean_profile_name(raw_name)
    if name is None:
        return _error("invalid_profile_name")
    pin = body.get("pin", "")
    if not _valid_pin(pin):
        # Do not include the supplied value in this response.
        return _error("invalid_pin")
    pin = pin or ""
    try:
        avatar = _avatar_updates(body)
    except ValueError as exc:
        return _error(str(exc))

    requested_id = body.get("profile_id", body.get("id"))
    if requested_id is None:
        profile_id = _profile_id_from_name(name)
        if not profile_id:
            return _error("invalid_profile_name")
    else:
        if not isinstance(requested_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,49}", requested_id):
            return _error("invalid_profile_id")
        profile_id = requested_id

    if video_store.get_profile(profile_id) is not None:
        return _error("profile_exists", 409)
    if any(
        (p.get("display_name") or "").casefold() == name.casefold()
        for p in video_store.get_profiles()
    ):
        return _error("profile_name_exists", 409)
    if not video_store.create_profile(
        profile_id,
        name,
        pin=pin,
        icon=avatar.get("avatar_icon", ""),
        color=avatar.get("avatar_color", ""),
    ):
        return _error("profile_exists", 409)
    # The first profile can migrate legacy ``default`` rows.  Invalidate all
    # caches so no old profile/catalog representation survives that migration.
    _invalidate_all_caches(request.app.state)
    return {"ok": True, "profile": _profile_public(video_store.get_profile(profile_id))}


@router.patch("/profiles/{profile_id}")
@router.post("/profiles/{profile_id}/rename")
async def admin_update_profile(request: Request, profile_id: str):
    """Update profile name, write-only PIN, and/or avatar fields."""
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    body = await _json_object(request)
    if body is None:
        return _error("invalid_json")

    has_name = "display_name" in body or "name" in body
    has_pin = "pin" in body
    has_avatar = any(
        key in body for key in ("avatar_icon", "avatar_color", "icon", "color")
    )
    if not has_name and not has_pin and not has_avatar:
        return _error("invalid_profile")
    raw_name = body.get("display_name", body.get("name"))
    if "display_name" in body and "name" in body and body["display_name"] != body["name"]:
        return _error("invalid_profile_name")
    name = _clean_profile_name(raw_name) if has_name else None
    if has_name and name is None:
        return _error("invalid_profile_name")
    new_pin = body.get("pin") if has_pin else None
    if has_pin and not _valid_pin(new_pin):
        return _error("invalid_pin")
    try:
        avatar = _avatar_updates(body)
    except ValueError as exc:
        return _error(str(exc))

    video_store = request.app.state.video_store
    if name is not None and any(
        p["id"] != profile_id and (p.get("display_name") or "").casefold() == name.casefold()
        for p in video_store.get_profiles()
    ):
        return _error("profile_name_exists", 409)
    changes = {}
    if has_name:
        changes["display_name"] = name
    if has_pin:
        # VideoStore.update_profile revokes all live device tokens whenever a
        # PIN is supplied, including clearing it.  Never return the value.
        changes["pin"] = new_pin or ""
    if changes and not video_store.update_profile(profile_id, **changes):
        return _error("profile_not_found", 404)
    if avatar and not video_store.update_profile_avatar(
        profile_id,
        icon=avatar.get("avatar_icon"),
        color=avatar.get("avatar_color"),
    ):
        return _error("profile_not_found", 404)
    return {"ok": True, "profile": _profile_public(video_store.get_profile(profile_id))}


@router.put("/profiles/{profile_id}/avatar")
@router.patch("/profiles/{profile_id}/avatar")
@router.post("/profiles/{profile_id}/avatar")
async def admin_update_avatar(request: Request, profile_id: str):
    """Update only the supplied avatar fields without touching PIN/devices."""
    if not _admin_authorized(request):
        return _unauthorized()
    _store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    body = await _json_object(request)
    if body is None:
        return _error("invalid_json")
    try:
        avatar = _avatar_updates(body)
    except ValueError as exc:
        return _error(str(exc))
    if not avatar:
        return _error("empty_update")
    video_store = request.app.state.video_store
    if not video_store.update_profile_avatar(
        profile_id,
        icon=avatar.get("avatar_icon"),
        color=avatar.get("avatar_color"),
    ):
        return _error("profile_not_found", 404)
    return {"ok": True, "profile": _profile_public(video_store.get_profile(profile_id))}


@router.delete("/profiles/{profile_id}")
async def admin_delete_profile(request: Request, profile_id: str):
    if not _admin_authorized(request):
        return _unauthorized()
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None:
        return _error("store_unavailable", 503)
    if video_store.get_profile(profile_id) is None:
        return _error("profile_not_found", 404)
    # VideoStore.delete_profile performs the existing cascade: videos, channels,
    # watch/search history, prefixed settings, and device tokens.
    if not video_store.delete_profile(profile_id):
        return _error("profile_not_found", 404)
    _invalidate_deleted_profile(request.app.state, profile_id)
    return {"ok": True, "profile_id": profile_id, "deleted": True}


@router.put("/profiles/{profile_id}/pin")
@router.post("/profiles/{profile_id}/pin")
async def admin_set_pin(request: Request, profile_id: str):
    """Set a profile PIN without returning or reflecting its value."""
    if not _admin_authorized(request):
        return _unauthorized()
    _store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    body = await _json_object(request)
    if body is None or "pin" not in body:
        return _error("invalid_pin")
    new_pin = body["pin"]
    if not _valid_pin(new_pin):
        # In particular, do not reflect an invalid PIN in a 422 response.
        return _error("invalid_pin")
    new_pin = new_pin or ""
    # Supplying a PIN also revokes the profile's live device tokens.
    if not request.app.state.video_store.update_profile(profile_id, pin=new_pin):
        return _error("profile_not_found", 404)
    return {"ok": True, "profile_id": profile_id, "has_pin": bool(new_pin)}


@router.delete("/profiles/{profile_id}/pin")
async def admin_clear_pin(request: Request, profile_id: str):
    """Clear a profile PIN and revoke its live device tokens."""
    if not _admin_authorized(request):
        return _unauthorized()
    _store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    # An explicit empty PIN is a write, so update_profile revokes devices too.
    if not request.app.state.video_store.update_profile(profile_id, pin=""):
        return _error("profile_not_found", 404)
    return {"ok": True, "profile_id": profile_id, "has_pin": False}


def _timezone(request: Request) -> str:
    wl_cfg = getattr(request.app.state, "wl_config", None)
    return getattr(wl_cfg, "timezone", "") or ""


def _setting_key(day: str | None, key: str) -> str:
    return f"{day}_{key}" if day else key


def _effective_setting(store: ChildStore, day: str | None, key: str) -> str:
    return store.get_setting(_setting_key(day, key), "") or store.get_setting(key, "")


def _parse_limit(value, day: str | None) -> tuple[str, int]:
    """Return a stored limit and its numeric value.

    Global ``off``/zero is an explicit disabled value (``0``).  A day-level
    ``off``/zero clears the override so the normal default applies instead.
    """
    if isinstance(value, bool):
        raise ValueError("boolean is not a limit")
    if value is None:
        # JSON null clears the profile override; off/zero below remain explicit
        # disabled values globally and fallback-clearing values for a day.
        return "", 0
    if isinstance(value, str):
        raw = value.strip()
        if not raw or raw.casefold() == "off" or raw == "0":
            return ("" if day else "0"), 0
        if not raw.isdigit():
            raise ValueError("limit must be minutes or off")
        minutes = int(raw)
    elif isinstance(value, int):
        minutes = value
    else:
        raise ValueError("limit must be minutes or off")
    if minutes < 0:
        raise ValueError("limit cannot be negative")
    if minutes == 0:
        return ("" if day else "0"), 0
    return str(minutes), minutes


def _parse_schedule(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        raise ValueError("boolean is not a time")
    raw = str(value).strip()
    if not raw or raw.casefold() == "off":
        return ""
    parsed = parse_time_input(raw)
    if parsed is None:
        raise ValueError("invalid time")
    return parsed


def _validate_bonus_amount(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > 480:
        raise ValueError("bonus must be 1..480 minutes")
    return value


def _bonus_update(store: ChildStore, request: Request, amount: int) -> dict:
    """Calculate a bonus update without writing any settings."""
    amount = _validate_bonus_amount(amount)
    today = get_today_str(_timezone(request))
    # get_bonus_minutes implements the existing date-scoped bonus semantics.
    total = get_bonus_minutes(store, today) + amount
    return {"date": today, "minutes": total}


def _write_bonus(store: ChildStore, bonus: dict) -> None:
    store.set_setting("daily_bonus_minutes", str(bonus["minutes"]))
    store.set_setting("daily_bonus_date", bonus["date"])


def _clear_bonus(store: ChildStore) -> None:
    store.set_setting("daily_bonus_minutes", "")
    store.set_setting("daily_bonus_date", "")


def _add_bonus(store: ChildStore, request: Request, amount: int) -> dict:
    bonus = _bonus_update(store, request, amount)
    _write_bonus(store, bonus)
    return bonus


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
            "avatar_icon": profile.get("avatar_icon") or "",
            "avatar_color": profile.get("avatar_color") or "",
            "stats": _stats(store),
            "pending_requests": pending,
            "channels": _channels(store),
            "devices": _devices(video_store, profile_id),
            "settings": _settings(store),
            "shorts_enabled": shorts_enabled_for_profile(request, store),
            "autoload_enabled": autoload_enabled_for_profile(request, store),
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


@router.get("/starter-channels")
async def admin_starter_channels(request: Request):
    """List the YAML-backed starter catalog for trusted admin clients."""
    if not _admin_authorized(request):
        return _unauthorized()
    return {"ok": True, "channels": load_starter_channels(_STARTER_CHANNELS_PATH)}


@router.post("/profiles/{profile_id}/starter-channels")
async def admin_starter_import(request: Request, profile_id: str):
    """Import one catalog channel after canonical YouTube resolution."""
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    body = await _json_object(request)
    if body is None:
        return _error("invalid_json")
    handle = body.get("handle")
    if not isinstance(handle, str) or not handle.strip():
        return _error("invalid_handle")
    handle = handle.strip()
    starter = next(
        (
            channel for channel in load_starter_channels(_STARTER_CHANNELS_PATH)
            if channel.get("handle", "").casefold() == handle.casefold()
        ),
        None,
    )
    if starter is None:
        return _error("starter_not_found", 404)

    requested_handle = handle.casefold()
    channels = _channels(store)
    if any(
        channel["status"] == "blocked"
        and channel["handle"].casefold() == requested_handle
        for channel in channels
    ):
        return _error("channel_blocked", 409)
    existing_allowed = [
        channel for channel in channels
        if channel["status"] == "allowed"
        and channel["handle"].casefold() == requested_handle
        and all(channel.get(key) for key in ("name", "channel_id", "handle"))
    ]
    if len(existing_allowed) > 1:
        return _error("channel_conflict", 409)
    if len(existing_allowed) == 1:
        existing = existing_allowed[0]
        existing_id = existing["channel_id"].casefold()
        existing_name = existing["name"].casefold()
        if any(
            channel["status"] == "blocked" and (
                (channel["channel_id"] and channel["channel_id"].casefold() == existing_id)
                or channel["handle"].casefold() == requested_handle
                or channel["name"].casefold() == existing_name
            )
            for channel in channels
        ):
            return _error("channel_blocked", 409)
        return {
            "ok": True,
            "profile_id": profile_id,
            "imported": False,
            "already_imported": True,
            "channel": existing,
        }

    from youtube.extractor import resolve_channel_handle

    try:
        info = await resolve_channel_handle(starter["handle"])
    except Exception:
        return _error("starter_resolution_failed", 502)
    if not isinstance(info, dict):
        return _error("starter_resolution_failed", 502)
    metadata = [info.get(key) for key in ("channel_name", "channel_id", "handle")]
    if any(not isinstance(value, str) or not value.strip() for value in metadata):
        return _error("starter_resolution_failed", 502)
    name, channel_id, canonical_handle = (value.strip() for value in metadata)
    if re.fullmatch(r"@[\w.-]+", canonical_handle) is None:
        return _error("starter_resolution_failed", 502)
    resolved_id = channel_id.casefold()
    resolved_handle = canonical_handle.casefold()
    if resolved_handle != requested_handle:
        return _error("starter_resolution_failed", 502)
    resolved_name = name.casefold()
    if any(
        channel["status"] == "blocked" and (
            (channel["channel_id"] and channel["channel_id"].casefold() == resolved_id)
            or channel["handle"].casefold() == resolved_handle
            or channel["name"].casefold() == resolved_name
        )
        for channel in channels
    ):
        return _error("channel_blocked", 409)
    if any(
        channel["status"] == "allowed"
        and channel["name"].casefold() == resolved_name
        and channel["channel_id"].casefold() != resolved_id
        for channel in channels
    ):
        return _error("channel_conflict", 409)
    if not store.add_channel(
        name,
        "allowed",
        channel_id=channel_id,
        handle=canonical_handle,
        category=starter.get("category"),
    ):
        return _error("store_unavailable", 503)
    _invalidate_channel(request.app.state, profile_id)
    return {
        "ok": True,
        "profile_id": profile_id,
        "imported": True,
        "already_imported": False,
        "channel": {
            "name": name,
            "status": "allowed",
            "channel_id": channel_id,
            "handle": canonical_handle,
            "category": starter.get("category") or "",
        },
    }


@router.get("/word-filters")
@router.get("/filters")
async def admin_word_filters(request: Request):
    """List global word filters. ``/filters`` is a supported alias for ``/word-filters``."""
    if not _admin_authorized(request):
        return _unauthorized()
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None:
        return _error("store_unavailable", 503)
    words = video_store.get_word_filters()
    return {"ok": True, "word_filters": words}


@router.post("/word-filters")
@router.post("/filters")
async def admin_add_word_filter(request: Request, body: WordFilterBody):
    """Add a global word filter. ``/filters`` is a supported alias for ``/word-filters``."""
    if not _admin_authorized(request):
        return _unauthorized()
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None:
        return _error("store_unavailable", 503)
    word = body.word.strip()
    if not word:
        return _error("invalid_word_filter")
    added = video_store.add_word_filter(word)
    _invalidate_word_filters(request.app.state)
    return {
        "ok": True,
        "added": added,
        "word": word.lower(),
        "word_filters": video_store.get_word_filters(),
    }


async def _remove_word_filter(request: Request, word: str):
    if not _admin_authorized(request):
        return _unauthorized()
    video_store = getattr(request.app.state, "video_store", None)
    if video_store is None:
        return _error("store_unavailable", 503)
    word = word.strip()
    if not word:
        return _error("invalid_word_filter")
    if not video_store.remove_word_filter(word):
        return _error("word_filter_not_found", 404)
    _invalidate_word_filters(request.app.state)
    return {
        "ok": True,
        "removed": True,
        "word": word.lower(),
        "word_filters": video_store.get_word_filters(),
    }


@router.delete("/word-filters/{word}")
@router.delete("/filters/{word}")
async def admin_remove_word_filter(request: Request, word: str):
    """Remove by path. ``/filters/{word}`` is a supported alias for ``/word-filters/{word}``."""
    return await _remove_word_filter(request, word)


@router.delete("/word-filters")
@router.delete("/filters")
async def admin_remove_word_filter_body(request: Request, body: WordFilterBody):
    """Remove from a JSON body. ``/filters`` is a supported alias for ``/word-filters``."""
    return await _remove_word_filter(request, body.word)


@router.post("/word-filters/remove")
@router.post("/filters/remove")
async def admin_remove_word_filter_action(request: Request, body: WordFilterBody):
    """Remove via the action. ``/filters/remove`` is a supported alias for ``/word-filters/remove``."""
    return await _remove_word_filter(request, body.word)


@router.get("/profiles/{profile_id}/settings")
async def admin_read_settings(request: Request, profile_id: str):
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    return {
        "ok": True,
        "profile_id": profile_id,
        "settings": _settings(store),
        "shorts_enabled": shorts_enabled_for_profile(request, store),
        "autoload_enabled": autoload_enabled_for_profile(request, store),
    }


@router.put("/profiles/{profile_id}/settings")
@router.patch("/profiles/{profile_id}/settings")
@router.post("/profiles/{profile_id}/settings")
async def admin_write_settings(request: Request, profile_id: str, body: ProfileSettingsBody):
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    fields = body.model_fields_set.intersection({"shorts_enabled", "autoload_enabled"})
    if not fields:
        return _error("empty_update")
    for key in fields:
        value = getattr(body, key)
        # Null clears the override; the native helpers then use their defaults.
        store.set_setting(key, "" if value is None else str(value).lower())
    if "shorts_enabled" in fields:
        # Shorts also controls whether channel Shorts are fetched/cached.
        _invalidate_channel(request.app.state, profile_id)
    return {
        "ok": True,
        "profile_id": profile_id,
        "settings": _settings(store),
        "shorts_enabled": shorts_enabled_for_profile(request, store),
        "autoload_enabled": autoload_enabled_for_profile(request, store),
    }


@router.post("/profiles/{profile_id}/time/bonus")
@router.put("/profiles/{profile_id}/time/bonus")
async def admin_add_bonus(request: Request, profile_id: str, body: BonusBody):
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    fields = body.model_fields_set.intersection({"minutes", "bonus_minutes"})
    if not fields:
        return _error("invalid_bonus")
    values = [
        getattr(body, key) for key in ("minutes", "bonus_minutes") if key in fields
    ]
    if all(value is None for value in values):
        bonus = {"date": get_today_str(_timezone(request)), "minutes": 0}
        _clear_bonus(store)
    else:
        if any(value is None for value in values) or any(
            value != values[0] for value in values[1:]
        ):
            return _error("invalid_bonus")
        try:
            amount = _validate_bonus_amount(values[0])
            bonus = _add_bonus(store, request, amount)
        except (TypeError, ValueError):
            return _error("invalid_bonus")
    return {
        "ok": True,
        "profile_id": profile_id,
        "bonus": bonus,
        "settings": _settings(store),
    }


@router.get("/profiles/{profile_id}/time")
async def admin_read_time(request: Request, profile_id: str):
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    days = {}
    for day in _DAY_NAMES:
        overrides = {
            key: store.get_setting(f"{day}_{key}", "")
            for key in _DAY_SETTING_KEYS
            if store.get_setting(f"{day}_{key}", "") != ""
        }
        if overrides:
            days[day] = overrides
    return {
        "ok": True,
        "profile_id": profile_id,
        "settings": _settings(store),
        "days": days,
        "time": _time_status(request, store),
    }


@router.get("/profiles/{profile_id}/time/{day}")
async def admin_read_day_time(request: Request, profile_id: str, day: str):
    if not _admin_authorized(request):
        return _unauthorized()
    if day not in _DAY_NAMES:
        return _error("invalid_day")
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    overrides = {
        key: store.get_setting(f"{day}_{key}", "")
        for key in _DAY_SETTING_KEYS
        if store.get_setting(f"{day}_{key}", "") != ""
    }
    effective = {key: _effective_setting(store, day, key) for key in _DAY_SETTING_KEYS}
    return {"ok": True, "profile_id": profile_id, "day": day,
            "overrides": overrides, "effective": effective}


@router.put("/profiles/{profile_id}/time")
@router.patch("/profiles/{profile_id}/time")
@router.post("/profiles/{profile_id}/time")
@router.put("/profiles/{profile_id}/time/{day}")
@router.patch("/profiles/{profile_id}/time/{day}")
@router.post("/profiles/{profile_id}/time/{day}")
async def admin_write_time(
    request: Request,
    profile_id: str,
    body: TimeSettingsBody,
    day: str | None = None,
):
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    if day and body.day and day != body.day:
        return _error("conflicting_day")
    selected_day = day or body.day
    if selected_day is not None and selected_day not in _DAY_NAMES:
        return _error("invalid_day")

    fields = body.model_fields_set
    limit_keys = ("daily_limit_minutes", "edu_limit_minutes", "fun_limit_minutes")
    cleared_limits = {
        key for key in limit_keys
        if key in fields and getattr(body, key) is None
    }
    schedule_keys = ("schedule_start", "schedule_end")
    if body.off:
        if any(key in fields for key in (*limit_keys, *schedule_keys, "bonus_minutes")):
            return _error("conflicting_fields")
        # Match /time off versus /time <day> off: global limits are disabled,
        # while day-level off removes overrides and restores default fallback.
        keys_to_clear = _DAY_SETTING_KEYS if selected_day else limit_keys
        for key in keys_to_clear:
            store.set_setting(_setting_key(selected_day, key), "" if selected_day else "0")
        return {"ok": True, "profile_id": profile_id, "day": selected_day,
                "settings": _settings(store)}

    updates: dict[str, str] = {}
    positive_flat = False
    positive_categories = []
    for key in limit_keys:
        if key not in fields:
            continue
        try:
            stored, minutes = _parse_limit(getattr(body, key), selected_day)
        except ValueError:
            return _error("invalid_limit")
        updates[key] = stored
        if minutes > 0:
            if key == "daily_limit_minutes":
                positive_flat = True
            else:
                positive_categories.append(key)
    if positive_flat and positive_categories:
        return _error("conflicting_limits")
    if positive_flat and selected_day:
        # Clearing a day category override can expose a positive global
        # category budget and reactivate category mode.  That conflicts with
        # the requested flat cap; reject before any write instead of silently
        # discarding the explicit ``null``.
        for key in ("edu_limit_minutes", "fun_limit_minutes"):
            if key not in cleared_limits:
                continue
            fallback = store.get_setting(key, "")
            try:
                fallback_positive = int(fallback) > 0
            except (TypeError, ValueError):
                fallback_positive = False
            if fallback_positive:
                return _error("conflicting_limits")
    if positive_flat:
        # Simple mode replaces category budgets.  Write an explicit zero for
        # the other mode, including when the request also says ``off``: an
        # empty day override would inherit the global category budgets.
        for key in ("edu_limit_minutes", "fun_limit_minutes"):
            if key not in cleared_limits:
                updates[key] = "0"
    elif positive_categories:
        # Category mode replaces the flat daily cap, including for a day
        # override where an empty value would incorrectly inherit that cap.
        # An explicit null is a clear request and must keep restoring fallback.
        if "daily_limit_minutes" not in cleared_limits:
            updates["daily_limit_minutes"] = "0"

    schedule_updates: dict[str, str] = {}
    for key in schedule_keys:
        if key not in fields:
            continue
        try:
            schedule_updates[key] = _parse_schedule(getattr(body, key))
        except ValueError:
            return _error("invalid_time")
    if schedule_updates:
        # Validate the schedule clients will actually read after a day override
        # is cleared: an empty day value falls back to the global setting.
        effective_schedule = {
            key: _effective_setting(store, selected_day, key) for key in schedule_keys
        }
        for key, value in schedule_updates.items():
            effective_schedule[key] = (
                store.get_setting(key, "") if selected_day and value == "" else value
            )
        start = effective_schedule["schedule_start"]
        end = effective_schedule["schedule_end"]
        if start and end and start == end:
            return _error("schedule_start_equals_end")

    bonus_amount = None
    bonus = None
    bonus_clear = False
    if "bonus_minutes" in fields:
        if body.bonus_minutes is None:
            bonus_clear = True
        else:
            try:
                bonus_amount = _validate_bonus_amount(body.bonus_minutes)
                # Read and validate the existing bonus before any other write.  A
                # corrupt legacy value must not turn a combined request into a
                # partial update or a 500 after the limits were saved.
                bonus = _bonus_update(store, request, bonus_amount)
            except (TypeError, ValueError):
                return _error("invalid_bonus")
    if not updates and not schedule_updates and bonus_amount is None and not bonus_clear:
        return _error("empty_update")

    # All validation is complete before the first write.
    for key, value in {**updates, **schedule_updates}.items():
        store.set_setting(_setting_key(selected_day, key), value)
    if bonus_clear:
        _clear_bonus(store)
    elif bonus is not None:
        _write_bonus(store, bonus)
    result = {"ok": True, "profile_id": profile_id, "day": selected_day,
              "settings": _settings(store)}
    if bonus is not None:
        result["bonus"] = bonus
    return result


@router.get("/profiles/{profile_id}/search-history")
async def admin_profile_search_history(
    request: Request,
    profile_id: str,
    days: int = Query(7, ge=1, le=365),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=100000),
):
    """Recent searches for one profile, newest first."""
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    rows, total = store.get_recent_searches_page(
        days=days, limit=limit, offset=offset
    )
    items = [
        {
            "query": row.get("query") or "",
            "result_count": int(row.get("result_count") or 0),
            "searched_at": row.get("searched_at") or "",
            "profile_id": row.get("profile_id") or profile_id,
        }
        for row in rows
    ]
    return {
        "ok": True,
        "profile_id": profile_id,
        "days": days,
        "items": items,
        "total": total,
        "count": len(items),
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
    }


@router.get("/profiles/{profile_id}/watch-history")
async def admin_profile_watch_history(
    request: Request,
    profile_id: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=100000),
):
    """Stable paginated watch history for one profile."""
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    rows, total = store.get_watch_history_page(limit=limit, offset=offset)
    return {
        "ok": True,
        "profile_id": profile_id,
        "items": [_approved_video(row, profile_id) for row in rows],
        "total": total,
        "count": len(rows),
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(rows) < total,
    }


@router.get("/profiles/{profile_id}/activity")
async def admin_profile_activity(
    request: Request,
    profile_id: str,
    days: int = Query(7, ge=1, le=365),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=100000),
):
    """Recent video requests for one profile, newest first."""
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    rows, total = store.get_recent_activity_page(
        days=days, limit=limit, offset=offset
    )
    items = []
    for row in rows:
        item = _video(row, profile_id)
        item["view_count"] = int(row.get("view_count") or 0)
        items.append(item)
    return {
        "ok": True,
        "profile_id": profile_id,
        "days": days,
        "items": items,
        "total": total,
        "count": len(items),
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
    }


@router.get("/profiles/{profile_id}/videos/approved")
@router.get("/profiles/{profile_id}/approved-videos")
async def admin_approved_videos(
    request: Request,
    profile_id: str,
    q: str = Query("", max_length=200),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=100000),
):
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    query = q.strip()
    rows, total = store.get_approved_page(
        page_size=limit, offset=offset, query=query
    )
    return {
        "ok": True,
        "profile_id": profile_id,
        "videos": [_approved_video(row, profile_id) for row in rows],
        "total": total,
        "count": len(rows),
        "query": query,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(rows) < total,
    }


@router.patch("/profiles/{profile_id}/channels/{channel}")
async def admin_channel_category(request: Request, profile_id: str, channel: str,
                                 body: ChannelCategoryBody):
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    current = _find_channel(store, channel)
    if current is None:
        return _error("channel_not_found", 404)
    if current["status"] != "allowed":
        return _error("channel_not_allowed", 409)
    store.set_channel_category(current["name"], body.category)
    videos_updated = store.set_channel_videos_category(
        current["name"], body.category, channel_id=current["channel_id"] or ""
    )
    _invalidate_channel(request.app.state, profile_id)
    return {
        "ok": True,
        "profile_id": profile_id,
        "channel": _find_channel(store, current["name"]),
        "videos_updated": videos_updated,
    }


async def _remove_channel(request: Request, profile_id: str, name_or_handle: str,
                          body: ChannelRemoveBody | None = None):
    if not _admin_authorized(request):
        return _unauthorized()
    store, error = _profile_context(request, profile_id)
    if error is not None:
        return error
    name_or_handle = name_or_handle.strip()
    if not name_or_handle:
        return _error("invalid_channel_name")
    canonical_id = (
        body.channel_id.strip()
        if body is not None and body.channel_id and body.channel_id.strip()
        else None
    )
    matches = _find_channel_matches(
        store, name_or_handle, include_channel_id=True, channel_id=canonical_id
    )
    if len(matches) > 1:
        return _error("invalid_channel_name")
    current = matches[0] if matches else None
    if current is None:
        return _error("channel_not_found", 404)
    if body is not None:
        for alias in (body.name, body.channel, body.handle):
            if not alias or not alias.strip():
                continue
            alias_current = _find_channel(
                store, alias.strip(), include_channel_id=True
            )
            if alias_current is None or alias_current != current:
                return _error("invalid_channel_name")
    if not store.remove_channel(
        current["name"], channel_id=current["channel_id"] or ""
    ):
        return _error("channel_not_found", 404)
    deleted_videos = 0
    if current["status"] == "allowed":
        # This is the existing unallow behavior: approved rows fetched through
        # an allowlisted channel are removed from that profile's catalog too.
        deleted_videos = store.delete_channel_videos(
            current["name"], channel_id=current["channel_id"] or ""
        )
    _invalidate_channel(request.app.state, profile_id)
    return {
        "ok": True,
        "profile_id": profile_id,
        "channel": current,
        "deleted_videos": deleted_videos,
    }


@router.delete("/profiles/{profile_id}/channels/{channel}")
async def admin_remove_channel(request: Request, profile_id: str, channel: str):
    """Remove by path using a channel ID, name, or handle."""
    return await _remove_channel(request, profile_id, channel)


async def _channel_remove_body_value(body: ChannelRemoveBody) -> str | None:
    if body.channel_id and body.channel_id.strip():
        return body.channel_id.strip()
    values = [value.strip() for value in (body.name, body.channel, body.handle)
              if value and value.strip()]
    if not values:
        return None
    return values[0]


@router.delete("/profiles/{profile_id}/channels")
async def admin_remove_channel_body(request: Request, profile_id: str, body: ChannelRemoveBody):
    """Remove with canonical ``channel_id``; ``name``, ``channel`` and ``handle`` are supported aliases."""
    value = await _channel_remove_body_value(body)
    if value is None:
        return _error("invalid_channel_name")
    return await _remove_channel(request, profile_id, value, body=body)


@router.post("/profiles/{profile_id}/channels/remove")
async def admin_remove_channel_action(request: Request, profile_id: str, body: ChannelRemoveBody):
    """Remove with canonical ``channel_id``; ``name``, ``channel`` and ``handle`` are supported aliases."""
    value = await _channel_remove_body_value(body)
    if value is None:
        return _error("invalid_channel_name")
    return await _remove_channel(request, profile_id, value, body=body)


@router.post("/profiles/{profile_id}/videos/{video_id}/status")
async def admin_video_status(
    request: Request,
    profile_id: str,
    video_id: str,
    body: VideoStatusBody,
):
    if not _admin_authorized(request):
        return _unauthorized()
    if not VIDEO_ID_RE.match(video_id):
        return JSONResponse({"error": "invalid_video_id"}, status_code=400)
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
    channel = _find_channel(store, name) or {
        "name": name, "status": body.status, "channel_id": body.channel_id or "",
        "handle": body.handle or "", "category": body.category or "",
    }
    videos_updated = 0
    if body.category is not None:
        # Keep the channel default and existing video overrides in sync.  The
        # store helper uses channel_id when available, avoiding same-name
        # channels with different YouTube identities.
        videos_updated = store.set_channel_videos_category(
            channel["name"], body.category, channel_id=channel["channel_id"] or ""
        )
    _invalidate_channel(request.app.state, profile_id)
    return {
        "ok": True,
        "profile_id": profile_id,
        "name": name,
        "status": body.status,
        "channel": channel,
        "videos_updated": videos_updated,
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
