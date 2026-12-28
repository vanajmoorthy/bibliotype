import json
import re
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from core.analytics import posthog_client
from core.services.anonymization_service import _key_hash

BROWSER_ID = "01a26704-476a-7e61-a25b-29e699f49500"
VALID_CSV = b"Title,Author,Exclusive Shelf\nA Book,An Author,read\n"
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "attribution"}}


def _csv(content=VALID_CSV, name="library.csv"):
    return SimpleUploadedFile(name, content, content_type="text/csv")


@override_settings(CACHES=LOCMEM)
@patch("core.analytics.posthog_client._initialize_posthog")
@patch("core.analytics.posthog_client.posthog")
class UploadAttributionTests(TestCase):
    def setUp(self):
        task = patch("core.views.upload.generate_reading_dna_task.delay", return_value=MagicMock(id=str(uuid4())))
        self.delay = task.start()
        self.addCleanup(task.stop)

    def _upload(self, posthog_id=BROWSER_ID, file=None):
        cache.clear()  # resets the 5-per-10-minutes upload limit
        data = {"csv_file": file or _csv()}
        if posthog_id is not None:
            data["posthog_id"] = posthog_id
        return self.client.post(reverse("core:upload"), data)

    def _events(self, mock_posthog, name):
        return [c.kwargs for c in mock_posthog.capture.call_args_list if c.kwargs["event"] == name]

    def test_anonymous_upload_and_its_task_share_the_browser_id(self, mock_posthog, _init):
        self._upload()

        self.assertEqual(self._events(mock_posthog, "file_upload_started")[0]["distinct_id"], BROWSER_ID)
        # The task only knows the session key.
        session_key = self.delay.call_args.args[2]
        self.assertEqual(posthog_client.session_distinct_id(session_key), BROWSER_ID)

    def test_without_a_browser_id_the_session_hash_is_used(self, _posthog, _init):
        self._upload(posthog_id=None)

        session_key = self.delay.call_args.args[2]
        self.assertEqual(posthog_client.session_distinct_id(session_key), _key_hash(session_key))

    def test_non_uuid_ids_are_ignored(self, mock_posthog, _init):
        """A visitor must not be able to file events under a user ID or "system"."""
        for forged in ("7", "system", "", BROWSER_ID + "\n", "x" * 500):
            with self.subTest(forged=forged[:40]):
                mock_posthog.capture.reset_mock()
                self._upload(posthog_id=forged)
                self.assertNotEqual(
                    self._events(mock_posthog, "file_upload_started")[0]["distinct_id"], forged or BROWSER_ID
                )

    def test_logged_in_uploads_keep_the_user_id(self, mock_posthog, _init):
        user = User.objects.create_user(username="reader", email="reader@example.com", password="pw-123456!")
        self.client.force_login(user)
        self._upload()

        self.assertEqual(self._events(mock_posthog, "file_upload_started")[0]["distinct_id"], str(user.id))

    def test_rejected_uploads_say_why(self, mock_posthog, _init):
        cases = {
            "not_csv": _csv(name="library.pdf"),
            "unparseable": _csv(b""),
            "missing_columns": _csv(b"Foo,Bar\n1,2\n"),
            "too_many_columns": _csv(",".join(f"c{i}" for i in range(101)).encode() + b"\n"),
            "not_utf8": _csv("Title,Author\ncafé,x\n".encode("utf-16")),
        }
        for reason, file in cases.items():
            with self.subTest(reason=reason):
                mock_posthog.capture.reset_mock()
                self._upload(file=file)
                events = self._events(mock_posthog, "upload_rejected")
                self.assertEqual([e["properties"]["reason"] for e in events], [reason])
                self.assertEqual(events[0]["distinct_id"], BROWSER_ID)
        self.delay.assert_not_called()

    def test_first_upload_without_a_browser_id_uses_the_session_hash(self, mock_posthog, _init):
        self._upload(posthog_id=None)
        [event] = self._events(mock_posthog, "file_upload_started")
        self.assertEqual(event["distinct_id"], _key_hash(self.client.session.session_key))

    def test_accepted_uploads_are_not_reported_as_rejected(self, mock_posthog, _init):
        self._upload()
        self.assertEqual(self._events(mock_posthog, "upload_rejected"), [])


