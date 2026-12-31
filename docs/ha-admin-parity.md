# Home Assistant admin parity audit

**Issue:** GitHub `fcrozat/tubetamer#13` — *Auditer la parité de l’intégration HA*
**Audit date:** 2026-12-31 (UTC)
**Deliverable:** documentation only; no HA implementation or HA checkout changes.

## Reference revisions and method

The findings below describe source at the following exact revisions, not an unverified running deployment:

| Side | Checkout inspected | Branch | Commit inspected | Commit date |
| --- | --- | --- | --- | --- |
| TubeTamer (TT) | `/home/cooper/checkout/tubetamer-ticket-13` | `ticket/13-ha-audit` | `1c629d97c4f142d3c2b1f879ab1eb8332b846804` | 2026-12-31T12:35:45+01:00 |
| Home Assistant (HA) | `/home/cooper/checkout/ha-tubetamer` (read-only) | `main` | `c41ef37d4a46f8308ca02b9613589ab72d63a222` | 2026-12-30T19:21:32+01:00 |

TT source inspected includes `web/routers/api_admin.py`, `web/app.py`, `web/middleware.py`, `web/routers/api_v1.py`, `tests/test_api_admin.py`, `docs/configuration.md`, and `docs/telegram-commands.md`. HA source inspected includes every file under `custom_components/tubetamer/`, all files under `tests/`, `README.md`, and `dashboard.example.yaml`.

No live TT/HA interoperability test, deployed-version check, or external-branch compatibility check was performed. The HA checkout was inspected only; its tests are referenced below but were not used as a substitute for the required TT suite.

## Executive finding

- TT exposes a broad admin API under `/api/v1/admin`. The HA client at the inspected HA commit has **four HTTP operations**: snapshot read, video-status write, channel write, and device revocation. Those four TT routes exist and have matching client methods.
- The HA integration also has a `refresh` service and refresh button. They call the coordinator refresh; they are **not** a fifth TT HTTP route.
- The documented HA MVP is therefore aligned on its four core admin calls. The extended TT admin routes are not generally called by this HA client, and HA does not expose corresponding services or entities for them. This is an HA-side scope gap, not a reason to change TT in this ticket.
- Route parity is not Telegram parity. Telegram commands, notifications, inline confirmations, setup wizards, and day-copy UX are separate parent-bot behavior documented in `docs/telegram-commands.md`. They must not be counted as HA admin routes or as automatically required HA features.
- The child/native API in `web/routers/api_v1.py` is also separate. It uses profile PINs and native-device tokens; the HA admin client uses the dedicated admin bearer token and must not be treated as a child client.

### Priority key for possible follow-up

Priorities describe a possible **separate HA ticket after approval**, not work authorized by this audit:

- **P0:** blocker for the currently documented HA MVP or a security/core-contract defect. None was identified from the inspected source for the four core calls.
- **P1:** needed before claiming full Telegram/parent-workflow replacement.
- **P2:** useful admin monitoring or management extension.
- **P3:** documentation, test, or lifecycle hardening.

The HA `README.md` itself calls the integration an initial admin MVP; P1 items are not silently included in that MVP.

## What is actually needed from HA

The current HA documentation describes a MVP with dedicated-token configuration, aggregated snapshot monitoring, the core approval/channel/device actions, refresh, a dashboard example, and tests. Those are the features to preserve and verify first.

The following are **scope decisions, not automatic requirements**:

1. **Telegram parity:** reproducing every bot command and inline interaction is a larger product decision. In particular, `/setup`, notification buttons, destructive-action confirmation UX, and `/time <day> copy ...` are documented Telegram behavior, not capabilities supplied by the admin router.
2. **TT admin routes:** a route can exist and be tested on TT without HA using it. The matrix below records that distinction explicitly.
3. **HA features actually needed:** start with the documented MVP. Add extended profile, filter, time, starter, report, or channel-management features only after their product value and HA UX are approved in separate tickets.

## Route/client capability matrix

