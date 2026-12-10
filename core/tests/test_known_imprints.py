"""Well-known Big 5 imprints are classified mainstream without Wikipedia or the LLM."""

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
