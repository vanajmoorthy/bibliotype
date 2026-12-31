"""Dashboard views: the DNA dashboard and public profile pages."""

import logging

from django.contrib import messages
from django.contrib.auth.models import User
from django.shortcuts import redirect, render
from django.utils.safestring import mark_safe

from ..analytics.events import (
    track_anonymous_dna_displayed,
    track_dna_displayed,
    track_recommendation_error,
    track_recommendations_displayed,
    track_recommendations_generated,
)
from ..cache_utils import safe_cache_add
from ..seed_names import is_seed_user
from ._enrichment_stats import _compute_enrichment_progress
from ._helpers import (
    _enrich_dna_for_display,
    _get_recommendation_pool_display,
    _resolve_rec_source_names,
    get_request_dna,
)

logger = logging.getLogger(__name__)


def display_dna_view(request):
    is_processing = request.GET.get("processing") == "true"

    user_profile = None
    recommendations = []

    if request.user.is_authenticated:
        user_profile = request.user.userprofile
        user_profile.refresh_from_db()

        # Show processing screen for authenticated users when flagged, regardless of existing data
        if is_processing:
            return render(request, "core/dashboard.html", {"is_processing": True})

    dna_data = get_request_dna(request)

    if request.user.is_authenticated:
        if user_profile.dna_data:
            try:
                if user_profile.recommendations_data is not None:
                    recommendations = user_profile.recommendations_data
                    logger.info(f"Loaded {len(recommendations)} stored recommendations for user {request.user.id}")
                else:
                    # No stored recommendations yet - they're being generated asynchronously.
                    # Sentinel-guard via cache.add so concurrent dashboard polls don't
                    # spawn duplicate tasks. The sentinel is deleted when the task
                    # finishes (in generate_recommendations_task's finally block).
                    if safe_cache_add(f"recs_dispatching_{request.user.id}", 1, timeout=300):
                        from ..tasks import generate_recommendations_task

                        generate_recommendations_task.delay(request.user.id)
                        logger.info(f"No stored recommendations for user {request.user.id}, triggered generation")
                    else:
                        logger.info(
                            f"Skipped duplicate recommendations dispatch for user {request.user.id} " f"(sentinel held)"
                        )
                    recommendations = []

                # Track recommendations displayed (only if we have some).
                # recommendations_generated fires once in the Celery task; this
                # fires on every dashboard render with stored recs.
                if recommendations:
                    track_recommendations_displayed(
                        user_id=request.user.id,
                        recommendation_count=len(recommendations),
                        is_authenticated=True,
                        reader_type=(dna_data or {}).get("reader_type"),
                    )
            except Exception as e:
                logger.error(f"Error loading recommendations for user {request.user.id}: {e}", exc_info=True)
    else:
        # Anonymous user recommendations
        if dna_data and request.session.session_key:
            try:
                from ..services.recommendation_service import get_recommendations_for_anonymous

                # dna_data came from this visitor's AnonymousUserSession (get_request_dna), so the row exists.
                recommendations = get_recommendations_for_anonymous(request.session.session_key, limit=6)

                if recommendations:
                    for rec in recommendations:
                        rec["confidence_pct"] = int(rec.get("confidence", 0) * 100)
                        rec["primary_source_user"] = None
                        best_similarity = 0

                        for source in rec.get("sources", []):
                            if source.get("type") == "similar_user":
                                if source.get("similarity_score", 0) > best_similarity:
                                    best_similarity = source.get("similarity_score", 0)
                                    rec["primary_source_user"] = source

                    logger.info(f"Generated {len(recommendations)} recommendations for anonymous session")
                    # Track recommendations generated for anonymous user
                    track_recommendations_generated(
                        session_key=request.session.session_key,
                        recommendation_count=len(recommendations),
                        is_authenticated=False,
                        reader_type=dna_data.get("reader_type"),
                        source="anonymous_dashboard_view",
                    )
            except Exception as e:
                logger.error(f"Error generating recommendations for anonymous user: {e}", exc_info=True)

    if not request.user.is_authenticated and dna_data is None:
        messages.info(request, "First, upload your library file to generate your Bibliotype!")
        return redirect("core:home")

    # Track DNA displayed
    has_recommendations = len(recommendations) > 0
    reader_type = (dna_data or {}).get("reader_type")
    if request.user.is_authenticated:
        track_dna_displayed(
            request, is_authenticated=True, has_recommendations=has_recommendations, reader_type=reader_type
        )
    else:
        # Track anonymous DNA displayed
        track_anonymous_dna_displayed(
            session_key=request.session.session_key,
            has_recommendations=has_recommendations,
            reader_type=reader_type,
        )
        track_dna_displayed(
            request, is_authenticated=False, has_recommendations=has_recommendations, reader_type=reader_type
        )

    # Calculate title with proper possessive form
    title = None
    if request.user.is_authenticated:
        display_name = request.user.first_name if request.user.first_name else request.user.username
        display_name_lower = display_name.lower()
        if display_name_lower.endswith("s"):
            title = f"{display_name_lower}' bibliotype"
        else:
            title = f"{display_name_lower}'s bibliotype"

    # Nudge users with old DNA data to re-upload for currently-reading features
    if request.user.is_authenticated and user_profile and user_profile.dna_data:
        raw_dna = user_profile.dna_data
        if "currently_reading_count" not in raw_dna:
            messages.info(
                request,
                mark_safe(
                    "Re-upload your library to see your currently-reading books and get better recommendations! "
                    '<a href="/" class="hover:bg-brand-yellow font-bold underline">Upload now</a>'
                ),
            )

    dna_data = _enrich_dna_for_display(dna_data)

    # Compute per-tile enrichment progress (applies to all CSV sources —
    # genres are always async-enriched via Open Library / Google Books).
    # Anonymous users have no async enrichment, so we skip this entirely for them.
    enrichment = None
    if dna_data and request.user.is_authenticated:
        progress = _compute_enrichment_progress(request.user, user_profile, dna_data)
        if progress and progress["pending"]:
            enrichment = progress

    recommendations_meta = {}
    recommendations_pool_display = None
    if request.user.is_authenticated and user_profile:
        recommendations_meta = user_profile.recommendations_meta or {}
        if recommendations_meta:
            recommendations_pool_display = _get_recommendation_pool_display()

    recommendations_meta = _resolve_rec_source_names(recommendations, recommendations_meta)

    # Flag to tell the template to poll for recommendations
    recommendations_pending = (
        request.user.is_authenticated
        and user_profile
        and user_profile.dna_data
        and user_profile.recommendations_data is None
    )

    context = {
        "dna": dna_data,
        "user_profile": user_profile,
        "is_processing": False,
        "recommendations": recommendations,
        "recommendations_meta": recommendations_meta,
        "recommendations_pool_display": recommendations_pool_display,
        "recommendations_pending": recommendations_pending,
        "title": title,
        "enrichment": enrichment,
    }

    return render(request, "core/dashboard.html", context)


