---
paths:
  - "core/analytics/**"
  - "core/views/**"
  - "core/tasks/**"
  - "core/cache_utils.py"
---

# PostHog Analytics

## Adding a New Event

If the event is a fixed set of properties, call `capture_event` directly:
```python
from core.analytics.posthog_client import capture_event

capture_event(str(user_id), "my_event", {"user_id": user_id, "custom_prop": custom_prop})
```

Add a `track_*` helper in `core/analytics/events.py` only when it does real work: optional properties, truncation, production-only gating, or anonymous distinct_id/session-key hashing. Import it from `core.analytics.events` (the package `__init__` has no re-exports).

## Conventions

- **Event names:** snake_case (`file_upload_started`, `dna_generation_completed`)
- **Distinct IDs:** `str(user.id)` for authenticated, `session_distinct_id(session_key)` for anonymous, `"system"` for infrastructure events. For anonymous visitors that is the browser's own posthog-js ID when their upload posted one (`posthog_id` hidden field, cached per session for 7 days), so server events join the same person as their pageviews and referrer. The form also calls `createPersonProfile()`, which saves the first referrer/UTM on that person. Without one (ad blocker, no JS) it falls back to the 12-char `_key_hash` of the session key. Only UUIDs are accepted: a posted user ID would file events under that user
- **Never send a raw session key** (as distinct_id or property). It is a bearer credential: anyone who reads it in PostHog can paste it into a cookie and become that visitor. Use `session_distinct_id()` / `_key_hash()`; there is no server-side alias/identify relying on the raw key.
- **All server events** automatically include `environment` ("production"/"development"), `server_hostname` and `is_bulk`. Browser events carry `environment` only (registered in base.html)
- **Logout:** base.html resets posthog-js on logged-out pages that still carry an account's numeric ID, so the next visitor isn't filed under that account
- **`is_bulk`** is true for management commands, shells and one-off scripts, and for Celery tasks they queue (tagged with a message header in `bibliotype/celery.py`). Filter it out of anything that counts users
- **Error messages:** Always truncated to 500 chars, sensitive patterns (api_key, password, secret, token) regex-stripped

## Client Initialization

- Lazy init on first `capture_event()` call — not at startup
- API key from `POSTHOG_API_KEY` env var
- EU instance: `https://eu.i.posthog.com`
- Missing API key silently disables all tracking (logs warning once)

## Frontend (`base.html`)

```javascript
posthog.init(API_KEY, {
    api_host: 'https://eu.i.posthog.com',
    defaults: '2025-05-24',
    person_profiles: 'identified_only',   // No anon person profiles
    persistence: 'localStorage',          // No cookies (localStorage only)
    capture_exceptions: true,             // Error tracking: JS exception autocapture
    session_recording: { maskAllInputs: true },
});
// Authenticated users: posthog.identify('{{ user.id }}')
```

Do NOT re-add `cookieless_mode` — it requires a server-side "cookieless server hash mode" project toggle (events are silently dropped without it), hard-disables session replay and surveys, and conflicts with `identify()`.

Session replay and JS exception autocapture also need their project-level toggles enabled in PostHog settings (Session replay → "Record user sessions"; Error tracking → "Exception autocapture").

Context processor `posthog_settings` provides `POSTHOG_API_KEY` to templates.

## Active Middleware

- `PostHogExceptionMiddleware` — **ACTIVE** (in settings.py middleware stack). Catches unhandled exceptions, sanitizes error info, sends a `$exception` event via `posthog.capture_exception()` → PostHog Error Tracking product. **Production only.**
- Celery: `task_failure` signal handler in `bibliotype/celery.py` sends unhandled task exceptions to Error Tracking (distinct_id = "system", production only)

## Event Registry

**DNA lifecycle:**
- `file_upload_started` — CSV uploaded (views/upload.py)
- `upload_rejected` — Turned away before a task started (views/upload.py), with `reason`: "rate_limited", "no_file", "not_csv", "too_large", "not_utf8", "unparseable", "too_many_columns", "missing_columns", "already_processing", "unexpected_error". Reasons found after the size check also have a `file_upload_started`. Too few read books is a `dna_generation_failed` instead
- `dna_generation_started` / `completed` / `failed` — Task lifecycle (tasks/dna.py); `completed` carries `reader_type`
- Anonymous success is `dna_generation_completed` with `is_anonymous: true`
- `dna_displayed` / `anonymous_dna_displayed` — Dashboard viewed (views/dashboard.py), carry `reader_type`

**Authentication:**
- `user_signed_up` — With `signup_source`: "with_task_claim", "with_session_dna", "before_dna"
- `user_logged_in` — With `had_dna_in_session` flag (direct `capture_event` in views/auth.py)
- `anonymous_dna_claimed` — Anonymous DNA transferred to account. Carries `session_key_hash` (truncated SHA-256), never the raw session key

**Profile & settings:**
- `profile_made_public` — Privacy toggle (direct `capture_event` in views/profile.py)
- `public_profile_viewed` — Sent from the browser (public_profile.html), because crawlers without JS made up nearly all server-side views. Properties: `profile_username`, `profile_user_id`, `viewer_type` ("owner"/"authenticated"/"anonymous"), `profile_reader_type`, `profile_books_count`
- `settings_updated` — With `setting_type`: "recommendation_visibility" or "password" (direct `capture_event` in views/profile.py)
- `account_deleted` — `user_id` only (direct `capture_event` in views/profile.py)
- `recommendations_generated` — Fires when recs are actually generated (Celery task for auth users with `source="task"` + `reader_type`, `similar_users_count`, `max_similarity_pct`, `uniqueness_label`; inline for anonymous with `source="anonymous_dashboard_view"`)
- `recommendations_displayed` — Fires per dashboard render with stored recs (count + `reader_type`)

**Sharing (sent from the browser):**
- `share_clicked` — With `card` ("reader_type", "stats", "taste", "mainstream", "full_sherbet", "full_neon_picnic", "full_miami_vice", "compare_link") and `method` ("share", "download", "copy_link")

**LLM vibe (production only, never captures vibe text or book data):**
- `vibe_requested` — Per DNA calculation, with `cache_hit` (DB hash match) — headline LLM cost metric
- `vibe_generation_completed` — `provider`, `model`, `latency_ms`, `prompt_chars`, `response_chars` (distinct_id = "system")
- `vibe_generation_failed` — `error_type` (JSONDecodeError/UnexpectedFormat/exception class), truncated `error_message`, `latency_ms` (distinct_id = "system")

**Infrastructure (distinct_id = "system"):**
- `external_api_call` — Failed Open Library/Google Books calls only (`status` is always "error")
- `redis_cache_error` — Cache failures with operation/key/error (production only)

## Error Tracking in Cache (`cache_utils.py`)

`track_redis_cache_error(operation, key, error_type, error_message)`:
- Sanitizes long keys: `key[:50] + "..." + key[-50:]` if >100 chars
- Truncates error messages to 500 chars
- **Production only** — skips in development

## Graceful Failure

All tracking operations are wrapped in try/except. If PostHog is down or misconfigured, the app continues normally — events are simply lost.
