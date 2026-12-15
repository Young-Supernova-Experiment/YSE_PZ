"""All users, spectra, archives and targets are synthetic. No network."""
import io
import tempfile
import zipfile
from unittest.mock import patch

from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from YSE_App.data_ingest.WISeREP import CheckWISeREP
from YSE_App.models import TransientSpectrum
from YSE_App.services import wiserep as w
from YSE_App.tests.fixtures_minimal import create_test_user, create_instrument_stack, create_minimal_transient


class WiserepTests(TestCase):
    def setUp(self):
        self.user = create_test_user("wrsynthetic", is_superuser=True)
        self.inst = create_instrument_stack(self.user)[1]
        self.target = create_minimal_transient(self.user, name="2026wrs")

    def archive(self, number="111", public="yes", flux="1e-15"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("metadata.tsv", "Spec. ID\tName/s\tObs-date (UT)\tInstrument\tSpectrum ascii File\tPublic\n"
                       + number + "\tSN 2026wrs\t2026-01-01 02:03:04\t" + self.inst.name + "\ts.dat\t" + public + "\n")
            z.writestr("s.dat", "5000 " + flux + "\n5002 2e-15\n")
        return buf.getvalue()

    def test_preview_duplicate_revision_and_access(self):
        self.assertEqual(w.process(self.archive())["would_add"], 1)
        self.assertEqual(w.process(self.archive(public="no"), self.user)["excluded"], 1)
        self.assertFalse(TransientSpectrum.objects.filter(transient=self.target).exists())
        self.assertEqual(w.process(self.archive(), self.user)["added"], 1)
        self.assertEqual(w.process(self.archive(), self.user)["known"], 1)
        self.assertEqual(w.process(self.archive(flux="2e-15"), self.user)["review"], 1)
        spec = TransientSpectrum.objects.get(transient=self.target)
        spec.reference = "TNS synthetic"
        spec.save()
        spec.groups.clear()
        self.assertEqual(w.process(self.archive(number="112"), self.user)["duplicate"], 1)
        self.assertFalse(spec.groups.exists())

    @override_settings(WISEREP_CRON_ENABLED=False)
    def test_disabled_and_bad_exports(self):
        self.assertEqual(CheckWISeREP().do(), "disabled")
        with self.assertRaises(CommandError):
            w.process(b"html")

    def test_retry_and_denial(self):
        with patch.object(w.requests, "get") as get:
            response = get.return_value.__enter__.return_value
            response.status_code = 429
            response.headers = {"Retry-After": "7200"}
            state = {}
            for _ in range(2):
                with self.assertRaises(CommandError):
                    w.download(0, state, lambda: None)
            get.assert_called_once()
            self.assertGreater(state["next_request"], w.time.time() + 7000)
            state.clear()
            response.status_code = 403
            with self.assertRaises(CommandError):
                w.download(0, state, lambda: None)
            self.assertTrue(state["denied"])

    def test_checkpoint_and_cache(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(WISEREP_STATE_DIR=directory), \
                patch.object(w, "download", return_value=self.archive()) as fetch:
            w.run()
            w.run()
            fetch.assert_called_once()
            w.run(scheduled=True)
            with w.locked_state() as (_, state, save):
                self.assertEqual(state["cursor"], 0)
                self.assertIn("last_success", state)
            fetch.side_effect = CommandError("timeout")
            with self.assertRaises(CommandError):
                w.run(scheduled=True)
            with w.locked_state() as (_, again, save):
                self.assertEqual(again, state)

    @override_settings(WISEREP_CREDENTIAL_NAME="synthetic-download")
    def test_authenticated_download_needs_release_status_and_authority(self):
        with patch.object(w, "service_user", return_value=self.user), \
                patch.object(w.EncryptedCredential.objects, "filter") as lookup:
            credential = lookup.return_value.first.return_value
            credential.usable_by.return_value = False
            with self.assertRaises(CommandError):
                w.request_parameters(0)
            credential.get_secret.assert_not_called()
            credential.usable_by.return_value = True
            credential.get_secret.return_value = {"personal_api_key": "synthetic"}
            self.assertIn("personal_api_key", w.request_parameters(0))
        with self.assertRaises(CommandError):
            w.process(self.archive(public=""), self.user, require_release=True)
        self.assertFalse(TransientSpectrum.objects.filter(transient=self.target).exists())
