# Configuration Reference

All configuration lives in two files:

**`.env`** — your secrets (never share this file):
```
BRG_BOT_TOKEN=123456789:ABCdefGhIjKlMnOpQrStUvWxYz
BRG_ADMIN_CHAT_ID=987654321
BRG_PIN=1234
BRG_HA_ADMIN_TOKEN=use-a-long-random-admin-secret
```

**`config.yaml`** — app behavior (references `.env` variables via `${VAR}` syntax):
```yaml
app:
  locale: en             # default UI/bot language: en, fr or nb
  time_format: locale    # locale default, or force 12h / 24h time display
  log_level: info        # debug, info, warning, or error

web:
  host: 0.0.0.0          # listen on all network interfaces
  port: 8080             # web UI port
  poll_interval: 3000    # how often pending page checks for updates (ms)
  pin: ${BRG_PIN}        # optional — remove this line to disable PIN
  embed_host: https://www.youtube.com  # or https://www.youtube-nocookie.com
  # session_secret: auto-generated if not set

homeassistant:
  # Dedicated bearer credential for /api/v1/admin/ only.
  admin_token: ${BRG_HA_ADMIN_TOKEN}

telegram:
  bot_token: ${BRG_BOT_TOKEN}
  admin_chat_id: ${BRG_ADMIN_CHAT_ID}
  # api_url: https://tg-relay.example.com  # optional — custom Telegram Bot API server / relay

youtube:
  search_max_results: 50         # max results per search
  channel_cache_results: 200     # videos to cache per allowed channel
  channel_cache_ttl: 1800        # seconds between channel refreshes (default 30 min)
  ydl_timeout: 30                # seconds — max time for a single yt-dlp operation
  shorts_enabled: false          # Shorts row on homepage (also toggleable via /shorts)
  metadata_lang: ""              # language for video titles, e.g. "fr" (see below)

database:
  path: db/videos.db

watch_limits:
  daily_limit_minutes: 120       # 0 = unlimited (global fallback when no category limits set)
  timezone: America/New_York     # your local timezone
  notify_on_limit: true          # notify parent when limit is hit

# Local playback: the server downloads approved videos with yt-dlp and
# streams them itself — the kid's device needs zero YouTube/Google access.
local_playback:
  enabled: false                 # set to true to enable (recommended)
  video_dir: db/videos           # storage directory for downloaded videos
  max_storage_gb: 10             # auto-cleanup oldest files when limit reached
  quality: 720p                  # 360p, 480p, 720p, 1080p, best
  max_concurrent_downloads: 2
  download_timeout: 300          # seconds per download
  subtitle_langs: en,fr          # "all", "en,fr,es", or "" to disable subtitles
  retention_days: 1              # auto-delete video files after N days (0 = keep forever)
```

### Home Assistant admin API

Set `BRG_HA_ADMIN_TOKEN` (or `homeassistant.admin_token`) to a long random
secret to enable the dedicated admin API used by the Home Assistant integration.
It is independent from child profile PINs and native-device tokens. Keep it out
of child clients and use HTTPS when the API is reachable outside the trusted LAN.

The integration uses `GET /api/v1/admin/snapshot`, video status/channel actions,
and device revocation under `/api/v1/admin/`. Without a configured token, these
routes reject all credentials rather than falling back to child authentication.

The `feature/ha-support` branch also exposes extended admin routes for HA or
other trusted admin clients: profile create/rename/delete and write-only PIN
updates, global word filters, Shorts/autoload settings, time limits/schedules/day
overrides/bonus, approved-video search/pagination, and channel category/removal.
JSON write bodies use `null` to clear a per-profile settings override; time
limits accept minutes or `off`, and day-level `off` clears that day's overrides.
A day write combining a positive flat limit with a `null` category whose global
fallback is positive is rejected as `conflicting_limits` before any write.
See `web/routers/api_admin.py` for the exact route and payload contract. The HA
integration itself remains an MVP and does not yet call every extended route.

#### Profile avatars and typed profile settings

