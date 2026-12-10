import logging
import os
import re
import time

import requests
from django.conf import settings
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from ..analytics.events import track_external_api_call
from ..cache_utils import safe_cache_get, safe_cache_set
from ..dna_constants import (
    ALIAS_EXTRA_GENRES,
    CANONICAL_GENRE_MAP,
    ENRICHMENT_MAX_INCOMPLETE_ATTEMPTS,
    EXCLUDED_GENRES,
    GENRE_PRIORITY,
    enrichment_retry_window,
)
from ..models import Author, Book, Genre, Publisher, UnmappedSubject
from ._book_urls import cover_url_from_isbn, cover_url_from_olid

logger = logging.getLogger(__name__)

GOOGLE_BOOKS_API_KEY = os.getenv("GOOGLE_BOOKS_API_KEY")

# Shared (Redis-backed) circuit breaker: trips on a Google Books quota error
# (HTTP 429, or 403 with a quota reason) so every process — inline web
# enrichment and Celery workers alike — backs off together instead of burning
# the daily quota on requests that are doomed to fail. Books skipped or failed
# during the cooldown are NOT stamped google_books_last_checked, so they become
# eligible again as soon as the cooldown lifts rather than waiting out
# ENRICHMENT_RETRY_AFTER.
GOOGLE_BOOKS_COOLDOWN_KEY = "google_books_quota_cooldown"
GOOGLE_BOOKS_COOLDOWN_SECONDS = 3600

# Google reports 403 for both quota exhaustion and authorization problems; the
# body's error reason distinguishes them so we can log config errors loudly.
_GB_QUOTA_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "quotaExceeded"}


# Matches a `key=<value>` query parameter (Google API keys are AIza… but keep
# this permissive so a rotated/old key still gets scrubbed). Stops at the next
# `&`, whitespace, or quote so we only redact the key value itself.
_API_KEY_QUERY_RE = re.compile(r"([?&]key=)[^&\s\"']+", re.IGNORECASE)


def _redact_api_key(text):
    """Strip the Google Books API key from anything we log or persist.

    requests embeds the full request URL (including `&key=...`) in its
    exception string, so error logs and analytics error_messages would
    otherwise leak the key in plaintext.

    Two layers: replace the exact current key (covers keys that appear without
    the `key=` prefix), then regex-scrub any `key=<value>` query param — the
    latter catches an old/rotated key that no longer matches the env var.
    """
    if not text:
        return text
    text = str(text)
    if GOOGLE_BOOKS_API_KEY:
        text = text.replace(GOOGLE_BOOKS_API_KEY, "***REDACTED***")
    text = _API_KEY_QUERY_RE.sub(r"\1***REDACTED***", text)
    return text


# US-027b: Precompile alias regexes at import time so we don't re-run
# `re.compile(r"\b" + re.escape(alias) + r"\b")` once per book per alias.
# Longest aliases first so e.g. "science fiction" beats "science".
_COMPILED_ALIAS_PATTERNS = [
    (re.compile(r"\b" + re.escape(alias) + r"\b"), CANONICAL_GENRE_MAP[alias], alias)
    for alias in sorted(CANONICAL_GENRE_MAP.keys(), key=len, reverse=True)
]


def _throttle():
    """US-027: per-call sleep between external API hits.

    Skipped when `settings.ENABLE_PARALLEL_ENRICHMENT` is True; the Celery
    `rate_limit="60/m"` on `enrich_book_task` is the unconditional safety net.
    """
    if not settings.ENABLE_PARALLEL_ENRICHMENT:
        time.sleep(1.2)


def _clean_title_for_api(title):
    clean_title = re.sub(r"[\(\[].*?[\)\]]", "", title)
    clean_title = clean_title.split(":")[0]
    return clean_title.strip()