def public_profile_view(request, username):
    """Displays a user's public DNA."""
    from ..models import UserProfile

    try:
        profile_user = User.objects.get(username=username)
        profile = profile_user.userprofile
        # Refresh from database to ensure we have the latest is_public value
        profile.refresh_from_db()

        # Check privacy: only show if public OR if user is viewing their own profile
        # Render the same generic 404 as a nonexistent user so the two cases are
        # indistinguishable — a distinct "private" response would confirm the account exists
        is_owner = request.user.is_authenticated and request.user == profile_user
        if not profile.is_public and not is_owner:
            return render(request, "core/404.html", {"profile_page": True}, status=404)

        # No Bibliotype yet: owners are sent to upload one; everyone else gets the same
        # generic 404 as a nonexistent user so the page doesn't reveal which usernames exist
        if not profile.dna_data:
            if is_owner:
                messages.info(request, "First, upload your library file to generate your Bibliotype!")
                return redirect("core:home")
            return render(request, "core/404.html", {"profile_page": True}, status=404)

        display_name = profile_user.first_name if profile_user.first_name else profile_user.username
        display_name_lower = display_name.lower()

        if display_name_lower.endswith("s"):
            title = f"{display_name_lower}' bibliotype"
            heading_name = f"{display_name}'"
        else:
            title = f"{display_name_lower}'s bibliotype"
            heading_name = f"{display_name}'s"

        recommendations = []
        if profile.dna_data:
            try:
                if profile.recommendations_data:
                    recommendations = profile.recommendations_data
                    logger.info(
                        f"Loaded {len(recommendations)} stored recommendations for public profile {profile_user.username}"
                    )
                else:
                    # No stored recommendations - they may be generating
                    logger.info(f"No stored recommendations for public profile {profile_user.username}")
                    recommendations = []
            except Exception as e:
                # Log the error but don't break the page if recommendations fail
                logger.error(f"Failed to load recommendations for user {profile_user.username}: {e}", exc_info=True)
                # Track recommendation error in PostHog
                track_recommendation_error(
                    profile_user_id=profile_user.id,
                    error_type=type(e).__name__,
                    error_message=str(e),
                    context="public_profile_view",
                )
                recommendations = []  # Continue with empty recommendations

        enriched_dna = _enrich_dna_for_display(profile.dna_data)

        context = {
            "dna": enriched_dna,
            # Seed users are real people's exports under invented names: the template keeps
            # their written reviews off the page and the page out of search engines.
            "is_seed_profile": is_seed_user(profile_user),
            "profile_user": profile_user,
            "profile_view_event": {
                "profile_username": profile_user.username,
                "profile_user_id": profile_user.id,
                "viewer_type": (
                    "owner" if is_owner else "authenticated" if request.user.is_authenticated else "anonymous"
                ),
                "profile_reader_type": profile.reader_type or profile.dna_data.get("reader_type"),
                "profile_books_count": profile.dna_data.get("user_stats", {}).get("total_books_read"),
            },
            "title": title,
            "heading_name": heading_name,
            "recommendations": recommendations,
            "recommendations_meta": _resolve_rec_source_names(
                recommendations, profile.recommendations_meta, owner_name=display_name
            ),
            "recommendations_pool_display": (
                _get_recommendation_pool_display() if profile.recommendations_meta else None
            ),
        }
        return render(request, "core/public_profile.html", context)
    except (User.DoesNotExist, UserProfile.DoesNotExist):
        # Show a nicer 404 page instead of the default Django 404
        return render(request, "core/404.html", {"profile_page": True}, status=404)
