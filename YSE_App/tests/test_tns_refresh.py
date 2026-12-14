"""Transient detail refresh. All users, names, addresses and data here are synthetic."""

from unittest import mock

from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.test import Client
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