def _clean_and_canonicalize_genres(subjects, unmatched=None):
    """
    Canonicalize Open Library subjects into our genre taxonomy.

    This function is more strict about matching to prevent false positives where
    books get random genres that don't match their actual content.

    If `unmatched` (a set) is given, subjects that hit no alias and no exclusion
    are added to it, lowercased.
    """
    if not subjects:
        return set()

    canonical_genres = set()

    for subject in subjects:
        s_lower = subject.lower().strip()

        # Skip if this entire subject is in our exclusion list
        if s_lower in EXCLUDED_GENRES:
            continue

        matched = False
        for pattern, canonical_name, alias in _COMPILED_ALIAS_PATTERNS:
            if pattern.search(s_lower):
                # Double-check canonical name isn't excluded
                if canonical_name not in EXCLUDED_GENRES:
                    canonical_genres.add(canonical_name)
                    canonical_genres |= ALIAS_EXTRA_GENRES.get(alias, set())
                    matched = True
                    logger.debug(f"Matched '{subject}' to genre '{canonical_name}'")
                    break

        # Debug logging for unmatched subjects (helps identify missing aliases or needed exclusions)
        if not matched and s_lower:
            logger.debug(f"Could not match subject: '{subject}'")
            if unmatched is not None:
                unmatched.add(s_lower[:255])

    return canonical_genres


def is_subject_covered(name):
    """True once an alias or exclusion handles this subject (e.g. after adding it to GENRE_ALIASES)."""
    unmatched = set()
    _clean_and_canonicalize_genres([name], unmatched)
    return not unmatched


def _record_unmapped_subjects(names, example_title):
    """Count subjects no alias matched, once per enrichment, so analyze_genres can surface missing aliases."""
    if not names:
        return
    try:
        UnmappedSubject.objects.bulk_create(
            [UnmappedSubject(name=n, example_title=example_title[:255]) for n in names], ignore_conflicts=True
        )
        UnmappedSubject.objects.filter(name__in=names).update(seen_count=F("seen_count") + 1, last_seen=timezone.now())
    except DatabaseError as e:
        # Bookkeeping only: never fail an enrichment over it.
        logger.warning(f"Could not record unmapped subjects for '{example_title}': {e}")


def _canonicalize_google_books_categories(categories, unmatched=None):
    """
    Canonicalize Google Books categories into our genre taxonomy.

    Google Books categories are often more accurate than Open Library subjects.
    They come formatted like: "Fiction / Literary" or "History / Ancient / Rome",
    so we split on `/` first and then delegate to `_clean_and_canonicalize_genres`.

    A compound like "Fiction / Literary" splits into two individually-excluded
    tokens but carries a real signal as a pair, so the first two segments are
    also looked up as an exact compound alias ("fiction / literary"). Exact
    lookup, not the regex search: searching the whole string would let any
    alias inside any segment win ("Fiction / Psychological" -> psychology).
    """
    if not categories:
        return set()

    flat = [part for cat in categories for part in cat.split("/")]
    genres = _clean_and_canonicalize_genres(flat, unmatched)

    for cat in categories:
        if "/" not in cat:
            continue
        compound = " / ".join(part.strip().lower() for part in cat.split("/")[:2])
        canonical_name = CANONICAL_GENRE_MAP.get(compound)
        if canonical_name and canonical_name not in EXCLUDED_GENRES:
            genres.add(canonical_name)

    return genres


def get_book_details_for_seeder(title: str, author: str, session: requests.Session) -> dict:
    details = {}
    try:
        search_url = "https://openlibrary.org/search.json"
        search_params = {"title": _clean_title_for_api(title), "author": author}
        res_search = session.get(search_url, params=search_params, timeout=10)
        res_search.raise_for_status()
        search_data = res_search.json()

        if not search_data.get("docs"):
            return {}  # Book not found

        search_result = search_data["docs"][0]
        edition_key = search_result.get("cover_edition_key")

        # Populate details we can get from the search
        if "first_publish_year" in search_result:
            details["publish_year"] = search_result["first_publish_year"]
        if "number_of_pages_median" in search_result:
            details["page_count"] = int(search_result["number_of_pages_median"])

        if edition_key:
            edition_url = f"https://openlibrary.org/books/{edition_key}.json"
            res_edition = session.get(edition_url, timeout=5)

            if res_edition.status_code == 200:
                edition_data = res_edition.json()
                if pubs := edition_data.get("publishers"):
                    details["publisher_name"] = pubs[0]  # Return the first publisher

    except requests.RequestException as e:
        logger.warning(f"API Error for '{title}': {e}")
        return {}

    return details


