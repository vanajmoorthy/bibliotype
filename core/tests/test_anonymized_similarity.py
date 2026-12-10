"""Rating-distribution component of similarity against AnonymizedReadingProfile."""

from collections import Counter
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from core.models import AnonymizedReadingProfile, AnonymousUserSession
from core.services.anonymization_service import anonymize_session
from core.services.user_similarity_service import calculate_similarity_with_anonymized


def _ctx(rating_dist):
    return {
        "genre_weights": Counter(),
        "author_weights": Counter(),
        "top_book_ids": set(),
        "rating_dist": Counter(rating_dist),
    }


class AnonymizedRatingSimilarityTests(TestCase):
    def _profile(self, rating_distribution):
        return AnonymizedReadingProfile.objects.create(
            total_books_read=10, reader_type="Eclectic Reader", rating_distribution=rating_distribution
        )

    def test_matching_rating_distributions_score_rating_component(self):
        # Reloaded so the JSONField round-trips its keys as strings, as in production
        profile = AnonymizedReadingProfile.objects.get(pk=self._profile({"5": 3, "4": 2}).pk)

        result = calculate_similarity_with_anonymized(_ctx({5: 3, 4: 2}), profile)

        self.assertAlmostEqual(result["rating_similarity"], 1.0)
        self.assertAlmostEqual(result["similarity_score"], 0.20)

    def test_profile_without_rating_data_scores_zero_rating_component(self):
        profile = self._profile({})

        result = calculate_similarity_with_anonymized(_ctx({5: 3}), profile)

        self.assertEqual(result["rating_similarity"], 0)

    def test_anonymize_session_stores_rating_distribution(self):
        session = AnonymousUserSession.objects.create(
            session_key="ratingdist-session",
            dna_data={"user_stats": {"total_books_read": 12}, "reader_type": "Eclectic Reader"},
            book_ratings={"1": 5, "2": 5, "3": 4, "4": 2},
            expires_at=timezone.now() - timedelta(days=1),
        )

        self.assertTrue(anonymize_session(session))

        profile = AnonymizedReadingProfile.objects.get()
        self.assertEqual(profile.rating_distribution, {"5": 2, "4": 1, "2": 1})
