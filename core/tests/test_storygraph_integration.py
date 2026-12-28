"""End-to-end integration tests for StoryGraph upload flow.

Tests that the full StoryGraph CSV → DNA pipeline produces correct results:
- Tag-to-genre mapping pre-enrichment
- Mood/pace distributions in DNA
- Read Count drives Comfort Rereader scoring
- Enrichment completion detection via google_books_last_checked
"""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import Book, UserBook
from core.tests.base import PipelineTestCase

SG_HEADER = (
    "Title,Authors,Contributors,ISBN/UID,Format,Read Status,"
    "Date Added,Last Date Read,Dates Read,Read Count,Moods,Pace,"
    "Character- or Plot-Driven?,Strong Character Development?,"
    "Loveable Characters?,Diverse Characters?,Flawed Characters?,"
    "Star Rating,Review,Content Warnings,Content Warning Description,Tags,Owned?"
)


def _sg_row(
    title,
    author,
    isbn="",
    rating="4.0",
    moods="",
    pace="medium",
    read_count="1",
    tags="",
    date_read="2024/06/01",
):
    """Build a StoryGraph CSV row with given values."""
    return (
        f'"{title}","{author}",,{isbn},Paperback,read,2024/01/01,{date_read},,'
        f'{read_count},"{moods}",{pace},,,,,,{rating},,,,"{tags}",Yes'
    )


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_STORE_EAGER_RESULT=True,
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "storygraph-tests",
        }
    },
)
@patch("core.tasks.dna.MIN_BOOKS_FOR_DNA", 1)  # small fixtures; the minimum is tested in test_views_e2e
class StoryGraphUploadFlowTests(PipelineTestCase):
    """Verify full StoryGraph upload pipeline produces correct DNA output."""

    def setUp(self):
        super().setUp()
        self.client = Client()
        self.user = User.objects.create_user(username="sg_user", email="sg@test.com", password="testpass123")
        self.client.force_login(self.user)

    def tearDown(self):
        from django.db import connections

        for conn in connections.all():
            if conn.connection is not None:
                conn.close()
        connections.close_all()
        super().tearDown()

    def _upload(self, rows):
        """Helper: upload a StoryGraph CSV with given rows and run the task synchronously."""
        csv_content = (SG_HEADER + "\n" + "\n".join(rows)).encode("utf-8")
        csv_file = SimpleUploadedFile("storygraph.csv", csv_content, content_type="text/csv")
        return self.client.post(reverse("core:upload"), {"csv_file": csv_file})

    def test_storygraph_csv_creates_dna_with_csv_source(self):
        """Uploading a StoryGraph CSV produces DNA with csv_source='storygraph'."""
        self._upload(
            [
                _sg_row("Book A", "Author A", isbn="9780000000001", tags="sci-fi"),
                _sg_row("Book B", "Author B", isbn="9780000000002", tags="fantasy"),
            ]
        )

        self.user.refresh_from_db()
        dna = self.user.userprofile.dna_data
        self.assertIsNotNone(dna)
        self.assertEqual(dna["csv_source"], "storygraph")
        self.assertEqual(dna["user_stats"]["total_books_read"], 2)

    def test_storygraph_tags_apply_canonical_genres_pre_enrichment(self):
        """Tags like 'sci-fi' produce canonical genres on Books before enrichment runs."""
        self._upload(
            [
                _sg_row("SciFi Book", "A1", isbn="9780000001001", tags="sci-fi"),
                _sg_row("Fantasy Book", "A2", isbn="9780000001002", tags="fantasy"),
                _sg_row("Dystopian Book", "A3", isbn="9780000001003", tags="dystopian"),
            ]
        )

        # Verify books got genres from tags (without API enrichment)
        scifi = Book.objects.get(title="SciFi Book")
        fantasy = Book.objects.get(title="Fantasy Book")
        dystopian = Book.objects.get(title="Dystopian Book")

        self.assertIn("science fiction", set(scifi.genres.values_list("name", flat=True)))
        self.assertIn("fantasy", set(fantasy.genres.values_list("name", flat=True)))
        self.assertIn("dystopian", set(dystopian.genres.values_list("name", flat=True)))

    def test_storygraph_mood_distribution_in_dna(self):
        """Mood column populates dna['mood_distribution'] with correct counts."""
        self._upload(
            [
                _sg_row("A", "A1", isbn="9780000002001", moods="dark, reflective"),
                _sg_row("B", "A2", isbn="9780000002002", moods="dark, adventurous"),
                _sg_row("C", "A3", isbn="9780000002003", moods="lighthearted"),
            ]
        )

        self.user.refresh_from_db()
        moods = dict(self.user.userprofile.dna_data.get("mood_distribution", []))
        self.assertEqual(moods["dark"], 2)
        self.assertEqual(moods["reflective"], 1)
        self.assertEqual(moods["adventurous"], 1)
        self.assertEqual(moods["lighthearted"], 1)

    def test_storygraph_pace_distribution_in_dna(self):
        """Pace column populates dna['pace_distribution'] with correct counts."""
        self._upload(
            [
                _sg_row("A", "A1", isbn="9780000003001", pace="slow"),
                _sg_row("B", "A2", isbn="9780000003002", pace="fast"),
                _sg_row("C", "A3", isbn="9780000003003", pace="slow"),
                _sg_row("D", "A4", isbn="9780000003004", pace="medium"),
            ]
        )

        self.user.refresh_from_db()
        pace = dict(self.user.userprofile.dna_data.get("pace_distribution", []))
        self.assertEqual(pace["slow"], 2)
        self.assertEqual(pace["fast"], 1)
        self.assertEqual(pace["medium"], 1)

    def test_blank_pace_and_moods_columns_still_generate_dna(self):
        """An all-blank Pace column must not be inferred as float and crash on .str."""
        self._upload(
            [
                _sg_row("A", "A1", isbn="9780000005001", pace=""),
                _sg_row("B", "A2", isbn="9780000005002", pace=""),
            ]
        )

        self.user.refresh_from_db()
        dna = self.user.userprofile.dna_data
        self.assertEqual(dna["user_stats"]["total_books_read"], 2)
        self.assertEqual(dna["pace_distribution"], [])
        self.assertEqual(dna["mood_distribution"], [])

    def test_numeric_text_columns_still_generate_dna(self):
        """Libraries whose titles, authors and reviews are all numeric keep them as text."""
        header = "Title,Authors,Read Status,Star Rating,Review"
        rows = ["1984,1001,read,5.0,10", "2666,1002,read,4.0,9"]
        csv_file = SimpleUploadedFile(
            "storygraph.csv", "\n".join([header, *rows]).encode("utf-8"), content_type="text/csv"
        )
        self.client.post(reverse("core:upload"), {"csv_file": csv_file})

        self.user.refresh_from_db()
        self.assertEqual(self.user.userprofile.dna_data["user_stats"]["total_books_read"], 2)
        self.assertTrue(Book.objects.filter(title="1984", author__name="1001").exists())

    def test_all_digit_isbn_column_with_a_blank_keeps_its_isbns(self):
        """Inferred as float, 9780306406157 would become an unusable "9780306406157.0"."""
        self._upload(
            [
                _sg_row("A", "A1", isbn="9780306406157"),
                _sg_row("B", "A2", isbn="0140328726"),
                _sg_row("C", "A3", isbn=""),
            ]
        )

        self.assertEqual(Book.objects.get(title="A").isbn13, "9780306406157")
        self.assertEqual(Book.objects.get(title="B").isbn13, "9780140328721")

    def test_file_without_authors_is_rejected_and_keeps_the_library(self):
        """Nothing in it can be synced, so it must not clear the existing books as stale."""
        self._upload([_sg_row("A", "A1", isbn="9780000006001"), _sg_row("B", "A2", isbn="9780000006002")])
        self._upload([_sg_row("C", ""), _sg_row("D", " ")])

        self.assertEqual(UserBook.objects.filter(user=self.user).count(), 2)
        self.user.refresh_from_db()
        self.assertEqual(self.user.userprofile.dna_data["user_stats"]["total_books_read"], 2)

    def test_storygraph_read_count_drives_comfort_rereader(self):
        """Read Count > 1 contributes 3 points per reread to Comfort Rereader."""
        self._upload(
            [
                _sg_row("A", "A1", isbn="9780000004001", read_count="3", tags="sci-fi"),
                _sg_row("B", "A2", isbn="9780000004002", read_count="2", tags="fantasy"),
                _sg_row("C", "A3", isbn="9780000004003", read_count="1", tags="thriller"),
                # Padding to MIN_SIGNAL_BOOKS: the reread signal is ignored on smaller libraries
                *[
                    _sg_row(f"F{i}", f"F{i}", isbn=f"978000000401{i}", read_count="1", tags="thriller")
                    for i in range(7)
                ],
            ]
        )

        self.user.refresh_from_db()
        scores = self.user.userprofile.dna_data.get("reader_type_scores", {})
        # 2 books with Read Count > 1 out of 10 total → 20% reread rate > floor (3%)
        # With the new normalized scorer, scores are 0-100 (not raw additive points).
        self.assertGreater(scores.get("Comfort Rereader", 0), 0, "Comfort Rereader should score > 0")


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_STORE_EAGER_RESULT=True,
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "enrichment-completion-tests",
        }
    },
)
class EnrichmentCompletionDetectionTests(TransactionTestCase):
    """Verify the enrichment status endpoint and dashboard view detect completion correctly."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(username="ec_user", email="ec@test.com", password="testpass123")
        self.client.force_login(self.user)
        self.profile = self.user.userprofile
        self.profile.dna_data = {"user_stats": {"total_pages_read": 100, "avg_book_length": 100}}
        self.profile.save()

    def tearDown(self):
        from django.db import connections

        for conn in connections.all():
            if conn.connection is not None:
                conn.close()
        connections.close_all()
        super().tearDown()

    def _create_book(self, title, isbn, attempted=False, page_count=None, publish_year=None):
        """Create a book and link to test user via UserBook."""
        from core.models import Author

        author, _ = Author.objects.get_or_create(name=f"Author of {title}")
        book = Book.objects.create(
            title=title,
            normalized_title=Book._normalize_title(title),
            author=author,
            isbn13=isbn,
            google_books_last_checked=timezone.now() if attempted else None,
            page_count=page_count,
            publish_year=publish_year,
        )
        UserBook.objects.create(user=self.user, book=book)
        return book

    def test_pending_when_some_books_unattempted(self):
        """Endpoint returns pending=true when any user book lacks google_books_last_checked."""
        self._create_book("Book A", "9789000000001", attempted=True)
        self._create_book("Book B", "9789000000002", attempted=False)

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        data = response.json()
        self.assertTrue(data["pending"])
        # 1 of 2 attempted = 50%
        self.assertEqual(data["percent"], 50)

    def test_complete_when_all_books_attempted(self):
        """Endpoint returns pending=false when all user books have google_books_last_checked set."""
        self._create_book("Book A", "9789000000003", attempted=True)
        self._create_book("Book B", "9789000000004", attempted=True)

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        data = response.json()
        self.assertFalse(data["pending"])

    def test_pending_false_when_no_books(self):
        """Endpoint returns pending=false when user has no books."""
        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        data = response.json()
        self.assertFalse(data["pending"])

    def test_anonymous_user_redirected(self):
        """Endpoint requires login (returns 302 to login)."""
        self.client.logout()
        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        self.assertEqual(response.status_code, 302)

    def test_percent_calculation_uses_attempted_count(self):
        """Percent reflects books with google_books_last_checked set, not just genres present."""
        self._create_book("A", "9789000000010", attempted=True)
        self._create_book("B", "9789000000011", attempted=True)
        self._create_book("C", "9789000000012", attempted=True)
        self._create_book("D", "9789000000013", attempted=False)

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        data = response.json()
        self.assertEqual(data["percent"], 75)
        self.assertEqual(data["total"], 4)

    def test_pages_any_missing_false_when_all_books_have_page_count(self):
        """Goodreads case: every book has page_count from the CSV — no length banner needed."""
        self._create_book("A", "9789000000020", attempted=False, page_count=300, publish_year=2020)
        self._create_book("B", "9789000000021", attempted=False, page_count=200, publish_year=2021)

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        data = response.json()
        self.assertTrue(data["pending"])  # global enrichment still running
        self.assertFalse(data["pages_any_missing"])  # but page data is complete

    def test_pages_any_missing_true_when_any_book_missing_page_count(self):
        """One book missing page_count → length banner should show."""
        self._create_book("A", "9789000000022", attempted=False, page_count=300)
        self._create_book("B", "9789000000023", attempted=False, page_count=None)

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        data = response.json()
        self.assertTrue(data["pages_any_missing"])

    def test_year_any_missing_false_when_all_books_have_publish_year(self):
        """Goodreads case: every book has publish_year from the CSV — no year banner needed."""
        self._create_book("A", "9789000000024", attempted=False, page_count=300, publish_year=1999)
        self._create_book("B", "9789000000025", attempted=False, page_count=200, publish_year=2010)

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        data = response.json()
        self.assertTrue(data["pending"])
        self.assertFalse(data["year_any_missing"])

    def test_year_any_missing_true_when_any_book_missing_publish_year(self):
        """One book missing publish_year → year banner should show."""
        self._create_book("A", "9789000000026", attempted=False, publish_year=2020)
        self._create_book("B", "9789000000027", attempted=False, publish_year=None)

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        data = response.json()
        self.assertTrue(data["year_any_missing"])

    def _add_genres(self, book, genre_names):
        from core.models import Genre

        for name in genre_names:
            genre, _ = Genre.objects.get_or_create(name=name)
            book.genres.add(genre)

    def test_updated_stats_includes_live_fields(self):
        """The poll payload carries top_genres, unique_genres_count, and the
        fiction/nonfiction split so those tiles can update live (PR1)."""
        a = self._create_book("A", "9789000000030", attempted=True, page_count=300)
        self._add_genres(a, ["fantasy"])  # fiction
        b = self._create_book("B", "9789000000031", attempted=False, page_count=200)
        self._add_genres(b, ["history"])  # non-fiction

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        data = response.json()
        self.assertTrue(data["pending"])

        stats = data["updated_stats"]
        self.assertIn("top_genres", stats)
        self.assertEqual(stats["unique_genres_count"], 2)
        split = stats["fiction_nonfiction_split"]
        self.assertEqual(split["fiction_count"], 1)
        self.assertEqual(split["nonfiction_count"], 1)
        self.assertIn("defaulted_count", split)

    def test_updated_stats_includes_book_extremes(self):
        """Book extremes are derived from the DB and included in the poll payload
        once at least two books have differing page counts."""
        self._create_book("Long One", "9789000000032", attempted=True, page_count=500)
        self._create_book("Short One", "9789000000033", attempted=False, page_count=120)

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        stats = response.json()["updated_stats"]

        self.assertIsNotNone(stats["longest_book"])
        self.assertEqual(stats["longest_book"]["title"], "Long One")
        self.assertEqual(stats["longest_book"]["page_count"], 500)
        self.assertEqual(stats["shortest_book"]["title"], "Short One")
        self.assertEqual(stats["shortest_book"]["page_count"], 120)
        self.assertEqual(stats["page_difference"], 380)

    def test_book_extremes_null_when_fewer_than_two_paged_books(self):
        """With fewer than two books carrying a page count, extremes stay null so
        the client keeps the skeleton rather than flashing an empty card."""
        self._create_book("Only Paged", "9789000000034", attempted=True, page_count=300)
        self._create_book("No Pages", "9789000000035", attempted=False, page_count=None)

        response = self.client.get(reverse("core:api_status", args=["enrichment"]))
        stats = response.json()["updated_stats"]

        self.assertIsNone(stats["longest_book"])
        self.assertIsNone(stats["shortest_book"])
        self.assertIsNone(stats["page_difference"])


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_STORE_EAGER_RESULT=True,
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "upload-nonce-tests",
        }
    },
)
class UploadNonceTests(PipelineTestCase):
    """Verify upload nonce is set in cache before task dispatch (prevents race condition)."""

    def setUp(self):
        super().setUp()
        from django.core.cache import cache

        cache.clear()  # isolate the reject-while-pending in-flight marker between tests
        self.client = Client()
        self.user = User.objects.create_user(username="nonce_user", email="nonce@test.com", password="testpass123")
        self.client.force_login(self.user)

    def tearDown(self):
        from django.db import connections

        for conn in connections.all():
            if conn.connection is not None:
                conn.close()
        connections.close_all()
        super().tearDown()

    def test_upload_sets_nonce_in_cache(self):
        """Upload writes upload_nonce_{user_id} to cache."""
        from core.cache_utils import safe_cache_get

        csv_content = ("Title,Author,Exclusive Shelf,My Rating\n" "Test Book,Test Author,read,4\n").encode("utf-8")
        csv_file = SimpleUploadedFile("goodreads.csv", csv_content, content_type="text/csv")

        self.client.post(reverse("core:upload"), {"csv_file": csv_file})

        nonce = safe_cache_get(f"upload_nonce_{self.user.id}")
        self.assertIsNotNone(nonce)
        # nonce must be a uuid4 string
        self.assertEqual(len(nonce), 36)  # uuid4 hex is 36 chars including dashes

    def test_reupload_replaces_nonce(self):
        """Re-uploading replaces the cached nonce so old enrichment tasks exit early."""
        from core.cache_utils import safe_cache_get

        def upload():
            csv_content = ("Title,Author,Exclusive Shelf,My Rating\n" "Test Book,Test Author,read,4\n").encode("utf-8")
            csv_file = SimpleUploadedFile("g.csv", csv_content, content_type="text/csv")
            self.client.post(reverse("core:upload"), {"csv_file": csv_file})

        upload()
        first_nonce = safe_cache_get(f"upload_nonce_{self.user.id}")
        upload()
        second_nonce = safe_cache_get(f"upload_nonce_{self.user.id}")

        self.assertIsNotNone(first_nonce)
        self.assertIsNotNone(second_nonce)
        self.assertNotEqual(first_nonce, second_nonce)


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_STORE_EAGER_RESULT=True,
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "concurrent-upload-tests",
        }
    },
)
@patch("core.tasks.dna.MIN_BOOKS_FOR_DNA", 1)  # small fixtures; the minimum is tested in test_views_e2e
class ConcurrentUploadRejectTests(PipelineTestCase):
    """Re-uploading while a prior DNA task is genuinely in flight is rejected.

    Rather than revoking the prior task mid-flight (a SIGTERM that can leave it
    holding Postgres row locks long enough to stall the new task at ~50%), the
    new upload is refused while the prior task's in-flight marker is live and
    Celery reports it unfinished.
    """

    def setUp(self):
        super().setUp()
        from django.core.cache import cache

        cache.clear()  # locmem persists across tests in a class; isolate the in-flight marker
        self.client = Client()
        self.user = User.objects.create_user(username="revoke_user", email="revoke@test.com", password="testpass123")
        self.client.force_login(self.user)

    def tearDown(self):
        from django.db import connections

        for conn in connections.all():
            if conn.connection is not None:
                conn.close()
        connections.close_all()
        super().tearDown()

    def _upload(self):
        csv_content = ("Title,Author,Exclusive Shelf,My Rating\n" "Test Book,Test Author,read,4\n").encode("utf-8")
        csv_file = SimpleUploadedFile("g.csv", csv_content, content_type="text/csv")
        return self.client.post(reverse("core:upload"), {"csv_file": csv_file})

    def _mark_inflight(self):
        from core.cache_utils import safe_cache_set

        safe_cache_set(f"dna_task_inflight_{self.user.id}", "1", timeout=900)

    @patch("core.views.upload.generate_reading_dna_task.delay")
    def test_upload_rejected_while_prior_task_in_flight(self, mock_delay):
        """A live in-flight marker blocks the new upload — no second task dispatched."""
        self._mark_inflight()

        response = self._upload()

        self.assertEqual(response.status_code, 302)
        self.assertIn("processing=true", response.url)
        mock_delay.assert_not_called()

    def test_upload_allowed_when_no_marker(self):
        """With no in-flight marker, a new upload proceeds and runs the DNA task."""
        response = self._upload()

        self.assertEqual(response.status_code, 302)
        self.assertIn("processing=true", response.url)
        self.user.userprofile.refresh_from_db()
        self.assertIsNotNone(self.user.userprofile.pending_dna_task_id)

    def test_reupload_clears_stale_userbooks(self):
        """Books from a prior upload that aren't in the new CSV are removed (handhles
        orphans from a revoked task — calculate_full_dna deletes UserBooks not in the
        current upload)."""
        # First upload: one book
        first_csv = ("Title,Author,Exclusive Shelf,My Rating\n" "Old Book,Old Author,read,5\n").encode("utf-8")
        self.client.post(
            reverse("core:upload"),
            {"csv_file": SimpleUploadedFile("a.csv", first_csv, content_type="text/csv")},
        )
        self.assertTrue(UserBook.objects.filter(user=self.user, book__title="Old Book").exists())

        # Second upload: different book
        second_csv = ("Title,Author,Exclusive Shelf,My Rating\n" "New Book,New Author,read,4\n").encode("utf-8")
        self.client.post(
            reverse("core:upload"),
            {"csv_file": SimpleUploadedFile("b.csv", second_csv, content_type="text/csv")},
        )

        self.assertFalse(UserBook.objects.filter(user=self.user, book__title="Old Book").exists())
        self.assertTrue(UserBook.objects.filter(user=self.user, book__title="New Book").exists())