Every admin snapshot profile includes the safe string fields `avatar_icon` and
`avatar_color`, plus the boolean fields `shorts_enabled` and `autoload_enabled`.
The two booleans are the effective values for that profile, using the existing
native fallback behavior. The snapshot does not serialize the global `youtube`
configuration object or other global file configuration. Profile PINs are never
returned; only the boolean `has_pin` is exposed.

Avatar fields can be supplied when creating a profile with
`POST /api/v1/admin/profiles`, and when updating one with
`PATCH /api/v1/admin/profiles/{profile_id}` or
`POST /api/v1/admin/profiles/{profile_id}/rename`. The canonical JSON names are
`avatar_icon` and `avatar_color`; the web-compatible aliases `icon` and `color`
are also accepted. A dedicated partial-update route is available as `PUT`,
`PATCH`, or `POST /api/v1/admin/profiles/{profile_id}/avatar`. Its successful
response has the same safe profile envelope as profile create/update:
`{"ok": true, "profile": {...}}`.

Avatar values are validated by exact, case-sensitive membership in
`AVATAR_ICONS` and `AVATAR_COLORS` from `web/helpers.py`. The field semantics
are identical for canonical names and aliases:

| Input | Create | Update |
| --- | --- | --- |
| Field omitted | Stored as no avatar; the public representation is `""`. | Leave that field unchanged. |
| `""` | Store no avatar; the public representation is `""`. | Clear that field. |
| `null` | Store no avatar; the public representation is `""`. | Clear that field. |
| Any other value | Must be an allowed icon/color string. | Must be an allowed icon/color string. |

If both a canonical name and its alias are present, they must resolve to the
same value after applying these empty/null rules. Invalid values, wrong JSON
types, or conflicting aliases return `400` with `invalid_avatar_icon` or
`invalid_avatar_color`; validation happens before any write. The dedicated
avatar route rejects a body with no recognized avatar field as `empty_update`.
All of these routes require the dedicated admin bearer credential.

Avatar-only updates use the profile avatar store operation and do not change the
PIN or revoke device tokens. Existing PIN routes retain their separate
write-only and device-revocation behavior. Limits, schedules, day overrides,
and bonuses continue to use the existing `/profiles/{profile_id}/time` routes;
`shorts_enabled` and `autoload_enabled` continue to use the existing
`/profiles/{profile_id}/settings` routes. In settings writes, omission leaves a
value unchanged and `null` clears that profile's override.

Approved-video reads use `GET /api/v1/admin/profiles/{profile_id}/videos/approved`.
`GET /api/v1/admin/profiles/{profile_id}/approved-videos` is a supported alias
with the same `q`, `limit`, and `offset` parameters and response contract.

#### Starter channel catalog and import

Both starter routes require the dedicated admin bearer token; child profile
cookies and device tokens are not accepted.

* `GET /api/v1/admin/starter-channels` returns the existing YAML loader's
  catalog from `starter-channels.yaml`:

  ```json
  {
    "ok": true,
    "channels": [
      {
        "handle": "@scishow",
        "name": "SciShow",
        "category": "edu",
        "description": "Science explainers for all ages"
      }
    ]
  }
  ```

  The loader normalizes catalog handles to lowercase. A missing or invalid
  catalog produces an empty `channels` list.

