"""
PostHog Client Wrapper

Provides environment-aware PostHog client with helper functions for event tracking.
"""

import logging
import os
import re
import socket
import sys

import posthog
from django.conf import settings

from ..services.anonymization_service import _key_hash

logger = logging.getLogger(__name__)

_posthog_initialized = False

# posthog-js mints UUIDs for anonymous browsers. Anything else posted as one is
# ignored: a bare number would file the visitor's events under a real user's ID.
_BROWSER_ID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# Matches the lifetime of an AnonymousUserSession.
BROWSER_ID_TTL = 7 * 24 * 60 * 60

# True in a worker process while it runs a bulk task (bibliotype/celery.py).
# Process-wide, not a ContextVar: the book sync's threads must see it too, and a
# prefork worker process runs one task at a time.
_running_bulk_task = False


def set_running_bulk_task(value):
    global _running_bulk_task
    _running_bulk_task = value


def is_bulk_run():
    """True for management commands, shells and one-off scripts, and for the tasks they queue.

    The processes that serve users are listed rather than the bulk ones, so an
    ad-hoc script is tagged without having to remember to.
    """
    if _running_bulk_task:
        return True
    program = os.path.basename(sys.argv[0])
    if program == "__main__.py":  # python -m celery / gunicorn
        program = os.path.basename(os.path.dirname(sys.argv[0]))
    if program == "manage.py":
        return sys.argv[1:2] not in (["runserver"], ["test"])
    return program not in ("gunicorn", "celery")


def _initialize_posthog():
    """Initialize PostHog client if not already initialized."""
    global _posthog_initialized
    if not _posthog_initialized:
        api_key = os.environ.get("POSTHOG_API_KEY", "")
        if api_key:
            posthog.api_key = api_key
            posthog.host = "https://eu.i.posthog.com"
            _posthog_initialized = True
            logger.info("PostHog initialized successfully")
        else:
            logger.warning("POSTHOG_API_KEY not found. PostHog tracking will be disabled.")


def get_environment():
    """
    Get current environment string.

    Returns:
        "production" or "development"
    """
    django_env = os.environ.get("DJANGO_ENV", "").lower()
    if django_env == "production":
        return "production"
    elif django_env == "development":
        return "development"
    else:
        # Fall back to DEBUG setting
        return "production" if not settings.DEBUG else "development"


def get_distinct_id(request):
    """
    Get distinct ID for PostHog tracking.

    For authenticated users, returns user ID.
    For anonymous users, the browser's posthog-js ID if this request posted one,
    otherwise whatever session_distinct_id() knows about the session.

    Args:
        request: Django request object

    Returns:
        str: distinct_id for PostHog
    """
    if request.user.is_authenticated:
        return str(request.user.id)
    else:
        return _posted_browser_id(request) or session_distinct_id(request.session.session_key)


def session_distinct_id(session_key):
    """Anonymous distinct_id: the browser's posthog-js ID if an upload linked one, else the session key's hash.

    The session key is a bearer credential, so PostHog never sees it raw.
    """
    if not session_key:
        return "anonymous"
    from ..cache_utils import safe_cache_get  # circular: cache_utils reports its errors through analytics

    return safe_cache_get(_browser_id_cache_key(session_key)) or _key_hash(session_key)


def remember_browser_id(request):
    """Link an anonymous session to its browser's posthog-js ID.

    Later server events, including those sent from Celery with only the session
    key, then land on the same person as the visitor's pageviews and referrer.
    """
    browser_id = _posted_browser_id(request)
    session_key = request.session.session_key
    if browser_id and session_key and not request.user.is_authenticated:
        from ..cache_utils import safe_cache_set

        safe_cache_set(_browser_id_cache_key(session_key), browser_id, timeout=BROWSER_ID_TTL)


def _browser_id_cache_key(session_key):
    return f"posthog_browser_id_{_key_hash(session_key)}"


def _posted_browser_id(request):
    if request.method != "POST":
        return None
    browser_id = request.POST.get("posthog_id", "")
    return browser_id if _BROWSER_ID_RE.fullmatch(browser_id) else None


def capture_event(distinct_id, event_name, properties=None, environment=None):
    """
    Capture a PostHog event with environment tagging.

    Args:
        distinct_id: User ID, hashed session key, or "system"
        event_name: Name of the event
        properties: Dictionary of event properties
        environment: Optional environment override (defaults to current environment)
    """
    _initialize_posthog()

    if not posthog.api_key:
        return

    if properties is None:
        properties = {}

    # Add environment to all events
    if environment is None:
        environment = get_environment()

    properties["environment"] = environment
    properties["server_hostname"] = socket.gethostname()
    properties["is_bulk"] = is_bulk_run()

    try:
        posthog.capture(
            distinct_id=distinct_id,
            event=event_name,
            properties=properties,
        )
    except Exception as e:
        logger.error(f"Failed to capture PostHog event '{event_name}': {e}", exc_info=True)


def capture_exception(distinct_id, exception, context=None, environment=None):
    """
    Capture an exception event in PostHog with sanitized error information.

    Args:
        distinct_id: User ID, hashed session key, or "system"
        exception: Exception object
        context: Additional context dictionary
        environment: Optional environment override
    """
    _initialize_posthog()

    if not posthog.api_key:
        return

    if context is None:
        context = {}

    # Sanitize error information
    error_type = type(exception).__name__
    error_message = str(exception)

    # Truncate long error messages
    if len(error_message) > 500:
        error_message = error_message[:500] + "..."

    # Remove API keys, passwords, etc.
    error_message = re.sub(
        r"(api[_-]?key|password|secret|token)\s*[:=]\s*[\w-]+", r"\1=***", error_message, flags=re.IGNORECASE
    )

    properties = {
        "error_type": error_type,
        "error_message": error_message,
        **context,
    }

    if environment is None:
        environment = get_environment()

    properties["environment"] = environment
    properties["server_hostname"] = socket.gethostname()
    properties["is_bulk"] = is_bulk_run()

    try:
        # posthog.capture_exception sends a real $exception event (with stack
        # trace) so errors land in PostHog's Error Tracking product — a plain
        # capture(event="exception") only ever showed up as a custom event.
        posthog.capture_exception(
            exception,
            distinct_id=distinct_id,
            properties=properties,
        )
    except Exception as e:
        logger.error(f"Failed to capture PostHog exception: {e}", exc_info=True)
