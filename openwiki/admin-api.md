---
type: system
title: Trusted admin API and Home Assistant integration
description: The dedicated bearer-only /api/v1/admin API, its safe response contracts, administrative mutations, side effects, and relationship to Home Assistant.
tags: [admin, api, home-assistant, authentication, profiles]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-31T14:08:15.645Z
---

# Trusted admin API and Home Assistant integration

`web/routers/api_admin.py` registers a separate administration API under `/api/v1/admin`. It is mounted by `web/app.py` alongside, but independently from, the native child API in `api-v1.md`. The browser application and native clients use the routes and credentials described in [web-app.md](web-app.md) and [api-v1.md](api-v1.md); neither is an alias for this admin API.

## Authentication and response safety

Every admin route requires `Authorization: Bearer <admin token>`. `PinAuthMiddleware` checks that credential only on the admin prefix and rejects an empty or mismatched token before the route handler. The router's own `AdminRoute` guard also authenticates before FastAPI parses or validates a body, so an embedded app cannot turn an invalid unauthenticated request into a validation response. Child cookies and child device tokens are never fallback credentials, and the admin token is rejected on child routes.

Early 401 responses include the same security headers as normal responses. Admin responses use explicit allowlists rather than serializing database rows. In particular, snapshot profiles expose `has_pin`, not a PIN; device entries omit token hashes; and settings omit session secrets and other internal bookkeeping. Video, report, and channel responses likewise expose only their documented public fields.

The configured credential is `homeassistant.admin_token` in YAML, with `BRG_HA_ADMIN_TOKEN` as the fallback. An empty token does not enable authentication; it rejects admin credentials. See [configuration.md](configuration.md) for precedence and secret handling.

## Snapshot

`GET /api/v1/admin/snapshot` returns:

- `server`: `name`, `app`, `version`, and `local_playback`;
- `profiles`: one safe object per profile with identity, avatar, PIN presence, statistics, pending requests, channels, devices, safe settings, effective Shorts/autoload values, and calculated time status;
- `pending_requests`: a global, newest-first list combining the profiles' pending videos.

The profile `time` object includes category or daily budget information, schedule information, `next_start`, and the HA-friendly `allowed` and `exceeded` booleans. The snapshot is an aggregate read model, not a raw database export.

## Profiles, avatars, and PINs

- `POST /api/v1/admin/profiles` creates a profile. It accepts `display_name` (or `name`), an optional `pin`, optional avatar fields, and an optional requested profile ID subject to validation and uniqueness checks.
- `PATCH /api/v1/admin/profiles/{profile_id}` and `POST /api/v1/admin/profiles/{profile_id}/rename` update name, PIN, and/or avatar fields.
- `PUT`, `PATCH`, or `POST /api/v1/admin/profiles/{profile_id}/avatar` updates only avatar fields and leaves PINs and devices unchanged. Canonical fields are `avatar_icon` and `avatar_color`; `icon` and `color` are aliases, and conflicting aliases are rejected.
- `DELETE /api/v1/admin/profiles/{profile_id}` deletes the profile and its profile-scoped videos, channels, history, settings, and device tokens, then invalidates only that profile's caches.
- `PUT` or `POST /api/v1/admin/profiles/{profile_id}/pin` sets a PIN; `DELETE .../pin` clears it. PINs are write-only: responses return `has_pin`, never the submitted value. Supplying or clearing a PIN revokes the profile's live device tokens.

Avatar names are validated against the application's allowlists. Empty or null avatar values clear a field, while malformed updates are rejected before writes. Profile names and IDs have explicit validation and conflict handling.

## Starter channels and global word filters

`GET /api/v1/admin/starter-channels` reads the repository's YAML-backed starter catalog through the shared loader. `POST /api/v1/admin/profiles/{profile_id}/starter-channels` imports one catalog entry into the target profile after resolving its canonical YouTube name, ID, and handle. Resolution failures are atomic, existing complete allowed entries are idempotent, blocked or conflicting channels are rejected, and successful writes invalidate only the target profile's channel/catalog caches.

Global word filters are available at both `/word-filters` and the supported `/filters` alias:

- `GET` lists filters;
- `POST` adds a filter from `{"word": "..."}`;
- `DELETE` removes by path (`/{word}`) or JSON body, and `POST /remove` is another removal form.

These filters are global, not per-profile. Add and removal operations invalidate the catalog and word-filter caches.

## Per-profile settings and time

