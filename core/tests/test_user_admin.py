"""The admin user list shows when accounts were created, newest first."""

from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone


class UserAdminListTests(TestCase):
    def setUp(self):
        now = timezone.now()
        self.admin = User.objects.create_superuser(username="boss", password="pw")
        self.newest = User.objects.create_user(username="newest", password="pw")
        self.oldest = User.objects.create_user(username="oldest", password="pw")
        # Join dates deliberately disagree with id order.
        for user, days in ((self.admin, 5), (self.newest, 1), (self.oldest, 9)):
            User.objects.filter(pk=user.pk).update(date_joined=now - timedelta(days=days))
        self.client.force_login(self.admin)

    def _listed(self, **params):
        response = self.client.get(reverse("admin:auth_user_changelist"), params)
        self.assertEqual(response.status_code, 200)
        return response, [user.username for user in response.context["cl"].result_list]

    def test_newest_first_by_default(self):
        response, usernames = self._listed()
        self.assertEqual(usernames, ["newest", "boss", "oldest"])
        self.assertContains(response, "column-date_joined")

    def test_sortable_by_id_and_join_date(self):
        columns = self._listed()[0].context["cl"].list_display
        by_id, by_joined = columns.index("id"), columns.index("date_joined")
        self.assertEqual(self._listed(o=f"-{by_id}")[1], ["oldest", "newest", "boss"])
        self.assertEqual(self._listed(o=str(by_joined))[1], ["oldest", "boss", "newest"])
