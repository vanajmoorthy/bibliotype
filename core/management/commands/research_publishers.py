import logging
import time
from collections import Counter

import requests
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Count, Q
from django.utils import timezone

from core.models import Author, Publisher
from core.services.publisher_service import known_big5_parent, research_and_update_publisher

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Uses an AI to research and organize publishers."

    def add_arguments(self, parser):
        parser.add_argument("--recheck-all", action="store_true", help="Re-research all publishers.")
        parser.add_argument("--limit", type=int, default=50, help="Limit the number of publishers to check in one run.")
        parser.add_argument(
            "--known-imprints",
            action="store_true",
            help="Offline pass: mark every non-mainstream publisher that matches a known Big 5 imprint (no limit).",
        )

    def _log(self, msg):
        self.stdout.write(msg)
        logger.info(f"research_publishers: {msg}")

    def _warn(self, msg):
        self.stdout.write(self.style.WARNING(msg))
        logger.warning(f"research_publishers: {msg}")

    def handle(self, *args, **options):
        # No run-wide transaction: each publisher is saved as it's researched, so a crash or
        # deploy mid-run keeps everything done so far.
        if options["known_imprints"]:
            return self._mark_known_imprints()

        self._log("Starting AI-powered publisher research...")

        if options["recheck_all"]:
            publishers_to_check = Publisher.objects.all()
        else:
            publishers_to_check = Publisher.objects.filter(
                Q(mainstream_last_checked__isnull=True) & Q(parent__isnull=True)
            )
        # Most-read publishers first: they affect the most readers.
        publishers_to_check = publishers_to_check.annotate(book_count=Count("books")).order_by("-book_count")
        publishers_to_check = list(publishers_to_check[: options["limit"]])

        if not publishers_to_check:
            self._log("No publishers need researching at this time.")
            return

        self._log(f"Found {len(publishers_to_check)} publishers to research.")
        outcomes = Counter()

        with requests.Session() as session:
            session.headers.update({"User-Agent": settings.EXTERNAL_API_USER_AGENT})

            for publisher in publishers_to_check:
                self._log(f"  -> Researching: {publisher.name}...")
                outcome = research_and_update_publisher(publisher, session)
                outcomes[outcome] += 1
                if outcome == "retry":
                    self._warn(f"     - Transient failure for '{publisher.name}', left for the next run")
                time.sleep(2)

        self._log(
            f"Finished. Updated {outcomes['updated']}, no Wikipedia page {outcomes['no_page']}, "
            f"left to retry {outcomes['retry']}."
        )

    def _mark_known_imprints(self):
        marked = 0
        for publisher in Publisher.objects.filter(is_mainstream=False):
            if parent_name := known_big5_parent(publisher.name):
                parent_obj, _ = Publisher.objects.get_or_create(
                    normalized_name=Author._normalize(parent_name),
                    defaults={"name": parent_name, "is_mainstream": True},
                )
                publisher.is_mainstream = True
                if parent_obj.pk != publisher.pk:
                    publisher.parent = parent_obj
                publisher.mainstream_last_checked = timezone.now()
                publisher.save()
                marked += 1
        self._log(f"Marked {marked} publishers as known Big 5 imprints. Run regenerate_dna to update reader types.")
