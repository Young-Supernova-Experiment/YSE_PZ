"""Pan-STARRS postage stamp service addresses and authenticated requests."""

from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def _https_base(name):
    base = getattr(settings, name).strip().rstrip('/')
    parsed = urlsplit(base)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment):
        raise ImproperlyConfigured('%s must be an HTTPS base URL.' % name)
    return base


def service_url(script):
    return _https_base('PSTAMP_HTTPS_BASE') + '/' + script


def _results_base():
    # The existing anonymous store has no TLS listener. Never fall back to
    # it after an operator selects the HTTPS store, even on configuration errors.
    if settings.PSTAMP_RESULTS_BASE is None:
        return 'http://128.171.123.254:22296/ds'
    return _https_base('PSTAMP_RESULTS_BASE')


def results_url(collection):
    return _results_base() + '/' + collection


def download(url, *, stream=False):
    """Use the anonymous results service without following redirects (#1077)."""
    from YSE_App.common.ingest_http import http

    if not url.startswith(_results_base() + '/'):
        raise ImproperlyConfigured('Expected a URL under the configured Pan-STARRS results base.')
    response = http.get(url=url, stream=stream, allow_redirects=False)
    if 300 <= response.status_code < 400:
        response.close()
        raise RuntimeError('Pan-STARRS redirected a download. Check PSTAMP_RESULTS_BASE.')
    if stream:
        response.raise_for_status()
    return response


def post(session, url, **kwargs):
    """Reject redirects so a POST cannot silently become a GET (#422)."""
    page = session.post(url, allow_redirects=False, **kwargs)
    if page.is_redirect or page.is_permanent_redirect:
        raise RuntimeError(
            'pstamp POST to %s was redirected to %s; nothing was sent. '
            'Use the https:// URL.' % (url, page.headers.get('Location')))
    return page