`GET /api/v1/admin/profiles/{profile_id}/settings` returns safe stored settings plus effective Shorts and autoload values. `PUT`, `PATCH`, or `POST` on the same path writes only `shorts_enabled` and `autoload_enabled`; omitted fields remain unchanged, while JSON `null` explicitly clears an override. Changing Shorts invalidates the target profile's channel and catalog caches.

Time routes use the same profile prefix:

- `GET .../time` returns safe settings, day overrides, and calculated time status;
- `GET .../time/{day}` returns one day's overrides and effective values;
- `PUT`, `PATCH`, or `POST` on either path writes global or day-specific limits, schedules, and bonuses;
- `POST` or `PUT .../time/bonus` adds today's bonus (or clears it with null values).

Limits accept the application's minute/off representations. Global `off`/zero disables the global limit, whereas day-level `off`/zero clears the day override so the normal fallback applies. Positive flat and category limits are mutually exclusive; mode switches write explicit zeroes for the other mode so fallback cannot accidentally re-enable it. An explicit JSON `null` clears the selected override and restores the normal fallback. On a day route, combining a positive flat limit with `null` for a category whose global fallback is positive returns `400` with `conflicting_limits` before any write, so category mode cannot silently replace the requested flat cap. Schedule and bonus validation is completed before any write, preventing partial updates. Day overrides use the existing `ChildStore` prefixing and default-profile legacy fallback rules described in [data-layer.md](data-layer.md).

## Videos, channels, and devices

`POST /api/v1/admin/profiles/{profile_id}/videos/{video_id}/status` accepts `approved`, `denied`, or `pending`, with optional `edu` or `fun` category. `denied` covers both refusal and revocation of an approved video. The route validates the video ID and profile/video existence, updates status/category, and invalidates the target profile's catalog cache.

A transition into `approved` invokes the download callback. A transition out of `approved` invokes the delete callback only when no other profile still approves the shared video; otherwise the local file is preserved. These callbacks are the downloader lifecycle hooks wired by the application, not additional HTTP routes.

`POST /api/v1/admin/profiles/{profile_id}/channels` adds or updates an allowed/blocked channel with optional `channel_id`, `handle`, and `category`. `PATCH .../channels/{channel}` changes an allowed channel's category and propagates it to its videos. Removal is available by path, JSON body, or `/channels/remove`; `channel_id` is canonical, while `name`, `channel`, and `handle` are aliases that must identify the same unique channel. Removing an allowed channel also removes its matching videos from that target profile only, and invalidates only that profile's caches.

`DELETE /api/v1/admin/devices/{device_id}` revokes a native device token by its public row ID. It does not expose or require the token or its hash.

## Approved videos and reports

Approved-video reads are available at `GET .../videos/approved` and the alias `GET .../approved-videos`. Both accept `q`, `limit`, and `offset`, and return `videos`, `total`, `count`, `query`, `limit`, `offset`, and `has_more` in a stable profile-scoped page.

Profile report reads are:

- `GET .../activity`: recent video requests, with `days`, `limit`, and `offset`;
- `GET .../watch-history`: stable watch history pages with `limit` and `offset`;
- `GET .../search-history`: recent searches, with `days`, `limit`, and `offset`.

All three return an allowlisted `items` list plus `total`, `count`, `limit`, `offset`, and `has_more`; the first and last also return `days`. Pagination bounds are enforced by the routes, and day filters are read-only rather than retention/pruning operations.

## Home Assistant boundary

The dated audit in `docs/ha-admin-parity.md` describes four core HA HTTP operations: snapshot read, video-status write, channel write, and device revocation. HA's refresh service/button invokes coordinator refresh; it is not a fifth TubeTamer HTTP route. The extended TubeTamer routes above are not automatically HA client capabilities or services. The audit is a documentation comparison at recorded revisions, not proof of a live deployment or authorization to change Home Assistant. Telegram commands and confirmations are separate parent-bot behavior, not admin API parity.

## Tests

`tests/test_api_admin.py` covers route registration, dedicated authentication and credential separation, early 401 security headers, snapshot allowlists, profile/PIN/avatar behavior, deletion and cache isolation, starter imports, global filters and aliases, settings/time validation, bonus semantics, stable reports and approved-video pagination, channel writes/removal, video callbacks and shared-file preservation, and device revocation. The other `test_api_v1*.py` modules concern the separate child/native API and should not be treated as admin or HA integration coverage.