* `POST /api/v1/admin/profiles/{profile_id}/starter-channels` imports one
  catalog entry into exactly the profile in the path. The JSON body is:

  ```json
  {"handle": "@scishow"}
  ```

  Handle matching is case-insensitive. The category comes from the catalog;
  the channel name, `channel_id`, and handle stored in the database come from
  the existing YouTube resolver and must all be present, non-empty strings.
  The stored handle must have canonical `@handle` syntax. A successful write
  returns `200` with `imported: true`, `already_imported: false`, and a
  `channel` object containing `name`, `status: "allowed"`, `channel_id`,
  `handle`, and `category` (an empty string when the catalog has no category).

  If the target profile already has a complete allowed row for the requested
  handle, the import is idempotent: it returns `200` with `imported: false`,
  `already_imported: true`, and that channel; it does not resolve again, write,
  or invalidate caches. Rows belonging to other profiles do not participate in
  this check. A blocked row in the target profile is never treated as a
  successful allowed import and is not silently unblocked.

  Errors are JSON with one `error` field:

  | Status | Error | Meaning |
  | --- | --- | --- |
  | `401` | `invalid_token` | Missing, invalid, or non-admin credentials. |
  | `404` | `profile_not_found` | The path profile does not exist. |
  | `503` | `store_unavailable` | The video store is unavailable. |
  | `400` | `invalid_json` | The body is malformed or is not a JSON object. |
  | `400` | `invalid_handle` | `handle` is missing, blank, or not a string. |
  | `404` | `starter_not_found` | The handle is not in the starter catalog. |
  | `409` | `channel_blocked` | A blocked row in the target profile matches the requested or resolved channel. |
  | `409` | `channel_conflict` | An allowed row with the same display name has a different `channel_id`; the row is not overwritten. |
  | `502` | `starter_resolution_failed` | The resolver raised, returned no/invalid metadata, or omitted/blanked any canonical field. |

  Resolver failures and incomplete metadata never write the database or
  invalidate caches. Blocked-row and channel-conflict errors likewise leave
  the database and caches unchanged. Only an actual import write invalidates the target
  profile's catalog and channel caches; other profiles' caches are untouched.

#### Paginated profile reports

The following read-only routes all require the dedicated admin bearer token;
child profile cookies and device tokens are not accepted. `profile_id` is an
exact profile scope, not a filter that can be overridden by the caller.

| Route | Optional query parameters | Rows and stable order |
| --- | --- | --- |
| `GET /api/v1/admin/profiles/{profile_id}/activity` | `days` (integer, default `7`, range `1..365`); `limit` (default `50`, range `1..200`); `offset` (default `0`, range `0..100000`) | Video requests whose `requested_at` is within the rolling `days` window, ordered by `requested_at DESC, id DESC`. |
| `GET /api/v1/admin/profiles/{profile_id}/watch-history` | `limit` (default `50`, range `1..200`); `offset` (default `0`, range `0..100000`) | Approved videos with a `last_viewed_at`, ordered by `last_viewed_at DESC, requested_at DESC, id DESC`. |
| `GET /api/v1/admin/profiles/{profile_id}/search-history` | `days` (integer, default `7`, range `1..365`); `limit` (default `50`, range `1..200`); `offset` (default `0`, range `0..100000`) | Searches whose `searched_at` is within the rolling `days` window, ordered by `searched_at DESC, id DESC`. |

The `days` windows use the same UTC SQLite `datetime('now', ...)` semantics as
the existing activity/search reports. The `id` tie-breaker makes pages stable
when timestamps are equal. These reads do not prune data or change the existing
watch/search retention settings.

Every successful response has this envelope (`days` is present only on
`activity` and `search-history`):

```json
{
  "ok": true,
  "profile_id": "default",
  "days": 7,
  "items": [],
  "total": 0,
  "count": 0,
  "limit": 50,
  "offset": 0,
  "has_more": false
}
```

`total` is the number of rows matching the profile and optional `days` filter
before pagination; `count` is the number of returned items. `has_more` is true
when `offset + count < total`. Item fields are allowlisted:

- **activity:** `video_id`, `title`, `channel_name`, `channel_id`, `status`,
  `category`, `requested_at`, `decided_at`, `duration`, `is_short`,
  `profile_id`, and `view_count`.
- **watch-history:** `video_id`, `title`, `channel_name`, `channel_id`, `status`,
  `category`, `requested_at`, `decided_at`, `duration`, `is_short`, `profile_id`,
  `view_count`, `last_viewed_at`, and `download_status`.
- **search-history:** `query`, `result_count`, `searched_at`, and `profile_id`.

Profile PINs, device tokens/token hashes, session secrets, API secrets, and raw
store rows are never returned.

Errors are JSON: `401 {"error":"invalid_token"}` for missing, invalid, or
non-admin credentials; `404 {"error":"profile_not_found"}` for an unknown
profile; `503 {"error":"store_unavailable"}` when the store is unavailable;
and `422` with FastAPI's standard `{"detail": [...]}` validation body for values
outside the documented query parameter bounds or with the wrong type.

