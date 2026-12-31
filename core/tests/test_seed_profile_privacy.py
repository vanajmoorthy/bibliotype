"""Seed users' profiles stay out of search engines and don't publish their reviews."""

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import UserProfile
from core.seed_names import SEED_EMAIL_DOMAIN

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "seed-privacy-tests"}}
DNA = {
    "reader_type": "History Hound",
    "user_stats": {"total_books_read": 77},
    "most_positive_review": {"Title": "Good Book", "Author": "A", "my_review": "glowing words", "sentiment": 0.9},
    "most_negative_review": {"Title": "Bad Book", "Author": "B", "my_review": "grumpy words", "sentiment": -0.9},
}


@override_settings(CACHES=LOCMEM)
class SeedProfilePrivacyTests(TestCase):
    def setUp(self):
        for username, email in (("seedreader", f"seed_001__x@{SEED_EMAIL_DOMAIN}"), ("realreader", "real@example.com")):
            user = User.objects.create_user(username=username, email=email, password="pw")
            UserProfile.objects.filter(user=user).update(dna_data=DNA, is_public=True)

    def _profile(self, username):
        response = self.client.get(reverse("core:public_profile", kwargs={"username": username}))
        self.assertEqual(response.status_code, 200)
        return response

    def test_seed_profile_is_noindex_without_reviews(self):
        response = self._profile("seedreader")
        self.assertContains(response, 'content="noindex"')
        self.assertNotContains(response, "index, follow")
        for text in ("glowing words", "grumpy words", "Most Positive Review"):
            self.assertNotContains(response, text)

    def test_real_profile_is_unchanged(self):
        response = self._profile("realreader")
        self.assertContains(response, "index, follow")
        self.assertNotContains(response, "noindex")
        self.assertContains(response, "glowing words")
        self.assertContains(response, "grumpy words")

    def test_sitemap_lists_only_real_profiles(self):
        body = self.client.get(reverse("core:sitemap_xml")).content.decode()
        self.assertIn("/u/realreader/", body)
        self.assertNotIn("seedreader", body)