All routes in this matrix are under the TT admin prefix and require the dedicated admin bearer credential. The common authentication implementation is in `web/middleware.py` and `web/routers/api_admin.py`; child cookies and child device tokens are not fallback credentials.

Status meanings:

- **Aligned:** the inspected HA client has a matching call and an HA service/entity consumer for the current MVP.
- **Partial:** some data is available through `snapshot`, but the dedicated route contract or HA exposure is incomplete.
- **Missing:** no matching HA client method and no corresponding HA service/entity.

### Core admin calls and refresh

| TT route / operation | TT capability | HA client and HA exposure | Status | TT test references |
| --- | --- | --- | --- | --- |
| `GET /api/v1/admin/snapshot` | Aggregated server, profile, pending-request, safe channel/device/settings, Shorts/autoload, and time data | `TubeTamerApiClient.async_get_snapshot()`; `TubeTamerCoordinator`; current sensors, binary sensors, and refresh button | **Aligned for fields currently consumed; unused detail is G7** | `tests/test_api_admin.py::test_snapshot_shape_and_no_secret_leakage`; `test_snapshot_time_status_exposes_ha_booleans` |
| `POST /api/v1/admin/profiles/{profile_id}/videos/{video_id}/status` | Approve, deny, or reset a video; optional `edu`/`fun` category; TT approval/revocation callbacks | `async_set_video_status()`; service `tubetamer.set_video_status` | **Aligned** | `test_video_status_actions_callbacks_and_cache_invalidation`; `test_video_status_rejects_invalid_body_and_missing_rows`; `test_revoked_file_is_kept_while_another_profile_approves_it` |
| `POST /api/v1/admin/profiles/{profile_id}/channels` | Add/update an allowed or blocked channel with optional ID, handle, and category | `async_set_channel()`; service `tubetamer.set_channel_status` | **Aligned for this route; category patch/removal is G6** | `test_channel_action_updates_status_and_preserves_optional_fields` |
| `DELETE /api/v1/admin/devices/{device_id}` | Revoke a native device token by public row ID | `async_revoke_device()`; service `tubetamer.revoke_device` | **Aligned; device listing has no HA entity (G7)** | `test_device_revoke_action` |
| Coordinator refresh (no TT route) | Re-read the existing snapshot | `tubetamer.refresh` and `TubeTamerRefreshButton`; both call `TubeTamerCoordinator.async_request_refresh()` | **Aligned; not an additional HTTP capability** | HA references: `tests/test_ha_integration.py::test_services_are_declared_in_integration_metadata`; no dedicated button-refresh test was found |

HA client test evidence for the four HTTP operations is in `tests/test_api.py`: `test_snapshot_uses_admin_bearer_and_normalizes_url`, `test_video_status_payload_and_path_escaping`, `test_channel_and_device_actions`, `test_auth_error_does_not_expose_token`, and `test_connection_error_is_wrapped`.

### Extended TT admin routes