Channel removal uses `channel_id` as the canonical JSON identifier, for example
`DELETE /api/v1/admin/profiles/{profile_id}/channels` with
`{"channel_id": "UC..."}` or `POST .../channels/remove` with the same body.
The path form also accepts the channel ID. The legacy JSON keys `name`,
`channel`, and `handle` remain supported aliases (no migration is required);
when several keys are supplied, they must resolve to the same unique channel
in the target profile. Removing an allowed channel also removes its catalog
videos for that profile; removing a blocked channel leaves videos untouched.

Word-filter administration uses `/api/v1/admin/word-filters` as the canonical
path. The corresponding `/api/v1/admin/filters` paths are supported aliases,
not deprecated routes. `GET` and `POST` list/add on either collection path;
removal is available as `DELETE` with a JSON `word` body, `DELETE .../{word}`,
or `POST .../remove` on either path family. Every form requires the dedicated
admin bearer token. Successful add/remove operations invalidate the word-filter
and catalog caches.

### Android TV app

The TV app needs no extra setting, but it only plays videos the server has downloaded: turn on `local_playback.enabled`, otherwise the TV shows "Local playback is off on the server". Each TV signs in with the child's profile and PIN and gets its own token; list or revoke TVs with `/devices` in Telegram. To install the app from the server, put the APK at `web.tv_apk` (default `db/tubetamer.apk`); it is then downloadable at `/app/tubetamer.apk`. See [Android TV app](android-tv.md).

The app talks to the server over plain HTTP, like the web app. Anyone on the same network could read a TV's token, so keep TubeTamer on your home network. If you expose it outside, put it behind an HTTPS reverse proxy and enter the `https://` address in the TV app.

### Language and Time Format

Language and time display are configured under the `app:` section:

- `locale` sets the **default** language for the web UI and the language used by the Telegram bot
- `time_format` controls how times are rendered in schedules, status messages, and other time-related labels

Supported canonical locales:

- `en` — English
- `fr` — French
- `nb` — Norwegian Bokmal

