"""Pan-STARRS postage stamp service addresses and authenticated requests."""

from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


# The data store is separate from the authenticated submission service.
RESULTS_BASE = 'http://128.171.123.254:22296/ds'


def service_url(script):
    base = settings.PSTAMP_HTTPS_BASE.rstrip('/')
    parsed = urlsplit(base)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment):
        raise ImproperlyConfigured('PSTAMP_HTTPS_BASE must be an HTTPS service base URL.')
    return base + '/' + script


def post(session, url, **kwargs):
    """Reject redirects so a POST cannot silently become a GET (#422)."""
    page = session.post(url, allow_redirects=False, **kwargs)
    if page.is_redirect or page.is_permanent_redirect:
        raise RuntimeError(
            'pstamp POST to %s was redirected to %s; nothing was sent. '
            'Use the https:// URL.' % (url, page.headers.get('Location')))
    return page