| TT route(s), including supported aliases | TT capability | HA client / exposure at the inspected commit | Gap | TT test references |
| --- | --- | --- | --- | --- |
| `POST /api/v1/admin/profiles` | Create a profile with optional PIN/avatar fields | No client method, service, or entity | **G1** | `test_profile_crud_pin_is_write_only_and_revokes_devices`; `test_profile_create_supports_avatar_names_without_pin_leak` |
| `PATCH /api/v1/admin/profiles/{profile_id}`; `POST /api/v1/admin/profiles/{profile_id}/rename` | Update name, write-only PIN, and/or avatar | No client method, service, or entity | **G1** | `test_profile_update_supports_avatar_aliases_and_clear_semantics`; `test_profile_update_pin_paths_keep_write_only_and_revoke` |
| `PUT /api/v1/admin/profiles/{profile_id}/avatar`; `PATCH /api/v1/admin/profiles/{profile_id}/avatar`; `POST /api/v1/admin/profiles/{profile_id}/avatar` | Partial avatar-only update without changing PIN/devices | No dedicated client method or HA exposure | **G1** | `test_admin_avatar_route_is_partial_profile_scoped_and_keeps_devices`; `test_admin_avatar_validation_is_atomic_and_keeps_devices` |
| `DELETE /api/v1/admin/profiles/{profile_id}` | Delete a profile and its associated data | No client method, service, or entity | **G1** | `test_profile_delete_cascades_and_drops_caches`; `test_profile_delete_only_invalidates_target_caches` |
| `PUT /api/v1/admin/profiles/{profile_id}/pin`; `POST /api/v1/admin/profiles/{profile_id}/pin`; `DELETE /api/v1/admin/profiles/{profile_id}/pin` | Set or clear a write-only PIN; PIN changes revoke live device tokens | No client method, service, or entity | **G1** | `test_pin_routes_set_and_clear_revoke_devices_without_leaking`; `test_pin_validation_errors_do_not_echo_secrets`; `test_invalid_pin_requests_preserve_profile_and_devices` |
| `GET /api/v1/admin/starter-channels` | Read the YAML-backed starter catalog | No client method or HA exposure | **G4** | `test_starter_catalog_requires_admin_and_uses_yaml_loader`; `test_starter_catalog_reads_repository_yaml` |
| `POST /api/v1/admin/profiles/{profile_id}/starter-channels` | Import one starter channel into one profile | No client method, service, or entity | **G4** | `test_starter_import_writes_canonical_metadata_to_target_profile`; `test_starter_import_is_idempotent_without_reinvalidating`; `test_starter_routes_validate_auth_profile_and_payload` |
| `GET /api/v1/admin/word-filters`; `GET /api/v1/admin/filters` | List global word filters | No client method or HA exposure; snapshot has no global filter list | **G2** | `test_global_word_filters_and_cache_invalidation`; `test_word_filter_route_contract_is_documented` |
| `POST /api/v1/admin/word-filters`; `POST /api/v1/admin/filters` | Add a global word filter | No client method, service, or entity | **G2** | `test_word_filter_operations_and_cache_invalidation`; `test_all_word_filter_routes_require_dedicated_auth` |
| `DELETE /api/v1/admin/word-filters/{word}`; `DELETE /api/v1/admin/filters/{word}`; `DELETE /api/v1/admin/word-filters` with JSON body; `DELETE /api/v1/admin/filters` with JSON body; `POST /api/v1/admin/word-filters/remove`; `POST /api/v1/admin/filters/remove` | Remove a global filter by path, body, or action route | No client method, service, or entity | **G2** | `test_word_filter_operations_and_cache_invalidation`; `test_all_word_filter_routes_require_dedicated_auth` |
| `GET /api/v1/admin/profiles/{profile_id}/settings` | Read safe settings and effective Shorts/autoload values | **Partial:** snapshot contains `settings`, `shorts_enabled`, and `autoload_enabled`; HA exposes Shorts but has no settings client or autoload entity | **G7** | `test_snapshot_shape_and_no_secret_leakage`; `test_profile_settings_writes_and_shorts_cache_invalidation` |
| `PUT /api/v1/admin/profiles/{profile_id}/settings`; `PATCH /api/v1/admin/profiles/{profile_id}/settings`; `POST /api/v1/admin/profiles/{profile_id}/settings` | Write Shorts/autoload overrides; `null` clears an override | No client method, service, or entity for writes | **G3** | `test_profile_settings_writes_and_shorts_cache_invalidation`; `test_admin_validation_rejects_coercions_without_writes` |
| `GET /api/v1/admin/profiles/{profile_id}/time` | Read settings, day overrides, and calculated time status | **Partial:** snapshot has calculated `time` and safe settings; HA exposes only `allowed` and `exceeded`, not the complete route response | **G7** | `test_snapshot_time_status_exposes_ha_booleans`; `test_time_null_limit_clears_override_and_restores_default` |
| `GET /api/v1/admin/profiles/{profile_id}/time/{day}` | Read one day's overrides and effective values | No HA client method or entity; the snapshot does not provide this route's `days`/`overrides`/`effective` response contract | **G7** | `test_day_null_clears_limit_and_schedule_and_reads_fallback`; `test_day_schedule_clear_validates_effective_fallback` |
| `PUT /api/v1/admin/profiles/{profile_id}/time`; `PATCH /api/v1/admin/profiles/{profile_id}/time`; `POST /api/v1/admin/profiles/{profile_id}/time`; `PUT /api/v1/admin/profiles/{profile_id}/time/{day}`; `PATCH /api/v1/admin/profiles/{profile_id}/time/{day}`; `POST /api/v1/admin/profiles/{profile_id}/time/{day}` | Write global/day limits, schedules, and overrides | No client method, service, or entity for writes | **G3** | `test_time_writes_distinguish_global_off_from_day_off`; `test_time_mode_switch_writes_explicit_zero_for_other_mode`; `test_time_null_updates_do_not_partially_write_on_validation_error` |
| `POST /api/v1/admin/profiles/{profile_id}/time/bonus`; `PUT /api/v1/admin/profiles/{profile_id}/time/bonus` | Add or clear today's bonus | No client method, service, or entity | **G3** | `test_bonus_accumulates_for_today_and_validates_input`; `test_bonus_endpoint_null_clears_override`; `test_time_null_bonus_clears_override` |
| `GET /api/v1/admin/profiles/{profile_id}/videos/approved`; `GET /api/v1/admin/profiles/{profile_id}/approved-videos` | Search and paginate approved videos | **Partial:** snapshot provides approved counts, not this searchable/paginated list; no HA client method or entity | **G5** | `test_approved_video_list_search_and_pagination`; `test_approved_video_alias_search_pages_are_coherent` |
| `GET /api/v1/admin/profiles/{profile_id}/activity` | Read paginated recent requests | No client method or HA exposure | **G5** | `test_admin_activity_report_is_stable_paginated_and_profile_scoped`; `test_admin_report_items_are_allowlisted` |
| `GET /api/v1/admin/profiles/{profile_id}/watch-history` | Read paginated watch history | No client method or HA exposure | **G5** | `test_admin_watch_history_is_stable_paginated_and_profile_scoped`; `test_admin_report_items_are_allowlisted` |
| `GET /api/v1/admin/profiles/{profile_id}/search-history` | Read paginated search history | No client method or HA exposure | **G5** | `test_admin_search_history_is_stable_paginated_and_profile_scoped`; `test_admin_report_items_are_allowlisted` |
| `PATCH /api/v1/admin/profiles/{profile_id}/channels/{channel}` | Change an allowed channel's category and propagate it to videos | No client method, service, or entity | **G6** | `test_channel_category_propagation_and_removal` |
| `DELETE /api/v1/admin/profiles/{profile_id}/channels/{channel}`; `DELETE /api/v1/admin/profiles/{profile_id}/channels` with JSON body; `POST /api/v1/admin/profiles/{profile_id}/channels/remove` | Remove a channel; allowed-channel removal also deletes its profile catalog videos | No client method, service, or entity; snapshot channels are read-only in HA | **G6** | `test_channel_remove_contract_documents_canonical_id_and_aliases`; `test_channel_remove_body_identifiers`; `test_channel_remove_canonical_id_cascades_only_target_profile` |

