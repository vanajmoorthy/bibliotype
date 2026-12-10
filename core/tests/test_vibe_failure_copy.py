from unittest.mock import patch

from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import TestCase, override_settings

FAILURE_COPY = "We couldn't write your vibe this time. Try generating your Bibliotype again."
PARTIAL = "core/partials/dna/vibe_display.html"


class VibeDisplayPartialTests(TestCase):
    def test_shows_failure_copy_when_flagged_and_vibe_missing(self):
        html = render_to_string(
            PARTIAL, {"dna": {"reading_vibe": [], "vibe_data_hash": None}, "show_vibe_failure": True}
        )
        self.assertIn(FAILURE_COPY, html)

    def test_hides_failure_copy_without_flag(self):
        html = render_to_string(PARTIAL, {"dna": {"reading_vibe": [], "vibe_data_hash": None}})
        self.assertNotIn(FAILURE_COPY, html)

    def test_renders_vibe_instead_of_failure_copy(self):
        html = render_to_string(
            PARTIAL, {"dna": {"reading_vibe": ["cosy dragons"], "vibe_data_hash": "h"}, "show_vibe_failure": True}
        )
        self.assertIn("cosy dragons", html)
        self.assertNotIn(FAILURE_COPY, html)


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class VibeFailureInPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="novibe", email="novibe@test.com", password="test123")
        self.user.userprofile.dna_data = {
            "reader_type": "Fantasy Fanatic",
            "top_genres": [["fantasy", 3]],
            "top_authors": [["A", 2]],
            "user_stats": {"total_books_read": 4, "total_pages_read": 0},
            "reading_vibe": [],
            "vibe_data_hash": None,
        }
        self.user.userprofile.reader_type = "Fantasy Fanatic"
        self.user.userprofile.is_public = True
        self.user.userprofile.save()

    @patch("core.tasks.generate_recommendations_task")
    def test_dashboard_shows_failure_copy(self, _mock_recs):
        self.client.force_login(self.user)
        response = self.client.get("/dashboard/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, FAILURE_COPY)

    def test_public_profile_hides_failure_copy(self):
        response = self.client.get(f"/u/{self.user.username}/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, FAILURE_COPY)