The web UI also has an **EN/FR toggle** in the header. Picking a language there overrides `locale` **for that browser only** (stored in the session cookie), so different family members can use different languages on the same server. It switches the interface *and* video titles — see [Video Title Language](#video-title-language). The Telegram bot always follows the configured `locale`.

Norwegian is not in the toggle to keep it short, but it is fully supported: set `locale: nb` and it becomes the default for everyone, and it then appears in the toggle as the active language.

`locale` is normalized on load, so common variants such as `en-US`, `en_GB`, `fr-FR`, `fr_CA`, `nb-NO`, and `no` resolve to the supported internal locale automatically.

Supported time format values:

- `locale` — use the locale default
- `12h` — force 12-hour time
- `24h` — force 24-hour time

When `time_format` is set to `locale`, English defaults to 12-hour time; French and Norwegian default to 24-hour time.

For contributors adding another language, see the locale guide in [`i18n/locales/README.md`](../i18n/locales/README.md).

### Video Title Language

YouTube serves a *translated* title when a channel published one, choosing the language from the request. That is why a French channel's videos could show up as "How to prevent hair loss?" instead of "Comment éviter la perte de cheveux ?".

**In most cases you don't need to configure anything**: the header language toggle drives titles as well as the interface. Titles are cached per language in the `video_titles` table, filled in as videos are searched, as the channel cache refreshes, and by a one-off background fetch the first time a language is selected.

`youtube.metadata_lang` (or `BRG_METADATA_LANG`) sets the language used when no session language applies — the Telegram bot, the background channel refresh, and the first fetch of a newly requested video:

```yaml
youtube:
  metadata_lang: fr
```

Use a YouTube-supported code (`fr`, `es`, `de`, `nb`, …). Empty (the default) keeps YouTube's own choice.

**What this cannot do:** a channel that never published a translation has only its original title, so those videos keep it whatever language is selected. YouTube has nothing else to serve.

### Category Time Limits

Category limits are managed via Telegram commands, not config files. They're stored in the SQLite database:

- `/time edu 120` — 120 minutes/day for educational content
- `/time fun 60` — 60 minutes/day for entertainment content
- `/time edu off` — unlimited educational content
- `/time fun off` — unlimited entertainment content

When category limits are set, they replace the global `daily_limit_minutes`. When neither category limit is set, the global limit applies as a fallback.

Channels are tagged when allowlisted (`/channel allow @handle edu`) or recategorized later (`/channel cat <name> edu`). Individual videos are tagged during approval (Approve Edu / Approve Fun buttons) or toggled after approval.

### Environment Variables (no config.yaml)

If **no `config.yaml` exists**, everything falls back to environment variables. Note: when a `config.yaml` is present (the default Docker setup mounts one), these are ignored — except any referenced from the YAML via `${VAR}` syntax.

| Variable | Description | Default |
|----------|-------------|---------|
| `BRG_BOT_TOKEN` | Telegram bot token | *required* |
| `BRG_ADMIN_CHAT_ID` | Parent's Telegram chat ID | *required* |
| `BRG_TELEGRAM_API_URL` | Custom Telegram Bot API server root (e.g. `https://tg-relay.example.com`). TubeTamer appends `/bot<token>/...` itself, so omit the trailing `/bot`. Also read when a `config.yaml` is present and has no `telegram.api_url` | `https://api.telegram.org` |
| `BRG_WEB_HOST` | Web server bind address | `0.0.0.0` |
| `BRG_WEB_PORT` | Web server port | `8080` |
| `BRG_PIN` | Web UI access PIN (empty = no auth) | — |
| `BRG_HA_ADMIN_TOKEN` | Dedicated bearer credential for the Home Assistant admin API | — |
| `BRG_SESSION_SECRET` | Session signing secret | auto-generated |
| `BRG_TV_APK` | Android TV app file served at `/app/tubetamer.apk` | `db/tubetamer.apk` |
| `BRG_EMBED_HOST` | YouTube iframe origin (`https://www.youtube.com` or `https://www.youtube-nocookie.com`) | `https://www.youtube.com` |
| `BRG_POLL_INTERVAL` | Pending page poll interval (ms) | `3000` |
| `BRG_LOCALE` | Default UI/bot language (`en`, `fr` or `nb`) | `en` |
| `BRG_TIME_FORMAT` | Time display format (`locale`, `12h`, `24h`) | `locale` |
| `BRG_LOG_LEVEL` | Log level (`debug`, `info`, `warning`, `error`) | `info` |
| `BRG_YOUTUBE_MAX_RESULTS` | Max search results | `50` |
| `BRG_CHANNEL_CACHE_RESULTS` | Videos cached per allowed channel | `200` |
| `BRG_CHANNEL_CACHE_TTL` | Seconds between channel cache refreshes | `1800` |
| `BRG_YDL_TIMEOUT` | Max seconds per yt-dlp operation | `30` |
| `BRG_SHORTS_ENABLED` | Shorts row on homepage | `false` |
| `BRG_METADATA_LANG` | Language for video titles (e.g. `fr`) | — |
| `BRG_DB_PATH` | SQLite database path | `db/videos.db` |
| `BRG_DAILY_LIMIT_MINUTES` | Global daily watch limit (0 = unlimited) | `0` |
| `BRG_TIMEZONE` | Timezone for watch limits | `America/New_York` |
| `BRG_NOTIFY_ON_LIMIT` | Notify parent when limit is hit | `true` |
| `BRG_LOCAL_PLAYBACK` | Enable local download + streaming | `false` |
| `BRG_VIDEO_DIR` | Storage directory for downloaded videos | `db/videos` |
| `BRG_VIDEO_MAX_STORAGE_GB` | Storage cap for downloads | `10` |
| `BRG_VIDEO_QUALITY` | Download quality (`360p`–`1080p`, `best`) | `720p` |
| `BRG_VIDEO_MAX_CONCURRENT` | Parallel downloads | `2` |
| `BRG_VIDEO_DOWNLOAD_TIMEOUT` | Seconds per download | `300` |
| `BRG_SUBTITLE_LANGS` | Subtitle languages (`all`, `en,fr`, `""`) | `en,fr` |
| `BRG_VIDEO_RETENTION_DAYS` | Auto-delete downloads after N days (0 = keep) | `1` |
