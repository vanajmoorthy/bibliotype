"""Publisher mainstream research: known Big 5 imprints skip the LLM; transient failures are retried."""

from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from core.models import Publisher
from core.services.publisher_service import known_big5_parent, research_publisher_identity


class KnownBig5ParentTests(SimpleTestCase):
    def test_imprints_the_llm_research_missed(self):
        cases = {
            "Orbit": "Hachette Livre",
            "Doubleday": "Penguin Random House",
            "Bantam Books": "Penguin Random House",
            "Tor": "Macmillan Publishers",
            "Doherty Associates, LLC, Tom": "Macmillan Publishers",
            "HarperPerennial": "HarperCollins",
            "Scribner Paperback Fiction": "Simon & Schuster",
        }
        for name, parent in cases.items():
            with self.subTest(name=name):
                self.assertEqual(known_big5_parent(name), parent)

    def test_independents_and_lookalikes_are_not_matched(self):
        for name in ["W.W. Norton & Company", "Torrey House Press", "Twenty-First Century Books", "Faber & Faber"]:
            with self.subTest(name=name):
                self.assertIsNone(known_big5_parent(name))

    @patch("core.services.publisher_service._llm")
    def test_research_short_circuits_for_known_imprints(self, mock_llm):
        session = MagicMock()
        findings = research_publisher_identity("Orbit", session)
        self.assertTrue(findings["is_mainstream"])
        self.assertEqual(findings["parent_company_name"], "Hachette Livre")
        session.get.assert_not_called()
        mock_llm.generate_json.assert_not_called()


class KnownImprintsCommandTests(TestCase):
    def test_marks_known_imprints_and_leaves_independents(self):
        Publisher.objects.create(name="Orbit", normalized_name="orbit")
        Publisher.objects.create(name="Faber & Faber", normalized_name="faberfaber")

        call_command("research_publishers", "--known-imprints", stdout=StringIO())

        orbit = Publisher.objects.get(name="Orbit")
        self.assertTrue(orbit.is_mainstream)
        self.assertEqual(orbit.parent.name, "Hachette Livre")
        self.assertFalse(Publisher.objects.get(name="Faber & Faber").is_mainstream)


class PublisherResearchRetryTests(TestCase):
    """Transient research failures leave the publisher unchecked so the next run retries it."""

    def _session(self, status_code, json_body=None):
        session = MagicMock()
        session.get.return_value = MagicMock(status_code=status_code, json=lambda: json_body or {})
        return session

    @patch("core.services.publisher_service._llm")
    def test_llm_failure_is_retryable_and_not_stamped(self, mock_llm):
        from core.services.publisher_service import research_and_update_publisher

        mock_llm.is_configured.return_value = True
        mock_llm.generate_json.return_value = None
        pub = Publisher.objects.create(name="Graywolf Press", normalized_name="graywolfpress")
        session = self._session(200, {"extract": "An independent publisher.", "title": "Graywolf Press"})

        self.assertEqual(research_and_update_publisher(pub, session), "retry")
        pub.refresh_from_db()
        self.assertIsNone(pub.mainstream_last_checked)

    @patch("core.services.publisher_service._llm")
    def test_wikipedia_outage_is_retryable(self, mock_llm):
        mock_llm.is_configured.return_value = True
        findings = research_publisher_identity("Graywolf Press", self._session(503))
        self.assertTrue(findings["retryable"])

    @patch("core.services.publisher_service._llm")
    def test_wikipedia_rate_limit_is_retryable(self, mock_llm):
        mock_llm.is_configured.return_value = True
        findings = research_publisher_identity("Graywolf Press", self._session(429))
        self.assertTrue(findings["retryable"])

    @patch("core.services.publisher_service._llm")
    def test_invalid_wikipedia_title_is_a_real_answer(self, mock_llm):
        # Wikipedia rejects titles with brackets etc. with a 400; retrying would loop forever.
        mock_llm.is_configured.return_value = True
        findings = research_publisher_identity("Printed [by William Jaggard] for N. Butter", self._session(400))
        self.assertFalse(findings["retryable"])

    @patch("core.services.publisher_service._llm")
    def test_slash_in_name_is_encoded(self, mock_llm):
        mock_llm.is_configured.return_value = True
        session = self._session(404)
        research_publisher_identity("Poisoned Pen Press / Sourcebooks", session)
        for call in session.get.call_args_list:
            self.assertNotIn(" / ", call.args[0])
            self.assertIn("%2F", call.args[0])
        self.assertEqual(session.get.call_count, 3)

    @patch("core.services.publisher_service._llm")
    def test_missing_wikipedia_page_is_a_real_answer(self, mock_llm):
        from core.services.publisher_service import research_and_update_publisher

        mock_llm.is_configured.return_value = True
        pub = Publisher.objects.create(name="Tiny Press", normalized_name="tinypress")

        self.assertEqual(research_and_update_publisher(pub, self._session(404)), "no_page")
        pub.refresh_from_db()
        self.assertIsNotNone(pub.mainstream_last_checked)
        self.assertFalse(pub.is_mainstream)
        mock_llm.generate_json.assert_not_called()
