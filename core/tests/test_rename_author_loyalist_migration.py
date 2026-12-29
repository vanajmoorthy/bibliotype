from datetime import timedelta
from importlib import import_module

from django.apps import apps
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from core.models import AnonymizedReadingProfile, AnonymousUserSession

migration = import_module("core.migrations.0038_rename_author_loyalist")


def _dna(name, top_name=None):
    return {
        "reader_type": name,
        "top_reader_types": [{"type": top_name or name, "score": 97}, {"type": "Series Slayer", "score": 71}],
        "reader_type_scores": {top_name or name: 97, "Series Slayer": 71},
        "reading_vibe": "untouched",
    }


class RenameAuthorLoyalistMigrationTests(TestCase):
    def setUp(self):
        self.winner = User.objects.create_user("winner", "winner@example.com", "pw").userprofile
        self.runner_up = User.objects.create_user("runner", "runner@example.com", "pw").userprofile
        self.no_dna = User.objects.create_user("empty", "empty@example.com", "pw").userprofile
        self._store(self.winner, _dna("Author Loyalist"))
        self._store(self.runner_up, _dna("Tome Tussler", top_name="Author Loyalist"))
        self.session = AnonymousUserSession.objects.create(
            session_key="abc", dna_data=_dna("Author Loyalist"), expires_at=timezone.now() + timedelta(days=7)
        )
        self.anonymized = AnonymizedReadingProfile.objects.create(total_books_read=50, reader_type="Author Loyalist")

    def _store(self, profile, dna):
        profile.dna_data = dna
        profile.reader_type = dna["reader_type"]
        profile.save()

    def _refresh(self):
        for row in (self.winner, self.runner_up, self.no_dna, self.session, self.anonymized):
            row.refresh_from_db()

    def test_renames_every_stored_copy(self):
        migration.forwards(apps, None)
        self._refresh()

        self.assertEqual(self.winner.reader_type, "Author Acolyte")
        self.assertEqual(self.winner.dna_data, _dna("Author Acolyte"))
        self.assertEqual(self.session.dna_data, _dna("Author Acolyte"))
        self.assertEqual(self.anonymized.reader_type, "Author Acolyte")

    def test_renames_runner_up_trait_without_changing_the_winner(self):
        migration.forwards(apps, None)
        self._refresh()

        self.assertEqual(self.runner_up.reader_type, "Tome Tussler")
        self.assertEqual(self.runner_up.dna_data, _dna("Tome Tussler", top_name="Author Acolyte"))
        self.assertIsNone(self.no_dna.dna_data)

    def test_backwards_restores_the_old_name(self):
        migration.forwards(apps, None)
        migration.backwards(apps, None)
        self._refresh()

        self.assertEqual(self.winner.dna_data, _dna("Author Loyalist"))
        self.assertEqual(self.session.dna_data, _dna("Author Loyalist"))
        self.assertEqual(self.anonymized.reader_type, "Author Loyalist")