The TT authentication and contract tests also cover the extended surface: `test_extended_routes_require_dedicated_bearer_auth`, `test_admin_report_routes_require_auth_and_existing_profile`, `test_admin_days_filters_are_read_only`, and the starter/filter tests listed above. These tests establish TT route behavior at the reference commit; they do not establish HA client support.

## Currently exposed HA services, entities, and documentation

### HA services

Source: `custom_components/tubetamer/__init__.py`, `api.py`, `services.yaml`, and `strings.json`.

| HA service | Fields and behavior | TT operation |
| --- | --- | --- |
| `tubetamer.set_video_status` | Optional `entry_id`; required `profile_id`, `video_id`, `status`; optional `category` | `POST /api/v1/admin/profiles/{profile_id}/videos/{video_id}/status` |
| `tubetamer.set_channel_status` | Optional `entry_id`; required `profile_id`, `name`, `status`; optional `channel_id`, `handle`, `category` | `POST /api/v1/admin/profiles/{profile_id}/channels` |
| `tubetamer.revoke_device` | Optional `entry_id`; required `device_id` | `DELETE /api/v1/admin/devices/{device_id}` |
| `tubetamer.refresh` | Optional `entry_id`; requests coordinator refresh | No direct TT request; subsequent coordinator snapshot poll |

