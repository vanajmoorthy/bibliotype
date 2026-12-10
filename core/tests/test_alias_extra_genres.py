"""Aliases in ALIAS_EXTRA_GENRES add a second genre on top of their canonical one."""

from django.test import SimpleTestCase

from core.services.book_enrichment_service import _clean_and_canonicalize_genres
from core.services.genre_classification import parse_shelf_signals


class AliasExtraGenresTests(SimpleTestCase):
    def test_romantasy_subject_gives_fantasy_and_romance(self):
        self.assertEqual(_clean_and_canonicalize_genres(["Romantasy"]), {"fantasy", "romance"})

    def test_plain_fantasy_subject_gets_no_extra_genre(self):
        self.assertEqual(_clean_and_canonicalize_genres(["Epic fantasy"]), {"fantasy"})

    def test_romantasy_shelf_gives_fantasy_and_romance(self):
        _, _, shelf_genres = parse_shelf_signals("read, romantasy")
        self.assertEqual(shelf_genres, {"fantasy", "romance"})
