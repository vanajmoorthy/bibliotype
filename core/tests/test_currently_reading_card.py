"""The currently-reading tile on dashboards and public profiles."""

from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import UserProfile

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "currently-reading"}}
DNA = {
    "reader_type": "History Hound",
    "user_stats": {"total_books_read": 10},
    "currently_reading_count": 1,
    "currently_reading_books": [{"title": "Capital", "author": "Thomas Piketty"}],
}


@override_settings(CACHES=LOCMEM)
class CurrentlyReadingCardTests(TestCase):
    def test_public_profile_says_their_shelf(self):
        user = User.objects.create_user(username="reader", password="pw")
        UserProfile.objects.filter(user=user).update(dna_data=DNA, is_public=True)
        response = self.client.get(reverse("core:public_profile", kwargs={"username": "reader"}))
        self.assertContains(response, "on their currently-reading shelf")
        self.assertNotContains(response, "on your currently-reading shelf")

    def test_dashboard_says_your_shelf(self):
        html = render_to_string("core/partials/dna/currently_reading_card.html", {"dna": DNA})
        self.assertIn("on your currently-reading shelf", html)