def _extract_edition_data(edition_data, book_details):
    """Extract page count, publisher, publish year, and ISBN from an OL edition response."""
    if pub_date := edition_data.get("publish_date"):
        if match := re.search(r"\d{4}", str(pub_date)):
            book_details["publish_year"] = int(match.group())
    if pages := edition_data.get("number_of_pages"):
        book_details["page_count"] = int(pages)
    if pubs := edition_data.get("publishers"):
        book_details["publisher"] = pubs[0]
    if isbns_13 := edition_data.get("isbn_13"):
        book_details["isbn_13"] = isbns_13[0]
    elif isbns_10 := edition_data.get("isbn_10"):
        book_details["isbn_13"] = isbns_10[0]


def _fetch_work_genres(work_key, book_title, session, book_details, slow_down=False, timeout=5):
    """Fetch genres from an OL work endpoint. Returns number of API calls made."""
    work_url = f"https://openlibrary.org{work_key}.json"
    work_response = session.get(work_url, timeout=timeout)
    if slow_down:
        _throttle()
    if work_response.status_code == 200:
        work_data = work_response.json()
        raw_subjects = work_data.get("subjects", [])
        logger.debug(f"Raw Subjects from API for '{book_title}': {raw_subjects}")
        unmatched = set()
        final_genres = list(_clean_and_canonicalize_genres(raw_subjects, unmatched))
        _record_unmapped_subjects(unmatched, book_title)
        logger.debug(f"Canonicalized Genres for '{book_title}': {final_genres}")
        book_details["genres"] = final_genres
    return 1


def _fetch_from_open_library(book, session, slow_down=False, quick_mode=False):
    """
    Fetches metadata from Open Library. Uses direct ISBN endpoint when available
    (skips search), then work endpoint for genres, and edition endpoint only if
    the book is missing page count/publisher/year data.

    quick_mode=True (inline enrichment during DNA calculation) uses reduced
    HTTP timeouts: 5s for search, 4s for work/edition/isbn detail endpoints.
    Open Library regularly answers in 2-3s, so the previous 1.5s detail budget
    timed out almost every call.
    """
    logger.debug(f"Querying Open Library for '{book.title}'")

    search_timeout = 5 if quick_mode else 10
    detail_timeout = 4 if quick_mode else 5

    book_details = {
        "genres": [],
        "publish_year": None,
        "publisher": None,
        "page_count": None,
        "isbn_13": None,
        "cover_id": None,
    }
    api_calls = 0

    try:
        # Fast path: direct ISBN lookup (skips search entirely)
        if book.isbn13:
            isbn_url = f"https://openlibrary.org/isbn/{book.isbn13}.json"
            res = session.get(isbn_url, timeout=detail_timeout)
            api_calls += 1
            if slow_down:
                _throttle()

            if res.status_code == 200:
                edition_data = res.json()
                _extract_edition_data(edition_data, book_details)

                # Get cover ID from the edition
                if covers := edition_data.get("covers"):
                    book_details["cover_id"] = covers[0]

                # Follow work key for genres
                if works := edition_data.get("works"):
                    work_key = works[0].get("key")
                    if work_key:
                        api_calls += _fetch_work_genres(
                            work_key, book.title, session, book_details, slow_down, timeout=detail_timeout
                        )

                track_external_api_call("open_library", book.pk, book.title, "success")
                return book_details, api_calls
            # ISBN lookup failed (404 etc) — fall through to search

        # Fallback: search by title+author
        search_url = "https://openlibrary.org/search.json"
        search_params = {"title": _clean_title_for_api(book.title), "author": book.author.name}
        res = session.get(search_url, params=search_params, timeout=search_timeout)
        api_calls += 1
        if slow_down:
            _throttle()

        res.raise_for_status()
        search_data = res.json()

        if not search_data.get("docs"):
            logger.debug(f"Open Library: Not found in search for '{book.title}'")
            track_external_api_call("open_library", book.pk, book.title, "not_found")
            return {}, api_calls

        search_result = search_data["docs"][0]
        work_key = search_result.get("key")
        edition_key = search_result.get("cover_edition_key")
        book_details["cover_id"] = search_result.get("cover_i")

        # Fetch genres from work endpoint
        if work_key:
            api_calls += _fetch_work_genres(
                work_key, book.title, session, book_details, slow_down, timeout=detail_timeout
            )

        # Skip edition endpoint if book already has all edition data
        if book.page_count and book.publisher and book.publish_year and book.isbn13:
            logger.debug(f"Skipping OL edition for '{book.title}' — already has page/publisher/year/isbn data")
        elif edition_key:
            edition_url = f"https://openlibrary.org/books/{edition_key}.json"
            edition_response = session.get(edition_url, timeout=detail_timeout)
            api_calls += 1
            if slow_down:
                _throttle()
            if edition_response.status_code == 200:
                _extract_edition_data(edition_response.json(), book_details)

        track_external_api_call("open_library", book.pk, book.title, "success")
        return book_details, api_calls

    except requests.RequestException as e:
        logger.error(f"Open Library API Error for '{book.title}': {e}")
        status_code = getattr(e.response, "status_code", None) if hasattr(e, "response") else None
        track_external_api_call(
            "open_library", book.pk, book.title, "error", status_code=status_code, error_message=str(e)
        )
        return {}, api_calls or 1


