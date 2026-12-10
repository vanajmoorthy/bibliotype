"""Tests for the regenerate_dna management command's genre handling.

The command rebuilds reader types from stored Genre rows, which may predate
genre renames (e.g. "classics" → "classic fiction"). The per-book genre sets
fed to assign_reader_type must be canonicalized, or old-vocab rows silently
stop counting toward genre-share reader types.
"""

from datetime import date, timedelta

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from core.models import Author, Book, Genre, UserBook


class RegenerateDnaGenreCanonicalizationTests(TestCase):
    def test_old_vocab_genre_rows_drive_reader_type(self):
        """A library of pre-rename "classics" rows must still score Literary Luminary.

        Raw {"classics"} sets don't intersect the canonical {"literary fiction",
        "classic fiction"} target, so without canonicalization the share is 0 and
        the user falls back to Eclectic Reader.
        """
        user = User.objects.create_user(username="regen", email="regen@example.com", password="x")
        profile = user.userprofile
        profile.dna_data = {"reader_type": "Eclectic Reader", "user_stats": {}}
        profile.save()

        # Distinct authors per book so Author Loyalist can't tie Literary Luminary
        classics = Genre.objects.create(name="classics")  # pre-rename Genre row
        for i in range(12):
            author = Author.objects.create(name=f"Old Vocab Author {i}")
            book = Book.objects.create(title=f"Classic Tome {i}", author=author, page_count=320)
            book.genres.add(classics)
            UserBook.objects.create(
                user=user,
                book=book,
                user_rating=4,
                date_read=date(2022, 1, 1) + timedelta(days=30 * i),
            )

        call_command("regenerate_dna", "--username", "regen")

        profile.refresh_from_db()
        self.assertEqual(profile.dna_data["reader_type"], "Literary Luminary")
        self.assertGreater(profile.dna_data["reader_type_scores"].get("Literary Luminary", 0), 0)
        # top_genres was already canonicalized before this fix — guard it stays so
        self.assertEqual(profile.dna_data["top_genres"][0][0], "classic fiction")


class RegenerateDnaCarryForwardTests(TestCase):
    """Series Slayer / Comfort Rereader are carried forward from stored scores (their
    signals live only in the CSV), behind the same library-size guard as scoring."""

    def _user_with_library(self, username, n_books):
        user = User.objects.create_user(username=username, email=f"{username}@example.com", password="x")
        profile = user.userprofile
        profile.dna_data = {
            "reader_type": "Comfort Rereader",
            "reader_type_scores": {"Comfort Rereader": 100, "Series Slayer": 80},
            "user_stats": {},
        }
        profile.save()
        for i in range(n_books):
            author = Author.objects.create(name=f"{username} Author {i}")
            book = Book.objects.create(title=f"{username} Book {i}", author=author, page_count=320)
            UserBook.objects.create(user=user, book=book, user_rating=4, date_read=date(2022, 1, 1))
        return profile

    def test_small_library_drops_carried_scores(self):
        profile = self._user_with_library("tiny", 3)
        call_command("regenerate_dna", "--username", "tiny")
        profile.refresh_from_db()
        self.assertNotIn("Comfort Rereader", profile.dna_data["reader_type_scores"])
        self.assertNotIn("Series Slayer", profile.dna_data["reader_type_scores"])
        self.assertNotEqual(profile.dna_data["reader_type"], "Comfort Rereader")
        # Under MIN_SIGNAL_BOOKS the fallback is Budding Reader, not Eclectic Reader
        self.assertEqual(profile.dna_data["reader_type"], "Budding Reader")
        self.assertEqual(profile.reader_type, "Budding Reader")

    def test_library_at_threshold_keeps_carried_scores(self):
        profile = self._user_with_library("big", 12)
        call_command("regenerate_dna", "--username", "big")
        profile.refresh_from_db()
        self.assertEqual(profile.dna_data["reader_type_scores"].get("Comfort Rereader"), 100)
        self.assertEqual(profile.dna_data["reader_type"], "Comfort Rereader")