`entry_id` selects a config entry. Otherwise the service selector uses a unique `profile_id`, or the sole configured server; ambiguous/multiple-server cases raise a HA error. Service metadata is declared in both `services.yaml` and `strings.json`; the English/French translation files inspected contain config-flow metadata.

### HA entities

Source: `sensor.py`, `binary_sensor.py`, `button.py`, `entity.py`, and `coordinator.py`.

| Scope | Currently created entities | Snapshot source / behavior |
| --- | --- | --- |
| Server | `sensor` “Pending requests”; `binary_sensor` “Local playback”; `button` “Refresh” | Global `pending_requests`, `server.local_playback`, and coordinator refresh |
| Each profile present at setup | `sensor` “Pending requests”, “Approved videos”, “Denied videos” | Profile pending list or `stats` counts |
| Each profile present at setup | `binary_sensor` “Schedule allowed”, “Time limit exceeded”, “Shorts enabled” | `time.allowed`, `time.exceeded`, and effective `shorts_enabled` |
| Device hierarchy | One server device and child profile devices linked with `via_device` | `entity.py` device identifiers |

The coordinator polls the aggregate snapshot every 30 seconds (`DEFAULT_SCAN_INTERVAL = 30`). `autoload_enabled` is present in the TT snapshot but has no HA entity. Channels, devices, global filters, detailed time/day settings, starter channels, and report rows have no HA entities. Entity creation iterates the snapshot profiles during platform setup; no dynamic entity-add path is present in the inspected HA files, so profile creation/reload behavior needs a follow-up test before relying on it.

### Documentation and metadata currently present

- HA `README.md`: requirements (dedicated `BRG_HA_ADMIN_TOKEN` / `homeassistant.admin_token`), installation, entity list, four services, example Lovelace dashboard, four-route API contract, and an explicit initial-MVP status.
- HA `dashboard.example.yaml`: placeholders for the server pending sensor, refresh button, local-playback sensor, schedule-allowed sensor, and time-limit-exceeded sensor.
- HA `manifest.json`: domain `tubetamer`, version `0.2.0`, config flow enabled, documentation/issue URLs. `strings.json`, `translations/en.json`, `translations/fr.json`, and `services.yaml` provide UI/service metadata.
- TT `docs/configuration.md`: the “Home Assistant admin API” section documents the token, core calls, extended routes, payload semantics, starter imports, reports, channel removal, and filter aliases. `config.example.yaml` and `.env.example` document the dedicated token setting.
- TT `docs/telegram-commands.md`: the separate Telegram parent command reference. It is not evidence that HA implements those commands.

The HA README's four-route API contract matches the four HTTP methods in its client. Its statement that full parity is being handled separately is not treated as proof that any extended capability exists.

## Concrete gaps, priorities, and dependencies