def _fetch_ratings_and_categories_from_google_books(book, session, slow_down=False, quick_mode=False):
    """
    Fetches ratings AND categories (genres) from Google Books.
    Google Books categories are often more accurate than Open Library subjects.
    Returns a dictionary of data and the number of API calls made (always 1 or 0).
    Returns None instead of a dict when the attempt failed (quota cooldown or
    request error) — callers must treat that as "retry later", not "no data".

    quick_mode=True uses a reduced 5s HTTP timeout for inline enrichment.
    """
    if not GOOGLE_BOOKS_API_KEY:
        return {}, 0  # No API key, so no call is made

    if safe_cache_get(GOOGLE_BOOKS_COOLDOWN_KEY):
        logger.debug(f"Google Books quota cooldown active; skipping fetch for '{book.title}'")
        return None, 0

    logger.debug(f"Querying Google Books for ratings and categories for '{book.title}'")
    if book.isbn13:
        query = f"isbn:{book.isbn13}"
    else:
        title_q = requests.utils.quote(book.title)
        author_q = requests.utils.quote(book.author.name)
        query = f"intitle:{title_q}+inauthor:{author_q}"

    url = f"https://www.googleapis.com/books/v1/volumes?q={query}&key={GOOGLE_BOOKS_API_KEY}"

    try:
        res = session.get(url, timeout=5 if quick_mode else 10)

        if slow_down:
            _throttle()

        res.raise_for_status()
        data = res.json()

        # totalItems can be non-zero while "items" is absent, so key off items.
        items = data.get("items") or []
        if not items:
            logger.debug(f"Google Books: Not found for '{book.title}'")
            track_external_api_call("google_books", book.pk, book.title, "not_found")
            return {}, 1

        volume_info = items[0].get("volumeInfo", {})

        result = {
            "ratings_count": volume_info.get("ratingsCount"),
            "average_rating": volume_info.get("averageRating"),
        }

        # Capture thumbnail URL for cover
        image_links = volume_info.get("imageLinks", {})
        if thumbnail := image_links.get("thumbnail"):
            result["thumbnail_url"] = thumbnail.replace("http://", "https://")

        # Also fetch categories (Google Books' genre equivalent)
        if categories := volume_info.get("categories"):
            # Google Books categories are often prefixed with something like "Fiction / Literary"
            # We want to canonicalize these
            logger.debug(f"Google Books categories for '{book.title}': {categories}")

            # Filter out generic "Fiction" category - not useful for genre classification
            filtered_categories = [cat for cat in categories if cat.lower() not in ["fiction", "general"]]

            if filtered_categories:
                result["categories"] = filtered_categories
                logger.debug(f"Filtered Google Books categories: {filtered_categories}")
            else:
                logger.debug(f"All Google Books categories filtered out (too generic)")

        track_external_api_call("google_books", book.pk, book.title, "success")
        return result, 1

    except requests.RequestException as e:
        # str(e) contains the request URL, which carries &key=... — redact before logging/persisting.
        safe_error = _redact_api_key(e)
        logger.error(f"Google Books API Error for '{book.title}': {safe_error}")
        status_code = getattr(e.response, "status_code", None) if hasattr(e, "response") else None
        track_external_api_call(
            "google_books", book.pk, book.title, "error", status_code=status_code, error_message=safe_error
        )
        if status_code in (429, 403):
            reason = None
            try:
                reason = e.response.json()["error"]["errors"][0]["reason"]
            except Exception:  # noqa: BLE001 — error body shape varies; the reason is best-effort
                pass
            if status_code == 403 and reason not in _GB_QUOTA_REASONS:
                logger.error(
                    f"Google Books returned HTTP 403 ({reason or 'no reason in body'}) — this looks like an "
                    f"API key or API-enablement problem, not quota. Check GOOGLE_BOOKS_API_KEY. "
                    f"Backing off for {GOOGLE_BOOKS_COOLDOWN_SECONDS}s anyway."
                )
            else:
                logger.warning(
                    f"Google Books quota exhausted (HTTP {status_code}); "
                    f"backing off for {GOOGLE_BOOKS_COOLDOWN_SECONDS}s"
                )
            safe_cache_set(GOOGLE_BOOKS_COOLDOWN_KEY, 1, timeout=GOOGLE_BOOKS_COOLDOWN_SECONDS)
        return None, 1


