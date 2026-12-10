"""Dashboard edge cases for small or sparse libraries: review picks, plurals and labels."""

import pandas as pd
from django.template.loader import render_to_string
from django.test import SimpleTestCase

from core.services.dna.stats import compute_review_stats
from core.templatetags.dna_extras import average_rating_label

POSITIVE = "An absolutely wonderful, joyful and brilliant book. I loved every page."
NEGATIVE = "A dreadful, boring and awful slog. I hated it and regret reading it."
MILD = "It was a fine and pleasant enough read for a rainy weekend."


def _reviews(*rows):
    return pd.DataFrame([{"Title": t, "Author": "Author", "My Rating": r, "My Review": text} for t, r, text in rows])


class ReviewPicksTests(SimpleTestCase):
    def test_single_positive_review_only_shows_as_most_positive(self):
        pos, neg, total, *_ = compute_review_stats(_reviews(("Only", 4, POSITIVE)))
        self.assertEqual(total, 1)
        self.assertEqual(pos["Title"], "Only")
        self.assertIsNone(neg)

    def test_single_negative_review_only_shows_as_most_negative(self):
        pos, neg, *_ = compute_review_stats(_reviews(("Only", 2, NEGATIVE)))
        self.assertIsNone(pos)
        self.assertEqual(neg["Title"], "Only")

    def test_two_reviews_pick_one_each(self):
        pos, neg, *_ = compute_review_stats(_reviews(("Loved", 5, POSITIVE), ("Hated", 1, NEGATIVE)))
        self.assertEqual(pos["Title"], "Loved")
        self.assertEqual(neg["Title"], "Hated")

    def test_two_reviews_never_repeat_the_same_book(self):
        # The only five-star review is also the lowest-sentiment one, so the
        # fallbacks used to pick it for both sides.
        pos, neg, *_ = compute_review_stats(_reviews(("Five", 5, MILD), ("Three", 3, POSITIVE)))
        self.assertEqual(pos["Title"], "Five")
        self.assertEqual(neg["Title"], "Three")

    def test_no_reviews(self):
        pos, neg, total, *_ = compute_review_stats(_reviews(("Short", 4, "ok")))
        self.assertIsNone(pos)
        self.assertIsNone(neg)
        self.assertEqual(total, 0)


class TopGenresAuthorsPluralTests(SimpleTestCase):
    def test_single_book_counts_are_singular(self):
        html = render_to_string(
            "core/partials/dna/top_genres_authors_row.html",
            {"dna": {"top_genres": [("fantasy", 1), ("horror", 2)], "top_authors": [("Le Guin", 1)]}},
        )
        self.assertIn("(1 book)", html)
        self.assertIn("(2 books)", html)
        self.assertNotIn("(1 books)", html)


class ControversialRatingsCardTests(SimpleTestCase):
    BOOK = {"Title": "T", "Author": "A", "my_rating": 5.0, "average_rating": 2.5, "rating_difference": 2.5}

    def _render(self, dna):
        return render_to_string("core/partials/dna/controversial_ratings_card.html", {"dna": dna})

    def test_label_follows_csv_source(self):
        self.assertEqual(average_rating_label({"csv_source": "goodreads"}), "Goodreads")
        self.assertEqual(average_rating_label({}), "Goodreads")
        self.assertEqual(average_rating_label({"csv_source": "storygraph"}), "Average")

    def test_storygraph_upload_is_not_labelled_goodreads(self):
        html = self._render({"csv_source": "storygraph", "top_controversial_books": [self.BOOK]})
        self.assertNotIn("Goodreads", html)
        self.assertIn("Average", html)

    def test_goodreads_upload_keeps_goodreads_label(self):
        html = self._render({"csv_source": "goodreads", "top_controversial_books": [self.BOOK]})
        self.assertIn("Goodreads", html)

    def test_empty_state_spans_full_grid(self):
        html = self._render({"top_controversial_books": []})
        self.assertIn('class="col-span-full">Not enough data', html)