| ID | Concrete gap | Priority | Dependencies / required follow-up after approval |
| --- | --- | --- | --- |
| **G1** | No HA client/service/entity support for profile create, update/rename, avatar, delete, or PIN set/clear (routes above). | **P1** for full parent replacement | Approve the HA profile-administration scope; add HA client methods and an appropriate service/entity UX. Define confirmation for profile deletion and PIN/device-revocation behavior. Reuse the existing TT routes and tests; no TT route implementation is needed for this audit. |
| **G2** | No HA support for global word-filter list/add/remove, including the `/filters` aliases. | **P1** for full parent replacement | Approve filter management in HA; add client methods and service/entity UX; preserve global (not per-profile) scope and TT cache invalidation. Test canonical and alias behavior if aliases are exposed. |
| **G3** | No HA write support for Shorts/autoload settings, global/day time limits and schedules, or bonuses. | **P1** for full parent replacement | Approve the HA settings UX; add typed client methods/services. Preserve strict validation, `null` versus `off`, day fallback, and category-mode switching semantics already covered by TT tests. |
| **G4** | No HA client/UI for starter-catalog read or profile-scoped starter import. | **P2** | Approve starter-channel management; add client methods and HA UX. TT already performs YAML lookup and YouTube canonical resolution; HA should call TT rather than duplicate that resolver. Cover auth, errors, and idempotency in HA tests. |
| **G5** | No HA client/entities for searchable/paginated approved videos or activity, watch, and search reports. | **P2** | Confirm a report/dashboard use case; add query/pagination client methods and HA presentation. Preserve profile scoping and allowlisted response fields; reuse TT pagination/privacy tests. |
| **G6** | No HA support for channel category changes or channel removal, including all removal forms. | **P1** for full parent replacement | Approve channel management; add client methods/services. Require explicit destructive-action UX and explain allowed-channel catalog deletion. Preserve canonical `channel_id`, alias validation, profile scoping, and cache invalidation. |
| **G7** | Snapshot data and read routes are only partially surfaced: no autoload entity, device/channel entities, complete time/day read client, or approved-list client. | **P2** | Decide whether snapshot-only presentation is sufficient or add dedicated HA client methods/entities. No new TT route is automatically required. Also design entity refresh and profile lifecycle behavior. |
| **G8** | HA tests do not exercise registered service handlers, config-flow submission, or dynamic entity lifecycle; documentation/localization/dashboard behavior needs verification. | **P3** | Separate HA docs/test ticket. Add service and config-flow tests, entity lifecycle coverage, and verify metadata/localization/dashboard IDs. No TT behavior change is implied. |

No TT route gap was found for the four core HA calls. The extended gaps are not authorization to modify the HA checkout; each requires its own approved HA ticket.

## Test evidence map

### TT (reference commit)

- `tests/test_api_admin.py::test_contract_routes_are_registered` checks the four core OpenAPI routes.
- Authentication/separation: `test_admin_auth_and_no_cookie_fallback`, `test_admin_auth_never_resolves_child_tokens`, `test_admin_token_is_not_a_child_credential`, `test_extended_routes_require_dedicated_bearer_auth`, and the filter/report/starter auth tests.
- Snapshot and core actions: `test_snapshot_shape_and_no_secret_leakage`, `test_snapshot_time_status_exposes_ha_booleans`, `test_video_status_actions_callbacks_and_cache_invalidation`, `test_channel_action_updates_status_and_preserves_optional_fields`, and `test_device_revoke_action`.
- Extended profiles/settings/time: the profile/avatar/PIN tests, `test_profile_settings_writes_and_shorts_cache_invalidation`, the `test_time_*`/`test_day_*` tests, and the `test_bonus_*` tests in the same file.
- Extended reads/management: `test_approved_video_list_search_and_pagination`, `test_approved_video_alias_search_pages_are_coherent`, `test_channel_category_propagation_and_removal`, the channel-removal tests, the three admin report tests, and the starter-catalog/import tests.
- The other `tests/test_api_v1*.py` files concern the separate child/native API and should not be interpreted as admin-route or HA-client coverage.

### HA (reference commit; inspected, not executed for this audit)

- `tests/test_api.py`: bearer/URL normalization, payload and path escaping, channel/device actions, and error handling.
- `tests/test_entities.py`: pending counts and binary-sensor values, including nested schedule data.
- `tests/test_ha_integration.py`: module imports, config-flow registration, and the declared service set.
- `tests/test_manifest.py` and `tests/test_metadata.py`: manifest/HACS/JSON metadata, admin-token separation, and service declarations.

## Audit boundary

This document does not implement HA features, modify TT routes, close the issue, create a PR, or push. Any follow-up HA work should be a separate ticket after approval. The required TT full-suite result and final commit are reported with the ticket handoff.
