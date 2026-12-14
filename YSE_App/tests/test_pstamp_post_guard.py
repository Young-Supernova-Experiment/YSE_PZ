"""pstamp POSTs never silently follow a redirect (#422)."""

from io import BytesIO
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

import requests
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from YSE_App.data_ingest import YSE_Forced_Phot as forced
from YSE_App.util import skycells
from YSE_App.data_ingest.YSE_Forced_Phot import _pstamp_post


def _response(status, location=None):
    r = requests.Response()
    r.status_code = status
    if location:
        r.headers["Location"] = location
    return r


class PstampPostGuardTests(SimpleTestCase):
    def test_redirect_raises_instead_of_turning_into_a_get(self):
        session = mock.Mock()
        session.post.return_value = _response(301, "https://pstamp.example/upload.php")
        with self.assertRaisesRegex(RuntimeError, "redirected to https://pstamp.example/upload.php"):
            _pstamp_post(session, "http://pstamp.example/upload.php", files={"filename": b"x"})
        _, kwargs = session.post.call_args
        self.assertIs(kwargs["allow_redirects"], False)
        self.assertEqual(kwargs["files"], {"filename": b"x"})

    def test_ok_and_auth_challenge_pass_through(self):
        for status in (200, 401):
            session = mock.Mock()
            session.post.return_value = _response(status)
            self.assertEqual(_pstamp_post(session, "https://pstamp.example/status.php").status_code, status)


@override_settings(PSTAMP_HTTPS_BASE="https://service.example.com/pstamp/")
class PstampAddressTests(SimpleTestCase):
    """All users, names, addresses and data here are synthetic."""

    def setUp(self):
        self.job = forced.ForcedPhot()
        self.job.options = SimpleNamespace(ifauser="synthetic", ifapass="test", STATIC="/static/")

    @mock.patch.object(forced, "ingest_session")
    def test_submit_and_poll(self, session):
        post = session.return_value.post
        post.return_value = _response(200)
        self.job.submit_to_ipp(BytesIO(b"synthetic"))
        url = "https://service.example.com/pstamp/upload.php"
        self.assertEqual(post.call_args_list, [
            mock.call(url, allow_redirects=False),
            mock.call(url, allow_redirects=False, files={"filename": b"synthetic"}),
        ])
        post.return_value._content = b"<pre> name|Completion Time (UTC)|Total Jobs|Successful Jobs\n job|today|1|1\n</pre>"
        self.assertEqual(self.job.get_status("job"), (True, True))
        post.assert_called_with("https://service.example.com/pstamp/status.php", allow_redirects=False)

    @mock.patch.object(skycells.requests, "Session")
    def test_skycell(self, session):
        page = _response(200)
        page._content = b"<tr><td>RINGS.V3</td><td>skycell.1</td><td>2</td><td>3</td></tr>"
        post = session.return_value.post
        post.return_value = page
        self.assertEqual(skycells.getskycell(1, 2), ("1", "2", "3"))
        self.assertEqual(post.call_count, 2)
        for args, kwargs in post.call_args_list:
            self.assertEqual(args[0], "https://service.example.com/pstamp/findskycell.php")
            self.assertFalse(kwargs["allow_redirects"])

    @override_settings(PSTAMP_HTTPS_BASE="http://service.example.com/pstamp")
    @mock.patch.object(forced, "ingest_session")
    def test_reject_insecure_service_before_sending(self, session):
        with self.assertRaises(ImproperlyConfigured):
            self.job.submit_to_ipp(BytesIO(b"test"))
        session.return_value.post.assert_not_called()

    @mock.patch.object(forced, "ingest_http")
    def test_result_paths_and_missing_files(self, http):
        http.get.return_value.status_code = 404
        with self.assertRaisesRegex(RuntimeError, "results page"):
            self.job.get_phot(["job"], ["synthetic"], [1.0], [2.0], {})
        with self.assertRaisesRegex(RuntimeError, "results page"):
            self.job.get_stamps("job", [])
        self.assertEqual([urlsplit(c.kwargs["url"]).path for c in http.get.call_args_list],
                         ["/ds/pstampresults/job/", "/ds/yse-pstamp-results/job/results.mdc"])
        for call in http.get.call_args_list:
            self.assertEqual(urlsplit(call.kwargs["url"]).port, 22296)

    @mock.patch.object(forced, "ingest_session")
    @mock.patch.object(forced, "ingest_http")
    @mock.patch.object(forced.os.path, "exists", return_value=True)
    def test_stamp_download_uses_anonymous_client(self, exists, http, session):
        url = "http://results.example.com/image.fits"
        http.get.return_value.raise_for_status.side_effect = requests.HTTPError()
        with self.assertRaises(requests.HTTPError):
            self.job.get_images({"test": {"warp_image_link": [url], "warp_image_mjd": [60000]}})
        http.get.assert_called_once_with(url, stream=True)
        session.assert_not_called()