class BulkRunTests(SimpleTestCase):
    def test_only_processes_that_serve_users_are_not_bulk(self):
        cases = [
            (["/app/.venv/bin/gunicorn", "bibliotype.wsgi:application"], False),
            (["/app/.venv/bin/celery", "-A", "bibliotype", "worker"], False),
            (["/x/site-packages/celery/__main__.py", "-A", "bibliotype"], False),
            (["manage.py", "runserver"], False),
            (["manage.py", "regenerate_dna"], True),
            (["manage.py", "shell"], True),
            (["manage.py"], True),
            (["-c"], True),
            ([""], True),
            (["/app/scripts/one_off.py"], True),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv), patch("sys.argv", argv):
                self.assertIs(posthog_client.is_bulk_run(), expected)

    def test_events_carry_the_tag(self):
        with (
            patch("core.analytics.posthog_client._initialize_posthog"),
            patch("core.analytics.posthog_client.posthog") as mock_posthog,
            patch("sys.argv", ["manage.py", "regenerate_dna"]),
        ):
            posthog_client.capture_event("system", "x")
        self.assertIs(mock_posthog.capture.call_args.kwargs["properties"]["is_bulk"], True)

    def test_publishing_from_a_bulk_run_tags_the_message(self):
        from bibliotype.celery import _tag_bulk_task

        bulk, interactive = {}, {}
        with patch("sys.argv", ["manage.py", "regenerate_recommendations"]):
            _tag_bulk_task(headers=bulk)
        with patch("sys.argv", ["/bin/gunicorn"]):
            _tag_bulk_task(headers=interactive)
        self.assertEqual((bulk, interactive), ({"is_bulk": True}, {}))

    def test_worker_is_bulk_only_while_running_a_tagged_task(self):
        from bibliotype.celery import _enter_bulk_task, _leave_bulk_task

        with patch("sys.argv", ["/bin/celery"]):
            _enter_bulk_task(task=SimpleNamespace(request=SimpleNamespace(is_bulk=True)))
            self.assertIs(posthog_client.is_bulk_run(), True)
            _leave_bulk_task()
            self.assertIs(posthog_client.is_bulk_run(), False)
            _enter_bulk_task(task=SimpleNamespace(request=SimpleNamespace()))
            self.assertIs(posthog_client.is_bulk_run(), False)

    def test_commands_run_from_the_admin_are_bulk(self):
        from core.tasks import run_management_command_task

        seen = []
        with (
            patch("sys.argv", ["/bin/celery"]),
            patch(
                "django.core.management.call_command",
                side_effect=lambda *a, **k: seen.append(posthog_client.is_bulk_run()),
            ),
        ):
            run_management_command_task("analyze_genres")
            self.assertEqual((seen, posthog_client.is_bulk_run()), ([True], False))

    def test_threads_of_a_bulk_task_are_bulk(self):
        from bibliotype.celery import _enter_bulk_task, _leave_bulk_task

        with patch("sys.argv", ["/bin/celery"]), ThreadPoolExecutor(1) as pool:
            _enter_bulk_task(task=SimpleNamespace(request=SimpleNamespace(is_bulk=True)))
            try:
                self.assertIs(pool.submit(posthog_client.is_bulk_run).result(), True)
            finally:
                _leave_bulk_task()


class PublicProfileViewEventTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner", email="owner@example.com", password="pw-123456!")
        profile = self.owner.userprofile
        profile.is_public = True
        profile.dna_data = {"user_stats": {"total_books_read": 12}, "reader_type": "</script>Type"}
        profile.save()

    def _payload(self):
        response = self.client.get(reverse("core:public_profile", args=["owner"]))
        html = response.content.decode()
        return json.loads(re.search(r'<script id="profile-view-event"[^>]*>(.*?)</script>', html, re.S)[1])

    def test_view_is_described_for_the_browser_not_captured_by_the_server(self):
        with patch("core.analytics.posthog_client.posthog") as mock_posthog:
            payload = self._payload()
        mock_posthog.capture.assert_not_called()
        self.assertEqual(
            payload,
            {
                "profile_username": "owner",
                "profile_user_id": self.owner.id,
                "viewer_type": "anonymous",
                "profile_reader_type": "</script>Type",
                "profile_books_count": 12,
            },
        )

    def test_owner_views_are_labelled(self):
        self.client.force_login(self.owner)
        self.assertEqual(self._payload()["viewer_type"], "owner")