def enrich_book_from_apis(book, session, slow_down=False, quick_mode=False):
    """
    The main public function to enrich a single Book object.
    It orchestrates the calls to the different APIs, but only if data is missing.
    Returns the updated book object and the total number of API calls made.

    quick_mode=True reduces internal HTTP timeouts (5s OL search, 4s OL
    work/edition, 5s Google Books) for inline enrichment during DNA calculation,
    where a single slow API response must not stall the whole upload.
    """
    ol_api_calls = 0
    gb_api_calls = 0
    gb_data = {}  # May not be populated if GB enrichment already ran
    is_updated = False
    original_isbn13 = book.isbn13

    # Always refresh genres from Open Library even if other data exists
    ol_data, calls_made = _fetch_from_open_library(book, session, slow_down, quick_mode=quick_mode)
    ol_api_calls += calls_made

    if ol_data:
        if not book.isbn13 and ol_data.get("isbn_13"):
            book.isbn13 = ol_data["isbn_13"]
            is_updated = True
        if not book.page_count and ol_data.get("page_count"):
            book.page_count = ol_data["page_count"]
            is_updated = True
        if not book.publish_year and ol_data.get("publish_year"):
            book.publish_year = ol_data["publish_year"]
            is_updated = True

        if publisher_name := ol_data.get("publisher"):
            if not book.publisher:
                publisher_obj, _ = Publisher.objects.get_or_create(
                    normalized_name=Author._normalize(publisher_name), defaults={"name": publisher_name}
                )
                book.publisher = publisher_obj
                is_updated = True

    # Open Library genres are held back and merged with Google Books below —
    # neither source replaces the other any more.
    ol_genres = set(ol_data.get("genres") or []) if ol_data else set()

    # Google Books: fetched for ratings + categories (its categories carry
    # higher confidence than OL subjects, so they lead the merge below). Fetched
    # once per book, then not again until the attempt is older than
    # enrichment_retry_window(book) — so a book that got zero genres retries later when
    # the APIs may have data, but a freshly-checked book isn't re-hit every upload.
    gb_genres = set()
    gb_exchange_completed = False
    gb_check_due = book.google_books_last_checked is None or (
        timezone.now() - book.google_books_last_checked >= enrichment_retry_window(book)
    )
    if gb_check_due:
        gb_data, calls_made = _fetch_ratings_and_categories_from_google_books(
            book, session, slow_down, quick_mode=quick_mode
        )
        gb_api_calls += calls_made

        if gb_data is None:
            # Attempt failed (quota cooldown, transport error). Leave the book
            # unstamped so it's retried as soon as conditions recover, instead
            # of waiting out the full ENRICHMENT_RETRY_AFTER window.
            pass
        else:
            if gb_data.get("ratings_count") is not None:
                book.google_books_ratings_count = gb_data["ratings_count"]
                is_updated = True
            if gb_data.get("average_rating") is not None:
                book.google_books_average_rating = gb_data["average_rating"]
                is_updated = True

            if google_genres := gb_data.get("categories"):
                unmatched = set()
                gb_genres = set(_canonicalize_google_books_categories(google_genres, unmatched))
                _record_unmapped_subjects(unmatched, book.title)

            # Mark as checked only after a *completed* API exchange (including
            # a clean "not found") — never after a failed one.
            book.google_books_last_checked = timezone.now()
            gb_exchange_completed = True
            is_updated = True

    # Merge both sources: Google Books canonical genres first (higher
    # confidence), Open Library supplements. The combined set is priority-sorted
    # so the most specific genres survive the cap regardless of source.
    # A failed GB fetch would leave only OL genres; don't let that wipe a book's existing genres.
    gb_failed = gb_check_due and not gb_exchange_completed
    if (combined_genres := gb_genres | ol_genres) and not (gb_failed and book.genres.exists()):
        logger.debug(f"Merged genres for '{book.title}': GB={sorted(gb_genres)}, OL={sorted(ol_genres)}")

        # Sort genres by priority (most specific first)
        prioritized_genres = sorted(
            combined_genres, key=lambda g: GENRE_PRIORITY.index(g) if g in GENRE_PRIORITY else 999
        )

        # Take top 5-6 genres (aim for 5, allow up to 6 if they're all highly specific)
        if len(prioritized_genres) <= 6:
            genres_to_add_limited = prioritized_genres
        elif prioritized_genres[5] in [
            "fantasy",
            "science fiction",
            "thriller",
            "horror",
            "historical fiction",
            "romance",
        ]:
            # If we have 6+ specific fiction genres, take all 6
            genres_to_add_limited = prioritized_genres[:6]
        else:
            # Otherwise, take top 5
            genres_to_add_limited = prioritized_genres[:5]

        # Always clear and replace existing genres with fresh API data.
        # No need to save here - ManyToMany changes are persisted immediately.
        book.genres.clear()
        genre_objs = [Genre.objects.get_or_create(name=g_name)[0] for g_name in genres_to_add_limited]
        book.genres.add(*genre_objs)
        # API genres replace any LLM-backfilled ones, so the book is no longer LLM-sourced.
        book.genres_from_llm = False
        is_updated = True
        logger.debug(
            f"Added {len(genres_to_add_limited)} genres (limited from {len(combined_genres)}): {genres_to_add_limited}"
        )

    # Count consecutive full exchanges that still left the book incomplete, so
    # enrichment_retry_window can stop re-querying books the APIs can't fill.
    # Only completed exchanges count: a 5xx or quota failure says nothing about
    # whether the data exists.
    if gb_exchange_completed:
        is_complete = bool(book.page_count and book.publish_year and book.genres.exists())
        book.enrichment_incomplete_attempts = 0 if is_complete else book.enrichment_incomplete_attempts + 1
        if book.enrichment_incomplete_attempts == ENRICHMENT_MAX_INCOMPLETE_ATTEMPTS:
            logger.info(
                f"'{book.title}' still incomplete after {ENRICHMENT_MAX_INCOMPLETE_ATTEMPTS} attempts; backing off"
            )

    # --- Set cover_url from best available source (only if not already set) ---
    if not book.cover_url:
        new_cover_url = None
        if ol_data.get("cover_id"):
            new_cover_url = cover_url_from_olid(ol_data["cover_id"])
        elif book.isbn13:
            new_cover_url = cover_url_from_isbn(book.isbn13)

        # Defensive: gb_data is a dict on every path today, but guard anyway so a
        # future refactor can't reintroduce the `NoneType has no attribute 'get'`
        # crash seen in stale-worker enrichment runs.
        gb_data = gb_data or {}
        if not new_cover_url and gb_data.get("thumbnail_url"):
            new_cover_url = gb_data["thumbnail_url"]

        if new_cover_url:
            book.cover_url = new_cover_url
            is_updated = True

    if is_updated:
        try:
            with transaction.atomic():
                book.save()
            logger.info(f"Successfully enriched and saved '{book.title}'")
        except IntegrityError as e:
            # Another Book owns the fetched isbn13; drop it and keep everything else.
            logger.warning(f"ISBN conflict saving '{book.title}', keeping original isbn13. Error: {e}")
            book.isbn13 = original_isbn13
            book.save()
    else:
        logger.debug(f"No new data found to update for '{book.title}'")

    # Always refresh from DB to get the current state of genres
    book.refresh_from_db()

    return book, ol_api_calls, gb_api_calls
