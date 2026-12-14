"""Transient detail refresh. All users, names, addresses and data here are synthetic."""

from unittest import mock

from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.test import Client, SimpleTestCase
from django.urls import reverse

from YSE_App.services import tns_resync
from YSE_App.sharing import tns
from YSE_App.tests.fixtures_minimal import create_test_user
from YSE_App.tests.test_tns_resync import FakeTNS, SPEC_TEXT, SPEC_URL, TnsResyncTestBase


class DetailRefreshTests(TnsResyncTestBase):
    def setUp(self):
        self.editor = create_test_user("detail_editor")
        self.client.force_login(self.editor)
        self.url = reverse("refresh_tns", args=[self.transient.pk])
        self.detail = reverse("transient_detail", args=[self.transient.slug])

    def submit(self):
        response = self.client.post(self.url)
        self.assertRedirects(response, self.detail, fetch_redirect_response=False)
        return " ".join(str(message) for message in get_messages(response.wsgi_request))

    @mock.patch.object(tns_resync, "default_client")
    def test_button_imports_new_data_only(self, client):
        page = self.client.get(self.detail)
        self.assertContains(page, "Refresh from TNS")
        self.assertContains(page, 'action="%s"' % self.url)
        client.assert_not_called()
        client.return_value = FakeTNS({"2026rsa": self._second_reply()}, files={SPEC_URL: SPEC_TEXT})
        self.assertIn("classification updated", self.submit())
        self.transient.refresh_from_db()
        self.assertEqual(self.transient.TNS_spec_class, "SN Ia")
        self.assertEqual(self._counts(), (2, 1))
        self.assertIn("up to date", self.submit())
        self.assertEqual(self._counts(), (2, 1))
        self.assertEqual(sum(call[0] == "file" for call in client.return_value.calls), 1)

    @mock.patch.object(tns_resync, "refresh_from_detail")
    def test_access_and_csrf(self, refresh):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.editor)
        self.assertEqual(browser.post(self.url).status_code, 403)
        viewer = create_test_user("detail_reader", is_staff=False)
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(self.detail), "Refresh from TNS")
        self.assertEqual(self.client.post(self.url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(self.url).status_code, 302)
        refresh.assert_not_called()
        viewer.user_permissions.add(Permission.objects.get(
            content_type__app_label="YSE_App", codename="change_transient"))
        self.client.force_login(viewer)
        refresh.return_value = None
        self.assertIn("already running", self.submit())
        refresh.assert_called_once_with(self.transient)

    @mock.patch.object(tns_resync, "resync_object")
    def test_errors_and_retries(self, resync):
        resync.side_effect = [
            tns.TNSRateLimited("test"),
            tns_resync.ResyncError("private details"),
            tns_resync.ResyncResult("2026rsa", action="not_found"),
            tns_resync.ResyncResult("2026rsa", action="error", error="no TNS designation"),
            tns_resync.ResyncResult("2026rsa", spectra_failed=1),
        ]
        self.assertIn("rate limiting", self.submit())
        self.assertNotIn("private details", self.submit())
        self.assertIn("could not find", self.submit())
        self.assertIn("no TNS designation", self.submit())
        self.assertIn("could not be imported", self.submit())
        resync.assert_called_with(self.transient, dry_run=False, spectra=True, import_missing=False)

    @mock.patch.object(tns_resync, "_legacy_proc", side_effect=PermissionError("cron unavailable"))
    @mock.patch.object(tns_resync, "default_client")
    def test_existing_object_import_does_not_initialize_cron(self, client, legacy):
        client.return_value = FakeTNS({"2026rsa": self._second_reply()}, files={SPEC_URL: SPEC_TEXT})
        self.assertIn("classification updated", self.submit())
        self.assertEqual(self._counts(), (2, 1))
        legacy.assert_not_called()

    @mock.patch.object(tns_resync, "resync_object", side_effect=PermissionError("private detail"))
    def test_permission_failure_logs_operations_only(self, resync):
        with self.assertLogs("YSE_App.tns_refresh_views", level="ERROR") as logs:
            message = self.submit()
        self.assertIn("server could not access", message)
        self.assertIn("PermissionError", logs.output[0])
        self.assertIn("tns_resync.refresh_from_detail", logs.output[0])
        self.assertNotIn("private detail", message + logs.output[0])


class SecureRefreshTests(SimpleTestCase):
    def setUp(self):
        self.tns = tns.TNSClient("https://tns.example.com/api", "test", "1", "synthetic")

    @mock.patch("YSE_App.sharing.tns.requests.post")
    def test_no_plaintext_api_or_download(self, post):
        with self.assertRaises(tns.TNSError):
            tns.TNSClient("http://tns.example.com/api", "test", "1", "synthetic").get_object("2026rsa")
        with self.assertRaises(tns.TNSError):
            self.tns.get_file_text("http://tns.example.com/file.txt")
        post.assert_not_called()

    @mock.patch("YSE_App.sharing.tns.requests.post")
    def test_upgrade_legacy_file_and_reject_redirects(self, post):
        post.return_value.status_code = 200
        post.return_value.text = "synthetic data"
        self.assertEqual(self.tns.get_file_text("http://www.wis-tns.org/file.txt"), "synthetic data")
        self.assertEqual(post.call_args.args[0], "https://www.wis-tns.org/file.txt")
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        post.return_value.status_code = 307
        with self.assertRaises(tns.TNSError):
            self.tns.get_file_text("https://tns.example.com/file.txt")
        with self.assertRaises(tns.TNSError):
            self.tns.get_object("2026rsa")
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
