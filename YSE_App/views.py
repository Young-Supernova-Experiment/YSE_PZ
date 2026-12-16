from django.db.models.query import EmptyQuerySet
from django.shortcuts import render, get_object_or_404
from django.http import HttpResponse, HttpResponseRedirect, Http404, JsonResponse, HttpResponseNotFound, HttpResponseForbidden, StreamingHttpResponse
from django.conf import settings as djangoSettings
from django.template import loader
from django.views import generic
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.urls import reverse, reverse_lazy
from django.db.models import Exists, OuterRef, Q
from YSE_App.common.quality_mask import legacy_good
from rest_framework.renderers import JSONRenderer
import requests
from django.template.defaulttags import register
from django.core.cache import cache
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.db.models.functions import Lower
from django.db import connection,connections
from django.shortcuts import redirect
from django.db.models import Count, Prefetch, Value, Max, Min
import zipfile
import numpy as np
from io import BytesIO
from YSE_App.yse_utils.yse_pa import yse_pa
from django.utils.decorators import method_decorator
import logging
import os

logger = logging.getLogger(__name__)
QUERY_CACHE_VERSION = os.environ.get('YSE_QUERY_CACHE_VERSION', '2')
# yse_home "Next Telescope Nights": classical nights within this many days (#397, #65).
# Default; settings.YSE_HOME_CLASSICAL_DAYS_AHEAD (settings.ini / env) overrides it.
YSE_HOME_CLASSICAL_DAYS_AHEAD = 30


def _yse_home_classical_days_ahead():
    from django.conf import settings as _settings

    return int(getattr(_settings, 'YSE_HOME_CLASSICAL_DAYS_AHEAD', YSE_HOME_CLASSICAL_DAYS_AHEAD))
# IERS downloads stay off (YSE_App/apps.py astropy_offline); never treat the bundled table as stale.
from astropy.utils.iers import conf
conf.auto_max_age = None

from .models import *
from .forms import *
from .common import utilities
from . import view_utils
import datetime
from datetime import timedelta
import pytz
from .serializers import *
from django.core import serializers
import os
from .data import PhotometryService, SpectraService, ObservingResourceService
import json
import dateutil.parser
from astroplan import moon_illumination
from astropy.time import Time
from .common.utilities import getRADecBox
from YSE_App.common.magnitude_format import format_magnitude_with_error
from YSE_App.common.status_display import status_label
from YSE_App.common.ui_preview import ui_preview_enabled
from YSE_App.common.db_time_cap import explorer_cap_ms, translate_query_timeout
from django.contrib.auth.models import AnonymousUser
from YSE_App.services.page_query_scope import PageQueryRefused, page_query_cache_suffix, page_query_sql
from YSE_App.services.explorer_scope import viewer_time_cap
from YSE_App.services.dashboard_queries import (
    dashboard_sql_is_supported,
    dashboard_sql_rejection_reason,
    explorer_query_cache_seconds,
)

from .table_utils import (
    TransientTable,
    YSETransientTable,
    YSEFullTransientTable,
    YSERisingTransientTable,
    NewTransientTable,
    ObsNightFollowupTable,
    FollowupTable,
    TransientFilter,
    FollowupFilter,
    YSEObsNightTable,
    ToOFollowupTable,
    annotate_dashboard_transient_fields,
    prefetch_followup_resources,
)
from .queries.yse_python_queries import *
from .services.night_astro import calendar_sun_times, twilight_times
from .queries import yse_python_queries
from django_tables2 import RequestConfig
from .basicauth import *
from YSE_App.services.visibility import filter_listed_transients
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_http_methods
from django.template import RequestContext
from YSE_App.login_required import login_exempt
from urllib.parse import unquote

from .common.utilities import date_to_mjd, mjd_to_date
from django.views.generic.list import ListView
from django.views.generic.base import TemplateView

# Create your views here.

def is_ajax(request):
    return request.META.get('HTTP_X_REQUESTED_WITH') == 'XMLHttpRequest'

def index(request):
    if request.user.is_authenticated:
        return HttpResponseRedirect(reverse_lazy('dashboard'))
    return render(request, 'YSE_App/index.html')

#def add_followup(request,obj):
#        return '<a href="%s">Add followup for %s</a>' % (obj.firm_url,obj.firm_url)

def _safe_next_url(request, next_page):
    """``next_page`` if it is a URL on this host (#503), else None."""
    from django.utils.http import url_has_allowed_host_and_scheme

    if next_page and url_has_allowed_host_and_scheme(
        url=next_page, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
    ):
        return next_page
    return None


# Create your views here.
@login_exempt
def auth_login(request):
    logout(request)
    next_page = _safe_next_url(request, request.POST.get('next'))

    user = None
    if request.POST:
        username = request.POST['username']
        password = request.POST['password']
        user = authenticate(request, username=username, password=password)

    if user is not None:
        login(request, user)
        
        # Redirect to the requested page; otherwise this stack's dashboard. The
        # dashboard is reversed so it keeps the URL prefix (/yse_test/, #634).
        from YSE_App.onboarding import safe_next
        return HttpResponseRedirect(safe_next(request, next_page))
        #render(request,'YSE_App/dashboard.html')
    else:
        from YSE_App.services.signup import signup_enabled
        return render(request, 'YSE_App/login.html', {'signup_enabled': signup_enabled()})

@login_exempt
@require_http_methods(['GET', 'POST'])
def auth_logout(request):
    """Log out on POST only (#504); a GET shows a confirmation form."""
    if request.method == 'POST':
        logout(request)
        return render(request, 'YSE_App/index.html')
    if request.user.is_authenticated:
        return render(request, 'YSE_App/logout_confirm.html')
    return render(request, 'YSE_App/index.html')

# (heading, status name); headings are the one status display map's labels (#831).
_DASHBOARD_STATUS_SECTIONS = tuple(
    (status_label(name), name)
    for name in ('New', 'FollowupRequested', 'Following', 'Interesting', 'Watch',
                 'FollowupFinished', 'NeedsTemplate')
)


DASHBOARD_PER_PAGE_CHOICES = (10, 25, 50, 100)
DASHBOARD_PER_PAGE_DEFAULT = 10
_DASHBOARD_PER_PAGE_SESSION_KEY = 'dashboard_per_page'


def dashboard_per_page(request):
    """Rows per page for dashboard section tables (#820).

    ``?dash_per_page=N`` (one of DASHBOARD_PER_PAGE_CHOICES) is remembered in the
    user's session; otherwise the remembered value, otherwise 10.
    """
    def _valid(value):
        try:
            value = int(value)
        except (TypeError, ValueError):
            return None
        return value if value in DASHBOARD_PER_PAGE_CHOICES else None

    requested = _valid(request.GET.get('dash_per_page'))
    session = getattr(request, 'session', None)
    if requested is not None:
        if session is not None:
            session[_DASHBOARD_PER_PAGE_SESSION_KEY] = requested
        return requested
    if session is not None:
        stored = _valid(session.get(_DASHBOARD_PER_PAGE_SESSION_KEY))
        if stored is not None:
            return stored
    return DASHBOARD_PER_PAGE_DEFAULT


def _main_dashboard_defer_enabled():
    """Load New synchronously; other status sections via AJAX (default on)."""
    return os.environ.get('YSE_MAIN_DASHBOARD_DEFER', '1') != '0'


def _dashboard_section_tuple(request, title, statusname, status_by_name):
    status = status_by_name.get(statusname)
    # Only the objects the user may see listed (#607).
    if status:
        transients = annotate_dashboard_transient_fields(
            filter_listed_transients(request.user, Transient.objects.filter(status=status)).order_by('-disc_date')
        )
    else:
        transients = annotate_dashboard_transient_fields(
            filter_listed_transients(request.user, Transient.objects.filter(status=None)).order_by('-disc_date')
        )
    transientfilter = TransientFilter(
        request.GET, request=request, queryset=transients, prefix=statusname.lower()
    )
    if statusname == 'New':
        table = NewTransientTable(transientfilter.qs, prefix=statusname.lower())
    else:
        table = TransientTable(transientfilter.qs, prefix=statusname.lower())
    RequestConfig(request, paginate={'per_page': dashboard_per_page(request)}).configure(table)
    return (table, title, statusname.lower(), transientfilter)


@login_required
def dashboard(request):
    from YSE_App import dashboard_preview

    if dashboard_preview.preview_enabled(request):
        # Tabbed layout for UI preview users (#859); everyone else gets the sections below.
        return dashboard_preview.dashboard(request, {
            'broker_stale_heartbeats': _broker_stale_heartbeats(),
            'dashboard_per_page': dashboard_per_page(request),
            'dashboard_per_page_choices': DASHBOARD_PER_PAGE_CHOICES,
        })
    status_names = [name for _, name in _DASHBOARD_STATUS_SECTIONS]
    status_by_name = {
        s.name: s
        for s in TransientStatus.objects.filter(name__in=status_names)
    }

    transient_categories = []
    defer = _main_dashboard_defer_enabled()
    for title, statusname in _DASHBOARD_STATUS_SECTIONS:
        if defer and statusname != 'New':
            # Table comes from /dashboard/section/<status>/ via AJAX; still
            # render the (query-free) filter form so the section keeps its
            # search box like the synchronous sections and production.
            deferred_filter = TransientFilter(
                request.GET, request=request,
                queryset=Transient.objects.none(),
                prefix=statusname.lower(),
            )
            transient_categories.append(
                (None, title, statusname.lower(), deferred_filter)
            )
            continue
        transient_categories.append(
            _dashboard_section_tuple(request, title, statusname, status_by_name)
        )

    if request.META['QUERY_STRING']:
        anchor = request.META['QUERY_STRING'].split('-')[0]
    else:
        anchor = ''
    context = {
        'transient_categories': transient_categories,
        'all_transient_statuses': TransientStatus.objects.order_by('name'),
        'anchor': anchor,
        'main_dashboard_defer': defer,
        'broker_stale_heartbeats': _broker_stale_heartbeats(),
        'dashboard_per_page': dashboard_per_page(request),
        'dashboard_per_page_choices': DASHBOARD_PER_PAGE_CHOICES,
    }

    return render(request, 'YSE_App/dashboard.html', context)


def _broker_stale_heartbeats():
    """Stream workers (#278) whose heartbeat is older than BROKER_STREAM_STALE_MINUTES; [] on any error."""
    try:
        from YSE_App.brokers.streams import stale_heartbeats

        return stale_heartbeats()
    except Exception:  # noqa: BLE001 - the dashboard must render even if the table is missing
        return []


@login_required
def dashboard_section(request, status_key):
    """AJAX fragment for one main-dashboard status bucket."""
    from YSE_App import dashboard_preview

    preview = dashboard_preview.preview_enabled(request)
    status_by_name = {
        s.name: s
        for s in TransientStatus.objects.filter(
            name__in=[name for _, name in _DASHBOARD_STATUS_SECTIONS]
        )
    }
    for title, statusname in _DASHBOARD_STATUS_SECTIONS:
        if statusname.lower() == status_key.lower() or statusname == status_key:
            if preview:
                return dashboard_preview.section(request, statusname, status_by_name)
            row = _dashboard_section_tuple(request, title, statusname, status_by_name)
            return render(
                request,
                'YSE_App/dashboard_section.html',
                {'transient_cat': row},
            )
    raise Http404(f"Unknown dashboard section: {status_key}")

def explorer_query_cache_key(query_id):
    return f'explorer_query_{QUERY_CACHE_VERSION}_{query_id}'


def run_explorer_query_cached(query, timeout=None, refresh=False, *, user):
    """
    Transient names selected by a saved Explorer query, cached per Query id.

    Shared by the personal dashboard, transient_summary, change_status_for_query
    and download_bulk_photometry so one run serves every page for ``timeout``
    seconds (default ``EXPLORER_QUERY_CACHE_SECONDS``). ``refresh=True`` runs
    the query even when a cached entry exists (the cache warmer).

    ``user`` is the viewer the result is for (required, #715): for a viewer who
    does not see all data the query is rewritten to their visible rows and its
    result is cached for them alone (#723, ``services.explorer_scope``);
    :class:`PageQueryRefused` when it cannot be, raised before any cache is
    read. ``user=None`` marks an internal caller (the cache warmer), which
    fills the unscoped entry.
    """
    # Rewritten to the viewer's visible rows (#723), before the cache is read.
    run_sql, viewer_cap_ms = page_query_sql(query.sql, user)
    if timeout is None:
        timeout = explorer_query_cache_seconds()
    cache_key = explorer_query_cache_key(query.id) + page_query_cache_suffix(user)
    names = None if refresh else cache.get(cache_key)
    if names is None:
        # The explorer connection is capped at EXPLORER_QUERY_MAX_EXECUTION_MS
        # when it is opened (YSE_App.common.db_time_cap, #233); a capped run
        # surfaces here as QueryTimeout naming the budget.
        conn = connections['explorer']
        cursor = conn.cursor()
        try:
            with translate_query_timeout(viewer_cap_ms or explorer_cap_ms()), viewer_time_cap(conn, viewer_cap_ms):
                cursor.execute(run_sql.replace('%', '%%'), ())
                names = [row[0] for row in cursor.fetchall()]
        finally:
            cursor.close()
        cache.set(cache_key, names, timeout=timeout)
    return names


def query_api_cache_seconds():
    """TTL of ``/query_api/`` results ([site_settings] QUERY_API_CACHE_SECONDS; 0 = no cache)."""
    try:
        return max(0, int(getattr(djangoSettings, 'QUERY_API_CACHE_SECONDS', 300)))
    except (TypeError, ValueError):
        return 300


def run_explorer_query_rows_cached(query, timeout=None, *, user):
    """
    ``(column_names, rows)`` of a saved Explorer query, cached per Query id and SQL.

    The ``/query_api/`` variant of :func:`run_explorer_query_cached`: the API
    returns every column, not just the names. Same explorer connection (and so
    the same ``EXPLORER_QUERY_MAX_EXECUTION_MS`` cap) and the same
    ``QueryTimeout`` on a capped run. The key includes a hash of the SQL, so an
    edited query is never served from the old text's entry. ``timeout`` defaults
    to :func:`query_api_cache_seconds`; 0 runs the query every time. ``user`` is
    the viewer the rows are for (required; see :func:`run_explorer_query_cached`).
    """
    import hashlib

    run_sql, viewer_cap_ms = page_query_sql(query.sql, user)  # #723, before the cache is read

    if timeout is None:
        timeout = query_api_cache_seconds()
    digest = hashlib.sha1(query.sql.encode('utf-8')).hexdigest()[:16]
    cache_key = f'explorer_query_rows_{QUERY_CACHE_VERSION}_{query.id}_{digest}' + page_query_cache_suffix(user)
    cached = cache.get(cache_key) if timeout else None
    if cached is not None:
        return cached
    conn = connections['explorer']
    cursor = conn.cursor()
    try:
        with translate_query_timeout(viewer_cap_ms or explorer_cap_ms()), viewer_time_cap(conn, viewer_cap_ms):
            cursor.execute(run_sql.replace('%', '%%'), ())
            field_names = [c[0] for c in cursor.description]
            rows = [tuple(row) for row in cursor.fetchall()]
    finally:
        cursor.close()
    result = (field_names, rows)
    if timeout:
        cache.set(cache_key, result, timeout=timeout)
    return result


def _personal_dashboard_defer_enabled():
    """Progressive first paint: shell HTML then per-section fragments (default on)."""
    return os.environ.get('YSE_PERSONAL_DASHBOARD_DEFER', '1') != '0'


def _pd_download_url(q):
    """Bulk-photometry download link of a dashboard panel: by query id (any title works, #810)."""
    if q.query_id:
        return reverse('download_bulk_photometry_by_id', args=[q.query_id])
    if q.python_query:
        return reverse('download_bulk_photometry', args=[q.python_query])
    return ''


def _personaldashboard_failed_row(q, title):
    return (Transient.objects.none(), title, '', None, q.id, 0, '')


def _personaldashboard_row_failed(row):
    """True for a :func:`_personaldashboard_failed_row` (no table was built).

    Its empty queryset is not a Table, so the section must say the query failed
    instead of handing it to ``render_table``, which drew a header-only table.
    """
    from django_tables2 import Table

    return row is not None and not isinstance(row[0], Table)


def _personaldashboard_sql_query_prefix(query_title):
    """django-tables2 uses prefix + page_field; trailing '-' yields {title}-page params."""
    return query_title.replace(' ', '') + '-'


def _personaldashboard_request_get(request, prefix):
    """Normalize legacy {Title}page=N query params to {Title}-page=N."""
    qd = request.GET.copy()
    bare_prefix = prefix.rstrip('-')
    for suffix in ('page', 'sort', 'per_page'):
        legacy_key = f'{bare_prefix}{suffix}'
        modern_key = f'{prefix}{suffix}'
        if legacy_key in qd and modern_key not in qd:
            qd[modern_key] = qd[legacy_key]
    return qd


def _personaldashboard_configure_table(request, prefix, queryset):
    """Build filter + paginated table for one personal-dashboard SQL section."""
    saved_get = request.GET
    request.GET = _personaldashboard_request_get(request, prefix)
    try:
        transient_filter = TransientFilter(request.GET, request=request, queryset=queryset, prefix=prefix)
        table = TransientTable(transient_filter.qs, prefix=prefix)
        RequestConfig(request, paginate={'per_page': dashboard_per_page(request)}).configure(table)
        return table, transient_filter
    finally:
        request.GET = saved_get


def _personaldashboard_visible_pks_by_name(user, names):
    """``{name: [pk, ...]}`` for the transients in ``names`` that ``user`` may see.

    One query for every SQL section of a dashboard (#455): the sections then
    filter ``pk__in`` on their own pks instead of repeating a multi-thousand
    ``name IN (...)`` list, and the visibility rule is applied here for both the
    deferred and the synchronous paths (#452).
    """
    by_name = {}
    if not names:
        return by_name
    visible = filter_listed_transients(  # the listing rule (#607)
        user, Transient.objects.filter(name__in=set(names))
    )
    for name, pk in visible.values_list('name', 'pk'):
        by_name.setdefault(name, []).append(pk)
    return by_name


def _personaldashboard_section_pks(pks_by_name, names):
    """Sorted pks of the visible transients among ``names``."""
    return sorted({pk for name in names for pk in pks_by_name.get(name, ())})


def _personaldashboard_section_count(pks_by_name, names):
    """The section count: visible rows only, the rows the table shows (#558)."""
    return len(_personaldashboard_section_pks(pks_by_name, names))


def _personaldashboard_section_queryset(pks_by_name, names):
    """Annotated, ordered dashboard rows for the visible transients among ``names``."""
    pks = _personaldashboard_section_pks(pks_by_name, names)
    return annotate_dashboard_transient_fields(
        # -pk breaks disc_date ties so LIMIT/OFFSET pages never overlap on MySQL
        Transient.objects.filter(pk__in=pks).order_by('-disc_date', '-pk')
    )


def _personaldashboard_python_query_transients(request, python_query):
    """Rows of a saved Python query that the user may see (same rule as SQL sections)."""
    return filter_listed_transients(
        request.user, yse_python_queries.run_python_query(python_query, request.user)
    )


def _personaldashboard_table_for_user_query(request, q):
    """Build one dashboard section tuple for a single UserQuery."""
    if q.query:
        try:
            if not dashboard_sql_is_supported(q.query.sql, request.user):
                return None
            cached_result = run_explorer_query_cached(q.query, user=request.user)
            if not cached_result:
                prefix = _personaldashboard_sql_query_prefix(q.query.title)
                empty_qs = annotate_dashboard_transient_fields(Transient.objects.none())
                table, transient_filter = _personaldashboard_configure_table(
                    request, prefix, empty_qs
                )
                return (table, q.query.title, prefix, transient_filter, q.id, 0, _pd_download_url(q))
            pks_by_name = _personaldashboard_visible_pks_by_name(request.user, cached_result)
            section_qs = _personaldashboard_section_queryset(pks_by_name, cached_result)
            prefix = _personaldashboard_sql_query_prefix(q.query.title)
            table, transient_filter = _personaldashboard_configure_table(
                request, prefix, section_qs
            )
            return (table, q.query.title, prefix, transient_filter, q.id,
                    _personaldashboard_section_count(pks_by_name, cached_result), _pd_download_url(q))
        except Exception as e:
            cache.delete(explorer_query_cache_key(q.query.id))
            logger.exception(f"Error processing query {q.id}: {e}")
            return _personaldashboard_failed_row(q, f"{q.query.title} [QUERY FAILED]")
    if q.python_query:
        try:
            transients = annotate_dashboard_transient_fields(
                _personaldashboard_python_query_transients(request, q.python_query)
            )
            transient_filter = TransientFilter(
                request.GET, request=request, queryset=transients, prefix=q.python_query
            )
            table = TransientTable(transient_filter.qs, prefix=q.python_query)
            RequestConfig(request, paginate={'per_page': dashboard_per_page(request)}).configure(table)
            return (
                table,
                q.python_query,
                q.python_query,
                transient_filter,
                q.id,
                transients.count(),
                _pd_download_url(q),
            )
        except Exception as e:
            logger.error(f"Error processing Python query {q.python_query}: {e}")
            return _personaldashboard_failed_row(q, f"{q.python_query} [PYTHON QUERY FAILED]")
    return None


def _personaldashboard_build_all_tables(request, queries):
    """Synchronous build of all sections (legacy / tests with defer disabled)."""
    tables = []
    all_transient_names = set()
    sql_dashboard_sections = []

    for q in queries:
        if q.query:
            try:
                if not dashboard_sql_is_supported(q.query.sql, request.user):
                    continue
                cached_result = run_explorer_query_cached(q.query, user=request.user)
                all_transient_names.update(cached_result)
                sql_dashboard_sections.append((q, cached_result))
            except Exception as e:
                cache.delete(explorer_query_cache_key(q.query.id))
                logger.error(f"Error processing query {q.id}: {e}")
                tables.append(_personaldashboard_failed_row(q, f"{q.query.title} [QUERY FAILED]"))
        elif q.python_query:
            row = _personaldashboard_table_for_user_query(request, q)
            if row:
                tables.append(row)

    pks_by_name = _personaldashboard_visible_pks_by_name(request.user, all_transient_names)

    for q, transient_names in sql_dashboard_sections:
        prefix = _personaldashboard_sql_query_prefix(q.query.title)
        section_qs = _personaldashboard_section_queryset(pks_by_name, transient_names)
        table, transient_filter = _personaldashboard_configure_table(
            request, prefix, section_qs
        )
        tables.append(
            (table, q.query.title, prefix, transient_filter, q.id,
             _personaldashboard_section_count(pks_by_name, transient_names), _pd_download_url(q))
        )
    return tables


def _personaldashboard_context(request, tables, *, personal_dashboard_defer=False):
    anchor = request.META.get('QUERY_STRING', '').split('-')[0] if request.META.get('QUERY_STRING') else ''
    return {
        'user': request.user,
        'transient_categories': tables,
        'all_transient_statuses': TransientStatus.objects.order_by('name'),
        'anchor': anchor,
        'add_dashboard_query_form': AddDashboardQueryForm(user=request.user),
        'dashboard_per_page': dashboard_per_page(request),
        'dashboard_per_page_choices': DASHBOARD_PER_PAGE_CHOICES,
        'add_followup_notice_form': AddFollowupNoticeForm(),
        'followup_notices': UserTelescopeToFollow.objects.filter(
            profile__user=request.user
        ).select_related('telescope', 'profile'),
        'personal_dashboard_defer': personal_dashboard_defer,
    }


@login_required
def personaldashboard(request):
    from YSE_App.perf.view_timing import enabled as timing_enabled, log_sections, section

    queries = list(UserQuery.objects.filter(user=request.user).select_related('query'))
    timing_sections = []

    if _personal_dashboard_defer_enabled():
        with section('list_queries', timing_sections):
            tables = []
            for q in queries:
                if q.query:
                    title = q.query.title
                elif q.python_query:
                    title = q.python_query
                else:
                    continue
                tables.append((None, title, '', None, q.id, 0, _pd_download_url(q)))
        if timing_enabled():
            log_sections('personaldashboard_shell', timing_sections)
        return render(
            request,
            'YSE_App/personaldashboard.html',
            _personaldashboard_context(request, tables, personal_dashboard_defer=True),
        )

    with section('build_tables', timing_sections):
        tables = _personaldashboard_build_all_tables(request, queries)
    if timing_enabled():
        log_sections('personaldashboard', timing_sections)
    return render(
        request,
        'YSE_App/personaldashboard.html',
        _personaldashboard_context(request, tables),
    )


@login_required
def personaldashboard_section(request, user_query_id):
    """AJAX fragment: one personal dashboard query section."""
    q = get_object_or_404(UserQuery, id=user_query_id, user=request.user)
    row = _personaldashboard_table_for_user_query(request, q)
    if row is None:
        # A saved query the dashboard cannot run (#258): say why instead of
        # answering 204, which jQuery treats as success with an empty body
        # and which left the section blank.
        if q.query:
            reason = dashboard_sql_rejection_reason(q.query.sql, request.user) or 'the query returned nothing'
        else:
            reason = 'no saved query or Python query is attached'
        return render(
            request,
            'YSE_App/personaldashboard_section.html',
            {'transient_cat': None, 'unsupported_reason': reason},
        )
    if _personaldashboard_row_failed(row):
        # The query raised (database unreachable, time cap, bad SQL); the
        # cause is in the server log. Say so rather than show an empty table.
        return render(
            request,
            'YSE_App/personaldashboard_section.html',
            {'transient_cat': None, 'section_failed': True},
        )
    return render(
        request,
        'YSE_App/personaldashboard_section.html',
        {
            'transient_cat': row,
            'all_transient_statuses': TransientStatus.objects.order_by('name'),
        },
    )

# Columns the transient summary table sorts by (#506); a leading "-" reverses.
_TRANSIENT_SUMMARY_SORT_FIELDS = frozenset({
    'name', 'ra', 'dec', 'disc_date', 'redshift', 'best_redshift', 'mw_ebv', 'point_source_probability',
    'status', 'obs_group__name', 'best_spec_class__name', 'last_obs_date', 'last_mag',
})


@login_required
def transient_summary(request,status_or_query_name,
                      template='YSE_App/transient_summary_paginate.html',
                      extra_context=None,
                      page_template='YSE_App/transient_summary_individual.html'):

    # Status update properties
    transients = []

    all_transient_statuses = TransientStatus.objects.all()
    transient_status_follow = TransientStatus.objects.get(name="Following")
    transient_status_followrequest = TransientStatus.objects.get(name="FollowupRequested")
    transient_status_watch = TransientStatus.objects.get(name="Watch")
    transient_status_ignore = TransientStatus.objects.get(name="Ignore")
    transient_status_interesting = TransientStatus.objects.get(name="Interesting")
    
    #all_simple_followups = SimpleTransientSpecRequest.objects.all()

    #transients_with_followup = SimpleTransientFollowupRequest.objects.all().values('transient__name').distinct()

    from django.utils import timezone
    transient_followup_form = TransientFollowupForm()
    transient_followup_form.fields["too_resource"].queryset = view_utils.get_authorized_too_resources(request.user).filter(end_date_valid__gt = timezone.now()-timedelta(days=1)).order_by('telescope__name')
    transient_followup_form.fields["queued_resource"].queryset = view_utils.get_authorized_queued_resources(request.user).filter(end_date_valid__gt = timezone.now()-timedelta(days=1)).order_by('telescope__name')

    
    status = TransientStatus.objects.filter(name=status_or_query_name.replace('followrequest','FollowupRequested')).order_by('-modified_date')
    if len(status) == 1:
        transients = Transient.objects.filter(status=status[0]).order_by('-disc_date')
    else:
        query = Query.objects.filter(title=unquote(status_or_query_name))
        if len(query):
            query = query[0]
            if not dashboard_sql_is_supported(query.sql, request.user):
                raise Http404('Invalid Query')
            try:
                transients = Transient.objects.filter(name__in=run_explorer_query_cached(query, user=request.user)).order_by('-disc_date')
            except:
                # Query bombed
                pass
        else:
            query = UserQuery.objects.filter(python_query = unquote(status_or_query_name))
            if not len(query):
                return HttpResponseNotFound("Invalid Query")
            query = query[0]
            try:
                transients = yse_python_queries.run_python_query(query.python_query, request.user)
            except KeyError:
                raise Http404('Invalid Query')

    transients = filter_listed_transients(request.user, transients)  # the listing rule (#547, #607)
    sort = request.GET.get('sort', '')
    if sort and (sort[1:] if sort.startswith('-') else sort) not in _TRANSIENT_SUMMARY_SORT_FIELDS:
        sort = ''  # unknown sort field (#506): keep the default order
    if sort:
        if sort in ('last_obs_date', '-last_obs_date', 'last_mag', '-last_mag'):
            # Sort-only: indexed TransientPhotStat columns, not a subquery or a
            # Max() over all photometry per transient (#454).
            from YSE_App.table_utils import order_by_recent_phot

            transients = order_by_recent_phot(
                transients, sort.lstrip('-'), sort.startswith('-'), user=request.user
            )
        elif sort.lstrip('-') == 'best_redshift':
            from YSE_App.services.redshift_sql import annotate_best_redshift

            transients = annotate_best_redshift(transients).order_by(sort, 'pk')
        else:
            transients = transients.order_by(sort)
            
    # The card template reads status, host and tags of every transient on the
    # page: join/prefetch them instead of one query each (#460).
    if hasattr(transients, 'select_related') and not transients.query.is_sliced:
        transients = transients.select_related('status', 'host').prefetch_related('tags')

    if request.META['QUERY_STRING']:
        anchor = request.META['QUERY_STRING'].split('-')[0]
    else: anchor = ''
    context = {
        'transients':transients,
        'all_transient_statuses': all_transient_statuses,
        'transient_status_follow': transient_status_follow,
        'transient_status_followrequest': transient_status_followrequest,
        'transient_status_watch': transient_status_watch,
        'transient_status_interesting': transient_status_interesting,
        'transient_status_ignore': transient_status_ignore,
        'transient_followup_form': transient_followup_form,
        'anchor':anchor,
        #'transients_with_followup': transients_with_followup
    }
    if transient_followup_form.fields["valid_start"].initial:
        context['followup_initial_dates'] = \
            (transient_followup_form.fields["valid_start"].initial.strftime('%m/%d/%Y %H:%M'),
             transient_followup_form.fields["valid_stop"].initial.strftime('%m/%d/%Y %H:%M'))
    
    if extra_context is not None:
        context.update(extra_context)
    else:
        template = 'YSE_App/transient_summary.html'
        context['page_template'] = page_template
    if is_ajax(request):
        template = 'YSE_App/transient_summary_paginate.html'

    return render(request, template, context)


@login_required
def followup(request):

    from YSE_App.services.visibility import filter_transient_followups_for_user

    visible_followups = filter_transient_followups_for_user(TransientFollowup.objects.all(), request.user)
    # One query for the telescopes that have a visible follow-up at all, instead
    # of a filtered query plus .exists() for every telescope in the catalogue.
    telescope_ids = set()
    for ids in visible_followups.values_list(
        'too_resource__telescope', 'classical_resource__telescope', 'queued_resource__telescope'
    ).distinct():
        telescope_ids.update(pk for pk in ids if pk is not None)
    telescopes = Telescope.objects.filter(pk__in=telescope_ids)
    # Preview users get "Observable tonight" (#854), which reads each row's transient id.
    from YSE_App.common.ui_preview import ui_preview_enabled
    table_kwargs = {}
    if ui_preview_enabled(request):
        table_kwargs['row_attrs'] = {'data-transient-id': lambda record: record.transient_id}

    table_list = []
    for t in telescopes:
        # the table reads transient name/coords/status and the follow-up status per row
        followup_transients = visible_followups.filter(Q(too_resource__telescope=t) |
                                                       Q(classical_resource__telescope=t) |
                                                       Q(queued_resource__telescope=t)).\
            select_related('transient__status', 'status')
        followuptransientfilter = FollowupFilter(request.GET, queryset=followup_transients,prefix=t)
        
        if not followuptransientfilter.qs.exists():
            continue

        followup_table = FollowupTable(followuptransientfilter.qs,prefix=t,**table_kwargs)
        RequestConfig(request, paginate={'per_page': 10}).configure(followup_table)
        table_list += [(t.name,followup_table,t.name.replace(' ','_'),followuptransientfilter.qs,followuptransientfilter)]

    if request.META['QUERY_STRING']:
        anchor = request.META['QUERY_STRING'].split('-ex')[0]
    else: anchor = ''
    context = {
        'followup_tables':table_list,
        'anchor':anchor,
        'all_followup_statuses':FollowupStatus.objects.all(),
    }
    return render(request, 'YSE_App/transient_followup.html', context)

@login_required
def transient_tags(request):
    if ui_preview_enabled(request):
        # #866 preview: a keyboard- and touch-usable picker instead of drag and drop.
        context = {'all_transient_tags': TransientTag.objects.order_by('name')}
        return render(request, 'YSE_App/transient_tags_v2.html', context)
    all_transient_tags = TransientTag.objects.all()
    context = {
        'all_transient_tags': all_transient_tags
    }
    return render(request, 'YSE_App/transient_tags.html', context)

@login_required
def get_transient_tags(request):
    id_str= request.GET.getlist('tagid')
    ids = []
    for id in id_str:
        ids.append(int(id))

    # ``match=all`` (#866): transients carrying every chosen tag. Anything else is
    # today's behaviour, any of the chosen tags.
    if request.GET.get('match') == 'all' and ids:
        base = Transient.objects.all()
        for tag_id in set(ids):
            base = base.filter(Exists(Transient.tags.through.objects.filter(
                transient_id=OuterRef('pk'), transienttag_id=tag_id)))
    else:
        base = Transient.objects.filter(tags__in=ids).distinct()
    # The listing rule (#607, #760), as on /api/transients/ and the search page.
    transient_queryset = filter_listed_transients(request.user, base)
    transient_objs = [t for t in transient_queryset]

    serializer = TransientSerializer(transient_objs, context={'request': request}, many=True)
    return_data = {}

    for i,data in enumerate(serializer.data):
        return_data[i] = data

    return JsonResponse(return_data)

@register.filter
def get_item(dictionary, key):
    return dictionary.get(key)

@login_required
def calendar(request):
    all_dates = OnCallDate.objects.prefetch_related('user').all()
    colors = ['#dd4b39', 
                '#f39c12', 
                '#00c0ef', 
                '#6ea8fe', 
                '#f012be', 
                '#3c8dbc',
                '#00a65a',
                '#d2d6de',
                '#9ec5fe']

    user_colors = {}
    calendar_users = User.objects.filter(
        oncalldate__isnull=False
    ).exclude(username='admin').distinct()
    for i, u in enumerate(calendar_users):
        user_colors[u.username] = colors[i % len(colors)]

    context = {
        'all_dates': all_dates,
        'user_colors': user_colors
    }
    return render(request, 'YSE_App/calendar.html', context)

@login_required
def yse_oncall_calendar(request):
    all_dates = YSEOnCallDate.objects.all().prefetch_related('user')
    users = all_dates.order_by('-on_call_date').values_list('user__username',flat=True).distinct()

    colors = ['#dd4b39', 
              '#f39c12', 
              '#00c0ef', 
              '#6ea8fe', 
              '#f012be', 
              '#3c8dbc',
              '#00a65a',
              '#d2d6de',
              '#9ec5fe']

    user_colors = {}
    for i, u in enumerate(users): #User.objects.all().exclude(username='admin').order_by()):
        #user_colors[u.username] = colors[i % len(colors)]
        user_colors[u] = colors[i % len(colors)]
    oncall_form = OncallForm()
        
    context = {
        'all_dates': all_dates,
        'user_colors': user_colors,
        'oncall_form': oncall_form,
        'date_start': datetime.datetime.now().__str__().split()[0],
        'date_end': (datetime.datetime.now()+datetime.timedelta(1)).__str__().split()[0]
    }
    return render(request, 'YSE_App/yse_oncall_calendar.html', context)


@login_required
def observing_calendar(request):
    from YSE_App.data.ObservingResourceService import (
        GetAuthorizedClassicalObservingDate_ByUser,
    )

    colors = ['#dd4b39', 
                '#f39c12', 
                '#00c0ef', 
                '#6ea8fe', 
                '#f012be', 
                '#3c8dbc',
                '#00a65a',
                '#d2d6de',
                '#9ec5fe']

    all_dates = (
        GetAuthorizedClassicalObservingDate_ByUser(request.user)
        .select_related("resource", "resource__telescope", "resource__principal_investigator")
    )

    telescope_colors = {}
    seen_telescopes = set()
    for date in all_dates:
        tel_name = date.resource.telescope.name
        if tel_name not in seen_telescopes:
            telescope_colors[tel_name] = colors[len(seen_telescopes) % len(colors)]
            seen_telescopes.add(tel_name)

    context = {
        'all_dates': all_dates,
        'telescope_colors': telescope_colors
    }
    return render(request, 'YSE_App/observing_calendar.html', context)

@login_required
def too_calendar(request):

    colors = ['#dd4b39', 
              '#f39c12', 
              '#00c0ef', 
              '#6ea8fe', 
              '#f012be', 
              '#3c8dbc',
              '#00a65a',
              '#d2d6de',
              '#9ec5fe']

    # don't show everything, for speed
    first_calendar_date = (datetime.datetime.utcnow()-datetime.timedelta(60)).replace(tzinfo=pytz.UTC)
    last_calendar_date = (datetime.datetime.utcnow()+datetime.timedelta(60)).replace(tzinfo=pytz.UTC)
    all_too_resources = ToOResource.objects.filter(~Q(end_date_valid__lt=first_calendar_date) &
                                               ~Q(begin_date_valid__gt=last_calendar_date)).select_related()

    telescope_colors = {}
    all_resources = ()
    for i, c in enumerate(all_too_resources.select_related()):
        telescope_colors[c.telescope.name] = colors[i % len(colors)]

        if c.begin_date_valid.replace(tzinfo=pytz.UTC) > first_calendar_date: date_start = c.begin_date_valid
        else: date_start = first_calendar_date

        if c.end_date_valid.replace(tzinfo=pytz.UTC) > last_calendar_date: date_end = last_calendar_date
        else: date_end = c.end_date_valid

        date_list = [date_start + datetime.timedelta(days=x) \
                     for x in range(0, (date_end-date_start).days+2)]
        all_resources += ((c,[(d.year,d.month,d.day) for d in date_list]),)
        
    context = {
        'all_resources': all_resources,
        'telescope_colors': telescope_colors
    }
    return render(request, 'YSE_App/too_calendar.html', context)

@login_required
def too_requests(request, telescope, pi_name):

    nowdate = datetime.datetime.utcnow()
    # get follow requests for telescope/date
    too_resource = ToOResource.objects.\
        filter(telescope__name = telescope.replace('_',' ')).\
        filter(begin_date_valid__lte=nowdate).filter(end_date_valid__gte=nowdate).select_related()
    if pi_name != 'None':
        too_resource = too_resource.filter(principal_investigator__name = pi_name)
    # evaluate once; an empty result is a 404, not a 500
    too_resource = too_resource.first()
    if too_resource is None:
        raise Http404('No active ToO resource found for this telescope/PI')

    from YSE_App.services.followup_requests import requests_prefetch
    from YSE_App.services.visibility import filter_transient_followups_for_user

    follow_requests = TransientFollowup.objects.filter(too_resource = too_resource).\
        filter(valid_start__lte = too_resource.end_date_valid).\
        filter(valid_stop__gte = too_resource.begin_date_valid).\
        filter(Q(status__name='Requested') | Q(status__name='InProcess') | Q(status__name='Failed'))
    # only the follow-ups this user may see (#499), as on the follow-up page
    follow_requests = filter_transient_followups_for_user(follow_requests, request.user).\
        select_related().prefetch_related(requests_prefetch())

    followuptransientfilter = FollowupFilter(
        request.GET, queryset=follow_requests,prefix=telescope.replace('_',''))
        
    followup_table = ToOFollowupTable(followuptransientfilter.qs,prefix=telescope.replace('_',''),too_resource=too_resource)
    RequestConfig(request, paginate={'per_page': 20}).configure(followup_table)
    table = (telescope.replace('_',' '),followup_table,telescope,follow_requests,followuptransientfilter)

    # six twilight root-finds, cached per (telescope, minute); the "previous" night only
    # changes at an event, so a minute-old answer is the same
    night = twilight_times(
        too_resource.telescope, nowdate.strftime('%Y-%m-%d %H:%M:00'), which="previous", timeout=3600
    )
    sunset, sunrise = night['sunset'], night['sunrise']
    night_start_12, night_start_18 = night['night_start_12'], night['night_start_18']
    night_end_18, night_end_12 = night['night_end_18'], night['night_end_12']

    if request.META['QUERY_STRING']:
        anchor = request.META['QUERY_STRING'].split('-ex')[0]
    else: anchor = ''
    context = {
        'followup_table':table,
        'anchor':anchor,
        'all_followup_statuses':FollowupStatus.objects.all(),
        'all_transient_statuses':TransientStatus.objects.all(),
        'follow_requests': follow_requests,
        'telescope':telescope.replace('_',' '),
        'obs_date':nowdate.isoformat().split('T')[0],
        'too_resource':too_resource,
        'sunriseset':(sunset,night_start_12,night_start_18,night_end_18,night_end_12,sunrise)
    }
    return render(request, 'YSE_App/too_requests.html', context)

def _yse_home_defer_enabled():
    """Load Latest Transients synchronously; the other four tables via AJAX (default on)."""
    return os.environ.get('YSE_HOME_DEFER', '1') != '0'


def _yse_home_queryset(prefix, user=None):
    """Base queryset of one yse_home table, before the per-row annotations."""
    # '-pk' breaks disc_date ties (NULL or same-day) so a page is the same set of
    # rows on every database, as the personal dashboard already orders.
    yse = Transient.objects.filter(tags__name='YSE')
    if prefix == 'yse':
        return yse.filter(~Q(status__name='Ignore')).order_by('-disc_date', '-pk')
    if prefix == 'yse_follow':
        return yse.order_by('-disc_date', '-pk').filter(Q(status__name='FollowupRequested') | Q(status__name='Following'))
    if prefix == 'yserise':
        return filter_listed_transients(user, rising_transient_queryset(ndays=7, user=user).filter(tags__name='YSE'))
    if prefix == 'ysefastrise':
        return filter_listed_transients(user, fastrising_transient_queryset(ndays=7, user=user).filter(tags__name='YSE'))
    if prefix == 'yseztf':
        return Transient.objects.filter(tags__name='ZTF in YSE Fields').filter(~Q(status__name='Ignore')).order_by('-disc_date', '-pk')
    raise KeyError(prefix)


# (context key, table/filter prefix, anchor id, table class); prefix is the
# section key in /yse_home/section/<prefix>/.
_YSE_HOME_SECTIONS = (
    ('transient_table', 'yse', 'yse', YSEFullTransientTable),
    ('transient_follow_table', 'yse_follow', 'yse_follow', YSETransientTable),
    ('transient_rising_table', 'yserise', 'yserise', YSERisingTransientTable),
    ('transient_fastrising_table', 'ysefastrise', 'ysefastrise', YSERisingTransientTable),
    ('ztf_transient_table', 'yseztf', 'ztfyse', YSEFullTransientTable),
)
_YSE_HOME_SYNC_SECTION = 'yse'


def _yse_home_section_tuple(request, section):
    """(table, anchor, filter) for one yse_home table, as the template reads it."""
    _key, prefix, anchor, table_cls = section
    # recent_mag/recent_magdate as annotations and the follow-up resource
    # columns from one prefetch, instead of ~8 queries per rendered row.
    queryset = annotate_dashboard_transient_fields(prefetch_followup_resources(_yse_home_queryset(prefix, request.user)))
    transientfilter = TransientFilter(request.GET, request=request, queryset=queryset, prefix=prefix)
    table = table_cls(transientfilter.qs, prefix=prefix)
    RequestConfig(request, paginate={'per_page': 10}).configure(table)
    return (table, anchor, transientfilter)


def _gpc_observations_for_night(night):
    """Only query a survey window when both endpoints are known."""
    if night['sunset_mjd'] is None or night['sunrise_mjd'] is None:
        return SurveyObservation.objects.none()
    start, end = night['sunset_mjd'] - 0.1, night['sunrise_mjd'] + 0.1
    return SurveyObservation.objects.filter(
        Q(mjd_requested__gte=start) | Q(obs_mjd__gte=start),
        Q(mjd_requested__lte=end) | Q(obs_mjd__lte=end),
        survey_field__instrument__name__startswith='GPC',
    ).select_related()


def _ps1_survey_fields(telescope, ut_obs_date):
    """SurveyFields observed (or requested) by GPC between sunset and sunrise of ``ut_obs_date``."""
    night = twilight_times(telescope, ut_obs_date)
    survey_obs = _gpc_observations_for_night(night)
    field_pk = survey_obs.values('survey_field').distinct()
    return SurveyField.objects.filter(pk__in = field_pk).filter(~Q(obs_group__name='ZTF')).select_related()


@login_required
def yse_home_section(request, section_key):
    """AJAX fragment for one yse_home transient table."""
    for section in _YSE_HOME_SECTIONS:
        if section[1] == section_key:
            row = _yse_home_section_tuple(request, section)
            return render(
                request,
                'YSE_App/dashboard_section.html',
                {'transient_cat': row, 'all_transient_statuses': TransientStatus.objects.all()},
            )
    raise Http404(f"Unknown yse_home section: {section_key}")


@login_required
def yse_home(request):
    oncall_form = OncallForm()
    classical_resource_form = ClassicalResourceForm()
    too_resource_form = ToOResourceForm()

    defer = _yse_home_defer_enabled()
    context = {}
    for section in _YSE_HOME_SECTIONS:
        key, prefix, anchor, _table_cls = section
        if defer and prefix != _YSE_HOME_SYNC_SECTION:
            # Table comes from /yse_home/section/<prefix>/ via AJAX; still
            # render the (query-free) filter form so the section keeps its
            # search box like the synchronous section.
            deferred_filter = TransientFilter(request.GET, request=request, queryset=Transient.objects.none(), prefix=prefix)
            context[key] = (None, anchor, deferred_filter)
        else:
            context[key] = _yse_home_section_tuple(request, section)

    # Upcoming classical nights, all telescopes (Swope included), one row per
    # ClassicalObservingDate (#65), far enough ahead that a run added from the
    # form below shows up here (#397). A night stays listed until the morning
    # after it at the observatory, as in the follow-up form's pulldown.
    from YSE_App.services.classical_nights import upcoming_classical_nights

    now_utc = datetime.datetime.utcnow().replace(tzinfo=pytz.UTC)
    classical_days_ahead = _yse_home_classical_days_ahead()
    obsnights = upcoming_classical_nights(
        ObservingResourceService.GetAuthorizedClassicalObservingDate_ByUser(request.user),
        classical_days_ahead,
        now=now_utc,
    )

    # Only allocations still valid, soonest first; expired ones made the list a
    # long alphabetical history in which a new resource was hard to find (#396).
    too_resources = view_utils.get_too_resources(request.user).\
        filter(end_date_valid__gte=now_utc).\
        select_related('telescope', 'principal_investigator').order_by('begin_date_valid')
    all_transient_statuses = TransientStatus.objects.all()

    # get current fields: tonight's and last night's GPC observations, bounded
    # by the (cached) Pan-STARRS1 sunset/sunrise of each UT date
    telescope = Telescope.objects.get(name='Pan-STARRS1')
    ut_obs_date = (datetime.datetime.utcnow()+datetime.timedelta(1)).strftime('%Y-%m-%d 00:00:00')
    obs_date_now = datetime.datetime.utcnow().strftime('%Y-%m-%d 00:00:00')
    survey_fields_tonight = _ps1_survey_fields(telescope, ut_obs_date)

    ut_obs_date = (datetime.datetime.utcnow()).strftime('%Y-%m-%d 00:00:00')
    obs_date_last = datetime.datetime.utcnow().strftime('%Y-%m-%d 00:00:00')
    survey_fields_last_night = _ps1_survey_fields(telescope, ut_obs_date)
    
    
    nowdate = datetime.datetime.utcnow()
    on_call = YSEOnCallDate.objects.filter(on_call_date__gte=nowdate-timedelta(0.5)).\
        filter(on_call_date__lte=nowdate+timedelta(0.5)).prefetch_related('user')

    if request.META['QUERY_STRING']:
        anchor = request.META['QUERY_STRING'].split('-')[0]
    else: anchor = ''   
    context.update({'on_call_observers':on_call,
               'oncall_form':oncall_form,
               'date_start': datetime.datetime.now().__str__().split()[0],
               'date_end': (datetime.datetime.now()+datetime.timedelta(1)).__str__().split()[0],
               'upcoming_observing_nights':obsnights,
               'classical_days_ahead':classical_days_ahead,
               'too_resources':too_resources,
               'all_transient_statuses':all_transient_statuses,
               'survey_fields_tonight':survey_fields_tonight,
               'survey_fields_last_night':survey_fields_last_night,
               'obs_date_last':obs_date_last.split()[0],
               'obs_date_now':obs_date_now.split()[0],
               'classical_resource_form':classical_resource_form,
               'too_resource_form':too_resource_form,
               'anchor':anchor,
               'yse_home_defer': defer,
    })
    return render(request, 'YSE_App/yse_home.html', context)


def _calendar_field_strings(rows):
    """'field: band,band; ...' for observed and for only-scheduled fields of one night.

    ``rows`` are (ztf_field_id, band, observed) ordered by survey field, then row id. Fields and bands keep
    their first-seen order; a field's bands come from all its rows that night, and a
    field observed at all is left out of the scheduled string (the view's old rules).
    """
    bands = {}
    observed, scheduled = [], []
    for field_id, band, was_observed in rows:
        field_bands = bands.setdefault(field_id, [])
        if band not in field_bands:
            field_bands.append(band)
        target = observed if was_observed else scheduled
        if field_id not in target:
            target.append(field_id)
    def fmt(field_ids):
        return ''.join('%s: %s; ' % (z.__str__(), ','.join(f.__str__() for f in bands[z])) for z in field_ids)
    return fmt(observed), fmt([z for z in scheduled if z not in observed])


@login_required
def yse_observing_calendar(request):
    """PS1 / PS2 fields per night, ten nights back to thirty ahead.

    One query fetches every GPC1/GPC2 observation in the 40-night window; each night
    then applies the old per-night filter in Python (a NULL MJD never matches, as in
    SQL). The sun times are cached per night. The old view ran two astroplan solves
    and 6 + one-per-field queries for every night (#420).
    """
    telescope = Telescope.objects.get(name='Pan-STARRS1')

    todaydate = dateutil.parser.parse(datetime.datetime.today().strftime('%Y-%m-%d 00:00:00'))
    base = todaydate-datetime.timedelta(10)
    date_list = [base + datetime.timedelta(days=x) for x in range(40)]
    nights = [(date, calendar_sun_times(telescope, date)) for date in date_list]
    obstuple = ()
    colors = ['#dd4b39', 
              '#f39c12', 
              '#00c0ef']

    lo = min(sun['sunset_mjd'] for _, sun in nights) - 0.1
    hi = max(sun['sunrise_mjd'] for _, sun in nights) + 0.1
    window_rows = list(
        SurveyObservation.objects.filter(survey_field__instrument__name__in=('GPC1', 'GPC2'))
        .filter(Q(mjd_requested__gte=lo) | Q(obs_mjd__gte=lo))
        .filter(Q(mjd_requested__lte=hi) | Q(obs_mjd__lte=hi))
        # survey field, then row: the order MySQL returned the old per-night DISTINCT
        # queries in (through the survey_field_id index), so fields and bands list as before
        .order_by('survey_field_id', 'pk')
        .values_list('mjd_requested', 'obs_mjd', 'survey_field__instrument__name',
                     'survey_field__ztf_field_id', 'photometric_band__name')
    )

    def _ge(value, edge):
        return value is not None and value >= edge

    def _le(value, edge):
        return value is not None and value <= edge

    for i, (date, sun) in enumerate(nights):
        start, end = sun['sunset_mjd'] - 0.1, sun['sunrise_mjd'] + 0.1
        per_instrument = {'GPC1': [], 'GPC2': []}
        for mjd_requested, obs_mjd, instrument, field_id, band in window_rows:
            if (_ge(mjd_requested, start) or _ge(obs_mjd, start)) and \
                    (_le(mjd_requested, end) or _le(obs_mjd, end)):
                per_instrument[instrument].append((field_id, band, obs_mjd is not None))
        has_ps1, has_ps2 = bool(per_instrument['GPC1']), bool(per_instrument['GPC2'])
        if not has_ps1 and not has_ps2: continue
        ztf_obs_ps1_str, ztf_sched_ps1_str = _calendar_field_strings(per_instrument['GPC1'])
        ztf_obs_ps2_str, ztf_sched_ps2_str = _calendar_field_strings(per_instrument['GPC2'])

        if has_ps1 and has_ps2:
            obstuple += ((ztf_obs_ps1_str[:-2],date,
                          sun['moon_illum'],colors[i%len(colors)],ztf_sched_ps1_str[:-2],ztf_obs_ps2_str[:-2],ztf_sched_ps2_str[:-2]),)
        elif has_ps1:
            obstuple += ((ztf_obs_ps1_str[:-2],date,
                          sun['moon_illum'],colors[i%len(colors)],ztf_sched_ps1_str[:-2],'None','None'),)
        else:
            obstuple += (('None',date,
                          sun['moon_illum'],colors[i%len(colors)],'None',ztf_obs_ps2_str[:-2],ztf_sched_ps2_str[:-2]),)

    context = {
        'all_obs': obstuple,
        'utc_time': datetime.datetime.utcnow().isoformat().replace(' ','T'),
    }

    return render(request, 'YSE_App/yse_observing_calendar.html', context)

@login_required
def decam_observing_calendar(request):
    """DECam (DECAT) fields per night, thirty nights back to ten ahead.

    Ported from the #420 ``yse_observing_calendar`` rewrite (#465): one query fetches every
    DECAT observation in the 40-night window, each night applies the old per-night filter in
    Python (a NULL MJD never matches, as in SQL), and the sun times are cached per night. The
    old view ran two astroplan solves, a moon-illumination solve and six-plus queries per night.
    """
    telescope = Telescope.objects.get(name='Pan-STARRS1')

    todaydate = dateutil.parser.parse(datetime.datetime.today().strftime('%Y-%m-%d 00:00:00'))
    base = todaydate-datetime.timedelta(30)
    date_list = [base + datetime.timedelta(days=x) for x in range(40)]
    nights = [(date, calendar_sun_times(telescope, date)) for date in date_list]
    obstuple = ()
    colors = ['#dd4b39', 
              '#f39c12', 
              '#00c0ef']

    lo = min(sun['sunset_mjd'] for _, sun in nights) - 0.1
    hi = max(sun['sunrise_mjd'] for _, sun in nights) + 0.1
    window_rows = list(
        SurveyObservation.objects.filter(survey_field__obs_group__name='DECAT')
        .filter(Q(mjd_requested__gte=lo) | Q(obs_mjd__gte=lo))
        .filter(Q(mjd_requested__lte=hi) | Q(obs_mjd__lte=hi))
        .order_by('survey_field_id', 'pk')
        .values_list('mjd_requested', 'obs_mjd', 'survey_field__field_id', 'photometric_band__name')
    )

    def _ge(value, edge):
        return value is not None and value >= edge

    def _le(value, edge):
        return value is not None and value <= edge

    for i, (date, sun) in enumerate(nights):
        start, end = sun['sunset_mjd'] - 0.1, sun['sunrise_mjd'] + 0.1
        night_rows = [
            (field_id, band, obs_mjd is not None)
            for mjd_requested, obs_mjd, field_id, band in window_rows
            if (_ge(mjd_requested, start) or _ge(obs_mjd, start))
            and (_le(mjd_requested, end) or _le(obs_mjd, end))
        ]
        if not night_rows: continue
        decam_obs_str, decam_sched_str = _calendar_field_strings(night_rows)
        obstuple += ((decam_obs_str[:-2],date,
                      sun['moon_illum'],colors[i%len(colors)],decam_sched_str[:-2]),)

    context = {
        'all_obs': obstuple,
        'utc_time': datetime.datetime.utcnow().isoformat().replace(' ','T'),
    }
    return render(request, 'YSE_App/yse_observing_calendar.html', context)


@login_required
def observing_night(request, telescope, obs_date, pi_name):

    # get follow requests for telescope/date
    classical_obs_date = ClassicalObservingDate.objects.filter(obs_date__startswith = obs_date).filter(resource__telescope__name = telescope.replace('_',' ')).select_related()
    if pi_name != 'None':
        classical_obs_date = classical_obs_date.filter(resource__principal_investigator__name = pi_name)
    # evaluate once; an empty result is a 404, not a 500
    classical_obs_date = classical_obs_date.first()
    if classical_obs_date is None:
        raise Http404('No classical observing date found for this telescope/date/PI')

    from YSE_App.services.classical_nights import night_followups
    from YSE_App.services.followup_requests import requests_prefetch

    # follow-ups whose window contains this night (#64), only those this user may see (#499)
    follow_requests = night_followups(classical_obs_date, request.user).\
        select_related().prefetch_related(requests_prefetch())

    followuptransientfilter = FollowupFilter(request.GET, queryset=follow_requests,prefix=telescope)
        
    followup_table = ObsNightFollowupTable(followuptransientfilter.qs,prefix=telescope,classical_obs_date=classical_obs_date)
    RequestConfig(request, paginate={'per_page': 20}).configure(followup_table)
    table = (telescope.replace('_',' '),followup_table,telescope,follow_requests,followuptransientfilter)

    # six twilight root-finds, solved once per (telescope, night) and cached
    night = twilight_times(
        classical_obs_date.resource.telescope, str(classical_obs_date.obs_date).split('+')[0], which="previous"
    )
    sunset, sunrise = night['sunset'], night['sunrise']
    night_start_12, night_start_18 = night['night_start_12'], night['night_start_18']
    night_end_18, night_end_12 = night['night_end_18'], night['night_end_12']

    if request.META['QUERY_STRING']:
        anchor = request.META['QUERY_STRING'].split('-ex')[0]
    else: anchor = ''
    context = {
        'followup_table':table,
        'anchor':anchor,
        'all_followup_statuses':FollowupStatus.objects.all(),
        'all_transient_statuses':TransientStatus.objects.all(),
        'follow_requests': follow_requests,
        'telescope':telescope.replace('_',' '),
        'obs_date':obs_date,
        'classical_obs_date':classical_obs_date,
        'sunriseset':(sunset,night_start_12,night_start_18,night_end_18,night_end_12,sunrise)
    }
    from YSE_App.services import night_planner
    context['planner_enabled'] = night_planner.enabled()
    context.update(_telescope_widgets_context(classical_obs_date.resource.telescope, request.user))
    return render(request, 'YSE_App/observing_night.html', context)


def _telescope_widgets_context(telescope, user):
    """Weather / SkyCam widget context and the last week's instrument logs for an observing-night page (#309)."""
    from YSE_App.services import instrument_logs as _il
    from YSE_App.services import weather as _wx

    return {
        'telescope_obj': telescope,
        'weather_widget': _wx.widget_context(telescope, user=user, allow_fetch=False),
        'recent_instrument_logs': _il.recent_logs_for_telescope(telescope, days=7, limit=20),
    }

@login_required
def yse_observing_night(request, obs_date):

    #survey_field_form = SurveyFieldForm()
    survey_obs_form = SurveyObsForm()
    
    telescope = Telescope.objects.get(name='Pan-STARRS1')

    ut_obs_date = (dateutil.parser.parse(obs_date)).strftime('%Y-%m-%d 00:00:00')
    # six twilight root-finds, solved once per (telescope, UT date) and cached
    night = twilight_times(telescope, ut_obs_date)
    sunset, sunrise = night['sunset'], night['sunrise']
    night_start_12, night_start_18 = night['night_start_12'], night['night_start_18']
    night_end_18, night_end_12 = night['night_end_18'], night['night_end_12']
    moon_illum = night['moon_illum']

    # get follow requests for telescope/date
    survey_obs = _gpc_observations_for_night(night)
    obs_table = YSEObsNightTable(survey_obs,obs_date=obs_date,telescope=telescope)

    if request.META['QUERY_STRING']:
        anchor = request.META['QUERY_STRING'].split('-ex')[0]
    else: anchor = ''
    context = {
        'survey_obs':survey_obs,
        'all_statuses':TaskStatus.objects.all(),
        'anchor':anchor,
        'obs_date':obs_date,
        'obs_table':obs_table,
        #'survey_field_form':survey_field_form,
        'survey_obs_form':survey_obs_form,
        'sunriseset':(sunset,night_start_12,night_start_18,night_end_18,night_end_12,sunrise,moon_illum)
    }

    context['obs_date_str'] = datetime.datetime(
            int(obs_date.split('-')[0]),int(obs_date.split('-')[1]),int(obs_date.split('-')[2])).strftime('%m/%d/%Y')
    context.update(_telescope_widgets_context(telescope, request.user))
    return render(request, 'YSE_App/yse_observing_night.html', context)


@login_required
def download_target_list(request, telescope, obs_date):
    from YSE_App.services.classical_nights import night_followups
    from YSE_App.services.followup_requests import format_comments, requests_prefetch

    # get follow requests for telescope/date
    classical_obs_date = ClassicalObservingDate.objects.filter(obs_date__startswith = obs_date).\
        filter(resource__telescope__name = telescope.replace('_',' ')).select_related('resource__telescope')
    # the night page is per PI; without this, a night shared by two programs gave the other one's list
    pi_name = request.GET.get('pi')
    if pi_name and pi_name != 'None':
        classical_obs_date = classical_obs_date.filter(resource__principal_investigator__name = pi_name)
    # evaluate once; an empty result is a 404, not a 500
    classical_obs_date = classical_obs_date.first()
    if classical_obs_date is None:
        raise Http404('No classical observing date found for this telescope/date')
    # same follow-ups as the observing-night page (#64), only those this user may see (#499)
    follow_requests = night_followups(classical_obs_date, request.user).\
        select_related('transient').prefetch_related(requests_prefetch())

    # Bazin-extrapolated magnitude at local midnight of the night (#225), one
    # photometry query for the whole list; blank when no band has a usable fit.
    from YSE_App.common.filter_display import display_filter_label
    from YSE_App.services.bazin import local_midnight_mjd, safe_extrapolated_mags

    follow_requests = list(follow_requests)
    observatory = classical_obs_date.resource.telescope.observatory
    night_mjd = local_midnight_mjd(classical_obs_date.obs_date, observatory.utc_offset if observatory else 0)
    bazin_mags = safe_extrapolated_mags([f.transient_id for f in follow_requests], night_mjd, user=request.user)
    recent_mags = _visible_recent_mags(request.user, [f.transient for f in follow_requests])

    content = "!Data {name %20} ra_h ra_m ra_s dec_d dec_m dec_s equinox {comment *}\n"
    for f in follow_requests:
        comments = format_comments(f)
        bazin = bazin_mags.get(f.transient_id)
        bazin_str = "bazin_mag = %.2f %s " % (bazin[0], display_filter_label(bazin[1])) if bazin else ""
        if recent_mags.get(f.transient_id):
            content += "%s  %s %s 2000 mag = %.2f %scomment = %s\n"%(
                f.transient.name.ljust(20),f.transient.CoordString()[0].replace(':',' '),
                f.transient.CoordString()[1].replace(':',' '),float(recent_mags[f.transient_id]),bazin_str,comments)

        else:
            content += "%s  %s %s 2000 %scomment = %s\n"%(
                f.transient.name.ljust(20),f.transient.CoordString()[0].replace(':',' '),
                f.transient.CoordString()[1].replace(':',' '),bazin_str,comments)
            
    response = HttpResponse(content, content_type='text/plain')
    response['Content-Disposition'] = 'attachment; filename=%s' % '%s_%s.txt'%(telescope,obs_date)

    return response

def _visible_recent_mags(user, transients):
    """``{transient_id: magnitude text or None}`` for star lists, from photometry ``user`` may see (#607).

    ``Transient.recent_mag()`` (the newest unflagged magnitude) when none of
    the transient's photometry is hidden from ``user``; otherwise the last
    detection of the best scope the user may see.
    """
    from YSE_App.services.photstat_visibility import visible_stats
    from YSE_App.services.visibility import transients_with_hidden_photometry

    transients = [t for t in transients if t is not None]
    hidden = transients_with_hidden_photometry(user, [t.pk for t in transients])
    scoped = visible_stats(user, hidden) if hidden else {}
    out = {}
    for t in transients:
        if t.pk in hidden:
            row = scoped.get(t.pk)
            mag = getattr(row, 'last_detected_mag', None)
            out[t.pk] = '%.2f' % mag if mag is not None else None
        else:
            out[t.pk] = t.recent_mag()
    return out


@login_required
def download_targets_and_finders(request, telescope, obs_date):
    from YSE_App.services.classical_nights import night_followups

    # get follow requests for telescope/date
    classical_obs_date = ClassicalObservingDate.objects.filter(obs_date__startswith = obs_date).\
        filter(resource__telescope__name = telescope.replace('_',' ')).select_related('resource__telescope')
    # evaluate once; an empty result is a 404, not a 500
    classical_obs_date = classical_obs_date.first()
    if classical_obs_date is None:
        raise Http404('No classical observing date found for this telescope/date')
    # same follow-ups as the observing-night page (#64), only those this user may see (#499)
    follow_requests = night_followups(classical_obs_date, request.user).\
        select_related('transient')

    location = EarthLocation.from_geodetic(
        classical_obs_date.resource.telescope.longitude*u.deg,classical_obs_date.resource.telescope.latitude*u.deg,
        classical_obs_date.resource.telescope.elevation*u.m)
    time = Time(str(classical_obs_date.obs_date).split('+')[0], format='iso')
    tel = Observer(location=location, timezone="UTC")

    
    # Same star-list format as download_target_list. Each target is followed
    # directly by its offset stars (raoffset/decoffset), so a single file
    # loaded at the telescope carries the offsets with their targets (#560).
    content = "!Data {name %20} ra_h ra_m ra_s dec_d dec_m dec_s equinox {comment *}\n"
    findernamelist = []
    follow_requests = list(follow_requests)
    recent_mags = _visible_recent_mags(request.user, [f.transient for f in follow_requests])
    for f in follow_requests:
        recent_mag = recent_mags.get(f.transient_id)
        mag_str = "mag = %.2f" % float(recent_mag) if recent_mag else ""
        content += "%s  %s %s 2000 %s\n"%(
            f.transient.name.ljust(20),f.transient.CoordString()[0].replace(':',' '),f.transient.CoordString()[1].replace(':',' '),mag_str)
        offdictlist, findername = view_utils.finder().finderchart_noview(f.transient.id)
        findernamelist += [findername]
        for offdict in offdictlist:
            content += "%s  %s %s 2000 mag = %.2f raoffset=%.2f decoffset=%.2f\n"%(
                offdict['id'].ljust(20),offdict['ra'].replace(':',' '),offdict['dec'].replace(':',' '),
                float(offdict['mag']),float(offdict['ra_off']),float(offdict['dec_off']))

    response = HttpResponse(content, content_type='text/plain')
    response['Content-Disposition'] = 'attachment; filename=%s' % '%s_%s.txt'%(telescope,obs_date)

    return response


def _transient_detail_defer_enabled():
    """Slim shell: defer follow-ups, resources tables, photometry bulk, heavy MAST on load."""
    return os.environ.get('YSE_TRANSIENT_DETAIL_DEFER', '1') != '0'


def _load_transient_followups(transient_id, user):
    from YSE_App.services.followup_requests import format_comments, format_requestors
    from YSE_App.services.visibility import filter_transient_followups_for_user

    followups = list(
        filter_transient_followups_for_user(
            TransientFollowup.objects.filter(transient__pk=transient_id)
            .select_related(
                'status',
                'classical_resource',
                'too_resource',
                'queued_resource',
                'classical_resource__telescope',
                'too_resource__telescope',
                'queued_resource__telescope',
            )
            .prefetch_related(
                Prefetch(
                    'transientobservationtask_set',
                    queryset=TransientObservationTask.objects.select_related(
                        'instrument_config', 'status'
                    ),
                ),
                'requests__requestor',
                'facility_requests__allocation',
            ),
            user,
        )
    )
    if not followups:
        return followups

    for followup in followups:
        followup.observation_set = list(followup.transientobservationtask_set.all())
        if followup.classical_resource:
            followup.resource = followup.classical_resource
        elif followup.too_resource:
            followup.resource = followup.too_resource
        elif followup.queued_resource:
            followup.resource = followup.queued_resource
        followup.requestors = format_requestors(followup)
        followup.comment = format_comments(followup)
        # One row per request so each requester sees (and can withdraw) their own.
        followup.request_rows = list(followup.requests.all())
        for row in followup.request_rows:
            row.can_delete = user.is_staff or row.requestor_id == user.id
        # Deleting the parent removes everyone's requests: staff or sole requester only.
        followup.can_delete = user.is_staff or all(
            row.requestor_id == user.id for row in followup.request_rows
        )
    return followups


def _transient_followup_form_context(request, transient_obj):
    """Forms and authorized querysets for follow-up tab fragments."""
    transient_followup_form = TransientFollowupForm(
        user=request.user,
        transient_id=transient_obj.id,
    )
    ctx = {
        'transient': transient_obj,
        'transient_followup_form': transient_followup_form,
        'transient_observation_task_form': TransientObservationTaskForm(),
        'classical_resource_form': ClassicalResourceForm(),
        'too_resource_form': ToOResourceForm(),
        'automated_spectrum_form': AutomatedSpectrumRequest(),
    }
    from YSE_App.allocation_views import facility_panel_context

    ctx.update(facility_panel_context(request.user, transient_obj))
    if transient_followup_form.fields["valid_start"].initial:
        ctx['followup_initial_dates'] = (
            transient_followup_form.fields["valid_start"].initial.strftime('%m/%d/%Y %H:%M'),
            transient_followup_form.fields["valid_stop"].initial.strftime('%m/%d/%Y %H:%M'),
        )
    return ctx


@login_required
def transient_detail_followup_fragment(request, transient_id):
    transient_obj = get_object_or_404(Transient, pk=transient_id)
    followups = _load_transient_followups(transient_id, request.user)
    from YSE_App.common.ui_preview import ui_preview_enabled

    # Preview layout (#857): the same boxes, with an empty state that points down to the form.
    template_name = (
        'YSE_App/transient_detail/followup_existing_v2.html'
        if ui_preview_enabled(request)
        else 'YSE_App/transient_detail_followup_boxes.html'
    )
    return render(request, template_name, {'followups': followups, 'transient': transient_obj})


@login_required
def transient_detail_followup_classical_fragment(request, transient_id):
    transient_obj = get_object_or_404(Transient, pk=transient_id)
    ctx = _transient_followup_form_context(request, transient_obj)
    return render(
        request,
        'YSE_App/transient_detail_followup_classical.html',
        ctx,
    )


@login_required
def transient_detail_followup_rest_fragment(request, transient_id):
    transient_obj = get_object_or_404(Transient, pk=transient_id)
    ctx = _transient_followup_form_context(request, transient_obj)
    from YSE_App.common.ui_preview import ui_preview_enabled

    # Preview layout (#857): facility requests, one "New request" form, then "Advanced".
    template_name = (
        'YSE_App/transient_detail/followup_new_v2.html'
        if ui_preview_enabled(request)
        else 'YSE_App/transient_detail_followup_rest.html'
    )
    return render(request, template_name, ctx)


def _authorized_transient_spectra(request, transient_id):
    return SpectraService.GetAuthorizedTransientSpectrum_ByUser_ByTransient(
        request.user, transient_id, includeBadData=True
    ).select_related('instrument', 'instrument__telescope')


@login_required
def transient_detail_gw_fragment(request, transient_id):
    transient_obj = get_object_or_404(Transient, pk=transient_id)
    gwcand = GWCandidate.objects.filter(name=transient_obj.name).first()
    gwimages = []
    if gwcand:
        gwimages = list(
            GWCandidateImage.objects.filter(gw_candidate__name=gwcand.name).select_related(
                'image_filter', 'image_filter__instrument'
            )
        )
    return render(
        request,
        'YSE_App/transient_detail_gw_tab.html',
        {'gw_candidate': gwcand, 'gw_images': gwimages},
    )


@login_required
def transient_detail_spectra_tab_fragment(request, transient_id):
    transient_obj = get_object_or_404(Transient, pk=transient_id)
    # PIs (#446) are shown by name on the table: one prefetch query.
    spectra = list(_authorized_transient_spectra(request, transient_id).prefetch_related('pis'))
    # The plot needs pixels (arrays row or TransientSpecData rows, #891), not just a
    # TransientSpectrum row; show the count so a spectrum without points is visibly unplottable.
    from YSE_App.common import spectrum_arrays
    point_counts = spectrum_arrays.pixel_counts([s.id for s in spectra])
    for spectrum in spectra:
        spectrum.n_points = point_counts.get(spectrum.id, 0)
    from YSE_App.collaboration_views import data_access_context

    ctx = {'transient': transient_obj, 'all_transient_spectra': spectra}
    # Restricted spectra the user cannot see: count + owner group + "Request access" (#293).
    ctx.update(data_access_context(request, transient_obj, kinds=('spectrum',)))
    return render(
        request,
        'YSE_App/transient_detail_spectra_tab.html',
        ctx,
    )


@login_required
def transient_detail_summary_spectra_tools_fragment(request, transient_id):
    transient_obj = get_object_or_404(Transient, pk=transient_id)
    spectra = _authorized_transient_spectra(request, transient_id)
    return render(
        request,
        'YSE_App/transient_detail_summary_spectra_tools.html',
        {'transient': transient_obj, 'all_transient_spectra': spectra},
    )


@login_required
def transient_detail_resources_fragment(request, transient_id):
    get_object_or_404(Transient, pk=transient_id)
    obsnights = view_utils.get_obs_nights_happening_soon(request.user)
    too_resources = view_utils.get_too_resources(request.user).select_related()
    # Weather / SkyCam widgets (#311) beside the resources whose telescope has one configured
    from YSE_App.services import weather as _wx

    widgets = {}
    for telescope in ([n.resource.telescope for n in obsnights] + [r.telescope for r in too_resources]):
        if telescope.has_weather_widget and telescope.pk not in widgets:
            widgets[telescope.pk] = _wx.widget_context(telescope, user=request.user, allow_fetch=False, compact=True)
    return render(
        request,
        'YSE_App/transient_detail_resources_tables.html',
        {
            'observing_nights': obsnights,
            'too_resource_list': too_resources,
            'weather_widgets': list(widgets.values()),
        },
    )


def _apply_dq_filter(photdata, dq):
    """Photometry table filter (#85): ``dq`` is 'good' (no legacy-flagged bit), 'flagged' or anything else for all.

    Uses the same "good data" definition as the readers (legacy_good, spec v7).
    Only narrows rows the caller is already allowed to see.
    """
    if dq == 'good':
        return photdata.filter(legacy_good('TransientPhotData'))
    if dq == 'flagged':
        return photdata.exclude(legacy_good('TransientPhotData'))
    return photdata


def _clean_dq(value):
    return value if value in ('good', 'flagged') else 'all'


def _visible_diff_images(visible_photdata, transient_id):
    """Diff / forced-photometry images of a transient, only for the points in ``visible_photdata``.

    ``visible_photdata`` is the viewer's authorised photometry queryset
    (``view_utils.get_all_phot_for_transient``), so the images always match the
    photometry table beside them, with no second visibility lookup.
    """
    return TransientDiffImage.objects.filter(
        phot_data__photometry__transient_id=transient_id,
        phot_data__in=visible_photdata.values('pk'),
    ).select_related(
        'phot_data',
        'phot_data__photometry',
        'phot_data__band',
        'phot_data__mag_sys',
    )


@login_required
def transient_detail_photometry_fragment(request, transient_id):
    transient_obj = get_object_or_404(Transient, pk=transient_id)
    visible_photdata = view_utils.get_all_phot_for_transient(request.user, transient_id)
    allphotdata = (
        visible_photdata
        .select_related(
            'band__instrument', 'catalog_info', 'mag_sys',
            'photometry',
            'photometry__instrument',
            'photometry__instrument__telescope',
        )
        .prefetch_related('data_quality', 'photometry__pis')
    )
    diff_images = _visible_diff_images(visible_photdata, transient_id)
    from YSE_App.collaboration_views import data_access_context

    dq = _clean_dq(request.GET.get('dq'))
    ctx = {
        'transient': transient_obj,
        'allphotdata': _apply_dq_filter(allphotdata, dq),
        'dq_filter': dq,
        'diff_images': diff_images,
    }
    ctx.update(data_access_context(request, transient_obj, kinds=('photometry',)))
    return render(
        request,
        'YSE_App/transient_detail_photometry_tables.html',
        ctx,
    )


@login_required
def transient_detail(request, slug):

    classical_resource_form = ClassicalResourceForm()
    too_resource_form = ToOResourceForm()
    automated_spectrum_form = AutomatedSpectrumRequest()
    
    transient_qs = Transient.objects.filter(slug=slug).select_related(
        'status', 'obs_group', 'host'
    ).prefetch_related('tags')
    alternate_transient = AlternateTransientNames.objects.filter(slug=slug).select_related(
        'transient'
    )
    if alternate_transient.exists() and not transient_qs.exists():
        alt = alternate_transient.first()
        return HttpResponseRedirect(
            reverse_lazy('transient_detail', kwargs={'slug': alt.transient.slug})
        )

    transient_matches = list(transient_qs[:2])
    defer_detail = _transient_detail_defer_enabled()
    obs = None
    if len(transient_matches) == 1:
        from django.utils import timezone

        transient_obj = transient_matches[0]
        from YSE_App.catalog_import.positions import position_note
        transient_obj.osc_position_note = position_note(transient_obj)
        transient_id = transient_obj.id
        from YSE_App.services.comments import transient_comment_queryset

        logs = list(
            transient_comment_queryset(transient_id, user=request.user)
        )

        alt_names = AlternateTransientNames.objects.filter(transient__pk=transient_id)

        if defer_detail:
            transient_followup_form = TransientFollowupForm(
                user=request.user,
                transient_id=transient_id,
            )
            transient_observation_task_form = TransientObservationTaskForm()
            classical_resource_form = ClassicalResourceForm()
            too_resource_form = ToOResourceForm()
            automated_spectrum_form = AutomatedSpectrumRequest()
        else:
            followup_form_ctx = _transient_followup_form_context(request, transient_obj)
            transient_followup_form = followup_form_ctx['transient_followup_form']
            transient_observation_task_form = followup_form_ctx['transient_observation_task_form']
            classical_resource_form = followup_form_ctx['classical_resource_form']
            too_resource_form = followup_form_ctx['too_resource_form']
            automated_spectrum_form = followup_form_ctx['automated_spectrum_form']

        spectrum_upload_form, spectrum_upload_retry = _spectrum_upload_form_for(request, transient_obj)

        # Status update properties (one query for all statuses)
        all_transient_statuses = list(TransientStatus.objects.all())
        status_by_name = {s.name: s for s in all_transient_statuses}
        transient_status_follow = status_by_name.get("Following")
        transient_status_watch = status_by_name.get("Watch")
        transient_status_interesting = status_by_name.get("Interesting")
        transient_status_ignore = status_by_name.get("Ignore")
        transient_comment_form = TransientCommentForm(
            user=request.user,
            transient_id=transient_id,
        )
        # Transient tag
        all_colors = WebAppColor.objects.all().select_related()
        all_transient_tags = TransientTag.objects.all().select_related()
        assigned_transient_tags = list(transient_obj.tags.all())
        has_gw_candidate_tag = any(att.name == 'GW Candidate' for att in assigned_transient_tags)

        # GW data only in shell when not deferring (else gw_fragment on tab click).
        gwcand, gwimages = None, None
        if not defer_detail and has_gw_candidate_tag:
            gwcand = GWCandidate.objects.filter(name=transient_obj.name).first()
            if gwcand:
                gwimages = list(
                    GWCandidateImage.objects.filter(
                        gw_candidate__name=gwcand.name
                    ).select_related('image_filter', 'image_filter__instrument')
                )

        followups = [] if defer_detail else _load_transient_followups(transient_id, request.user)

        hostdata = Host.objects.filter(pk=transient_obj.host_id).select_related()
        if hostdata:
            hostphotdata = view_utils.get_recent_phot_for_host(request.user, host_id=hostdata[0].id)
            transient_obj.hostdata = hostdata[0]

            ramin,ramax,decmin,decmax = getRADecBox(transient_obj.hostdata.ra,transient_obj.hostdata.dec,size=1/60.)
            
            transients_near_host = Transient.objects.filter(
                Q(ra__gt=ramin) & Q(ra__lt=ramax) &
                Q(dec__gt=decmin) & Q(dec__lt=decmax) & ~Q(name=transient_obj.name)).values_list('name',flat=True)
            transients_near_host = ','.join(transients_near_host)
        else:
            hostphotdata = None
            transients_near_host = None

        if hostphotdata: transient_obj.hostphotdata = hostphotdata

        if defer_detail:
            # Only photometry this user may see (same rule as the full branch).
            good_photdata = view_utils.get_all_phot_for_transient(
                request.user, transient_id
            ).filter(
                mag__isnull=False,
            ).filter(legacy_good('TransientPhotData')).select_related('band', 'mag_sys')
            lastphotdata = good_photdata.order_by('-obs_date').first()
            firstphotdata = view_utils.get_disc_mag_from_photdata(good_photdata)
            allphotdata = None
            obsnights = []
            too_resources = ToOResource.objects.none()
            spectra = TransientSpectrum.objects.none()
            diff_images_qs = TransientDiffImage.objects.none()
        else:
            visible_photdata = view_utils.get_all_phot_for_transient(request.user, transient_id)
            allphotdata = (
                visible_photdata
                .select_related(
                    'band__instrument', 'catalog_info',
                    'mag_sys',
                    'photometry',
                    'photometry__instrument',
                    'photometry__instrument__telescope',
                )
                .prefetch_related('data_quality', 'photometry__pis')
            )
            good_photdata = allphotdata.filter(legacy_good('TransientPhotData'))
            lastphotdata = (
                good_photdata.filter(mag__isnull=False).order_by('-obs_date').first()
            )
            firstphotdata = view_utils.get_disc_mag_from_photdata(good_photdata)
            obsnights = view_utils.get_obs_nights_happening_soon(request.user)
            too_resources = view_utils.get_too_resources(request.user)
            spectra = SpectraService.GetAuthorizedTransientSpectrum_ByUser_ByTransient(
                request.user, transient_id, includeBadData=True
            ).select_related('instrument', 'instrument__telescope').prefetch_related(
                'data_quality', 'pis'
            )
            diff_images_qs = _visible_diff_images(visible_photdata, transient_id)

        comment_cutoff = timezone.now() - datetime.timedelta(1)
        has_new_comment = any(
            log.modified_date > comment_cutoff for log in logs
        )
        
        date = datetime.datetime.now(tz=pytz.utc)

        context = {
            'transient':transient_obj,
            'followups':followups,
            'observing_nights': obsnights,
            'too_resource_list': too_resources.select_related(),
            'nowtime':date,  # shown as YYYYMMDD.ddd (#807)
            'transient_followup_form': transient_followup_form,
            'transient_observation_task_form': transient_observation_task_form,
            'transient_comment_form': transient_comment_form,
            'alt_names': alt_names,
            'all_transient_statuses': all_transient_statuses,
            'transient_status_follow': transient_status_follow,
            'transient_status_watch': transient_status_watch,
            'transient_status_ignore': transient_status_ignore,
            'transient_status_interesting': transient_status_interesting,
            'logs':logs,
            'all_transient_tags': all_transient_tags,
            'assigned_transient_tags': assigned_transient_tags,
            'all_colors': all_colors,
            'all_transient_spectra': spectra,
            'gw_candidate': gwcand,
            'gw_images': gwimages,
            'has_gw_candidate_tag': has_gw_candidate_tag,
            'spectrum_upload_form':spectrum_upload_form,
            'spectrum_upload_retry': spectrum_upload_retry,
            'diff_images': diff_images_qs,
            'classical_resource_form':classical_resource_form,
            'too_resource_form':too_resource_form,
            'new_comment':has_new_comment,
            'transients_near_host':transients_near_host,
            'transient_detail_defer': defer_detail,
        }
        if not defer_detail:
            # Facility-request panel (#300) is part of the follow-up tab when it is rendered inline.
            context.update({k: v for k, v in followup_form_ctx.items()
                            if k in ('facility_allocations', 'facility_requests')})

        if not defer_detail and transient_followup_form.fields["valid_start"].initial:
            context['followup_initial_dates'] = \
                (transient_followup_form.fields["valid_start"].initial.strftime('%m/%d/%Y %H:%M'),
                 transient_followup_form.fields["valid_stop"].initial.strftime('%m/%d/%Y %H:%M'))           
        
        # Stored photometry statistics (#268): peak, detections, rise/decay.
        # A transient the backfill has not reached yet gets its row computed
        # here, once, from its own photometry (#345); a failure renders the
        # block empty rather than failing the page.
        # Only from the photometry this user may see (#607).
        from YSE_App.services.photstat_visibility import visible_stat

        context['photstat'] = visible_stat(request.user, transient_obj.id)

        # "Working on this" interests box (#290) and the restricted-data hints (#293).
        from YSE_App.collaboration_views import collaboration_context
        from YSE_App.services import favorites as favorites_svc

        context.update(collaboration_context(request, transient_obj))
        # Star state for the header (#323): one aggregate query.
        context['is_favorite'], context['favorite_count'] = favorites_svc.favorite_state(request.user, transient_id)

        if lastphotdata and firstphotdata:
            context['recent_mag'] = format_magnitude_with_error(
                lastphotdata.mag, lastphotdata.mag_err
            )
            context['recent_filter'] = lastphotdata.band
            context['recent_magdate'] = lastphotdata.obs_date
            # Magnitude system as stored on the point (#832); None when not recorded.
            context['recent_mag_sys'] = lastphotdata.mag_sys
            context['first_mag'] = format_magnitude_with_error(
                firstphotdata.mag, firstphotdata.mag_err
            )
            context['first_filter'] = firstphotdata.band
            context['first_magdate'] = firstphotdata.obs_date
            context['first_mag_sys'] = firstphotdata.mag_sys
            if allphotdata is not None:
                dq = _clean_dq(request.GET.get('dq'))
                context['allphotdata'] = _apply_dq_filter(allphotdata, dq)
                context['dq_filter'] = dq
        if transient_obj.postage_stamp_file:
            context['qub_candidate'] = transient_obj.postage_stamp_file.split('/')[-1].split('_')[0]
            
        context['automated_spectrum_form'] = automated_spectrum_form

        finder_rel = view_utils.finder_chart_static_relpath(transient_obj.name)
        context['finder_chart_static'] = finder_rel
        context['has_finder_chart'] = view_utils.static_asset_available(finder_rel)

        # we need to add a submit to TNS button
        # for transients that don't have TNS names
        # - for now, this is only DECam transients
        if defer_detail:
            has_tns_submit = Log.objects.filter(
                transient_id=transient_id,
                comment__startswith='Submitted to TNS',
            ).exists()
            tns_sandbox_comment = Log.objects.filter(
                transient_id=transient_id,
                comment__startswith='TNS sandbox',
            ).order_by('-modified_date').values_list('comment', flat=True).first()
        else:
            has_tns_submit = any(
                log.comment and log.comment.startswith('Submitted to TNS')
                for log in logs
            )
            tns_sandbox_comment = next(
                (
                    log.comment
                    for log in logs
                    if log.comment and log.comment.startswith('TNS sandbox')
                ),
                None,
            )
        if (
            not has_tns_submit
            and '_cand' in transient_obj.name
            and 'DECAT' in [t.name for t in assigned_transient_tags]
        ):
            from YSE_App.util.submit_to_tns import user_may_submit_legacy_tns

            submit_to_tns = user_may_submit_legacy_tns(request.user)
        else:
            submit_to_tns = False
        context['submit_to_tns'] = submit_to_tns
        if tns_sandbox_comment:
            context['tns_sandbox_url'] = tns_sandbox_comment.split()[2]

        # "Report to TNS" dialog (#326): the sharing services this user may report through.
        from YSE_App.sharing_views import report_dialog_context

        context.update(report_dialog_context(request.user, transient_obj))

        # Preview layout (#856, #851) only for users with the UI preview on.
        from YSE_App.common.ui_preview import ui_preview_enabled

        if ui_preview_enabled(request):
            template_name = 'YSE_App/transient_detail_v2.html'
            # Opened from a list (#850): "4 of 23", previous/next and back to the list.
            from YSE_App.list_context import list_step_context

            context['list_step'] = list_step_context(request, transient_obj)
        else:
            template_name = 'YSE_App/transient_detail.html'
        return render(request, template_name, context)

    else:
        raise Http404('Transient not found')


@login_required
def comments_fragment(request, slug):
    """Partial HTML for transient comment thread (polling refresh)."""
    from YSE_App.forms import TransientCommentForm
    from YSE_App.services.comments import transient_comment_queryset

    transient = get_object_or_404(Transient, slug=slug)
    logs = list(transient_comment_queryset(transient.id, user=request.user))
    from django.utils import timezone as dj_timezone

    comment_cutoff = dj_timezone.now() - datetime.timedelta(days=1)
    has_new_comment = any(log.modified_date > comment_cutoff for log in logs)
    form = TransientCommentForm(
        user=request.user,
        transient_id=transient.id,
        initial={"transient": transient.id},
    )
    return render(
        request,
        "YSE_App/transient_detail/comments_panel.html",
        {
            "transient": transient,
            "logs": logs,
            "transient_comment_form": form,
            "new_comment": has_new_comment,
        },
    )


@login_required
def transient_edit(request, transient_id=None):
    # if this is a POST request we need to process the form data
    if request.method == 'POST':
        # create a form instance and populate it with data from the request:
        form = TransientForm(request.POST)
        # check whether it's valid:
        if form.is_valid():
            # process the data in form.cleaned_data as required
            # ...
            # redirect to a new URL:
            return HttpResponseRedirect('/thanks/')

    # if a GET (or any other method) we'll create a blank form
    else:
        form = TransientForm()

    return render(request, 'YSE_App/transient_edit.html', {'form': form})


from wsgiref.util import FileWrapper
@csrf_exempt
@login_or_basic_auth_required
def download_data(request, slug):

    if 'HTTP_AUTHORIZATION' in request.META.keys():
        auth_method, credentials = request.META['HTTP_AUTHORIZATION'].split(' ', 1)
        credentials = base64.b64decode(credentials.strip()).decode('utf-8')
        username, password = credentials.split(':', 1)
        user = auth.authenticate(username=username, password=password)
    else:
        user = request.user
        
    # Streamed (#929): the body is built one set / point / spectrum at a time and is byte-for-byte
    # the JSON this view used to return. Access is decided by the same per-point and per-spectrum calls.
    from YSE_App.services import download_stream

    transient = Transient.objects.filter(slug=slug)
    transient_id = transient[0].id  # a missing slug fails here, as before, before any byte is sent
    authorized_phot = list(PhotometryService.GetAuthorizedTransientPhotometry_ByUser_ByTransient(user, transient_id))
    authorized_spectra = list(SpectraService.GetAuthorizedTransientSpectrum_ByUser_ByTransient(user, transient_id, includeBadData=True))
    array_ids = set()
    if authorized_spectra:
        array_ids = set(TransientSpectrumArrays.objects.filter(
            spectrum_id__in=[s.id for s in authorized_spectra]).values_list('spectrum_id', flat=True))

    chunks = download_stream.data_json_chunks(user, transient, authorized_phot, authorized_spectra, array_ids)
    response = StreamingHttpResponse(download_stream.buffered(chunks), content_type='application/json')
    response['Content-Disposition'] = 'attachment; filename=%s' % '%s_data.json'%slug
    return response

# Legend of the SNANA photometry export header (#813). The header keys stay the upper-case
# field names older exports used (``# RA: ...``), so existing parsers keep working; the fields
# exported are those of ``services.visibility.EXPORT_TRANSIENT_HEADER_ALLOWLIST``.
SNANA_HEADER_LEGEND = {
    'name': 'transient name',
    'slug': 'URL name of the transient',
    'ra': 'right ascension (deg)',
    'dec': 'declination (deg)',
    'disc_date': 'discovery date (UTC)',
    'status': 'transient status',
    'obs_group': 'observation group',
    'mw_ebv': 'Milky Way E(B-V) (mag)',
    'redshift': 'redshift',
    'redshift_err': 'redshift uncertainty',
    'redshift_source': 'source of the redshift',
    'non_detect_date': 'date of the last non-detection (UTC)',
    'non_detect_limit': 'limiting magnitude of the last non-detection (mag)',
    'non_detect_band': 'band of the last non-detection',
    'TNS_spec_class': 'TNS spectroscopic class',
}


def snana_header_comment_lines(fields):
    """Legend block, then ``# KEY: value`` lines for the transient's exportable metadata.

    Keys and their order are as in older exports (upper-case field names in model order),
    limited to ``EXPORT_TRANSIENT_HEADER_ALLOWLIST``. Legend lines contain no colon so
    ``KEY: value`` parsers do not read them as header keys.
    """
    from YSE_App.services.visibility import EXPORT_TRANSIENT_HEADER_ALLOWLIST

    keys = [k for k in fields if k in EXPORT_TRANSIENT_HEADER_ALLOWLIST]
    lines = ['# Header keys (legend)\n']
    for k in keys:
        lines.append('#   %s = %s\n' % (k.upper(), SNANA_HEADER_LEGEND.get(k, k.replace('_', ' '))))
    lines.extend('# %s: %s\n' % (k.upper(), fields[k]) for k in keys)
    return ''.join(lines)


# Readable header of each spectrum CSV in the spectra zip (#813): (attribute, label).
SPECTRUM_HEADER_FIELDS = (
    ('obs_date', 'Observation date (UTC)'), ('ra', 'RA (deg)'), ('dec', 'Dec (deg)'),
    ('spec_phase', 'Phase (days)'), ('redshift', 'Redshift'), ('redshift_err', 'Redshift error'),
    ('redshift_quality', 'Redshift quality'), ('reference', 'Reference'),
    ('wavelength_medium', 'Wavelength medium'), ('host_subtraction', 'Host subtraction'),
    ('quality_mask', 'Quality mask'), ('spectrum_notes', 'Notes'),
)


def spectrum_header_comment_lines(spectrum):
    """``# Label: value`` lines for one spectrum: instrument, group, flux unit and the fields above (no database ids)."""
    lines = ['# Instrument: %s\n' % spectrum.instrument.name,
             '# Observation group: %s\n' % spectrum.obs_group.name]
    for attr, label in SPECTRUM_HEADER_FIELDS:
        value = getattr(spectrum, attr, None)
        if value is None or value == '':
            continue
        display = getattr(spectrum, 'get_%s_display' % attr, None)
        if attr == 'obs_date':
            from YSE_App.common.utc_dates import utc_day
            value = utc_day(value)  # YYYYMMDD.ddd (#807)
        elif display is not None:
            value = display()  # choice label, e.g. "Vacuum"
        lines.append('# %s: %s\n' % (label, str(value).replace('\n', ' ')))
    if spectrum.unit_id is not None:
        lines.append('# Flux unit: %s\n' % spectrum.unit.name)
    return ''.join(lines)


def spectrum_csv_name(transient_name, spectrum):
    """File name of one spectrum in a spectra zip: ``<transient>-<instrument>-<YYYY-MM-DD>.csv``."""
    return '%s-%s-%s.csv' % (transient_name, spectrum.instrument.name, spectrum.obs_date.isoformat().split('T')[0])


def spectrum_csv_content(spectrum, arrays):
    """One spectrum's CSV in the spectra zip: header comment lines, then ``wavelength,flux,fluxerr`` rows.

    ``arrays`` is ``(wavelength, flux, flux_err or None)`` from ``spectrum_arrays.arrays_for``. A pixel
    without a usable error (none, zero or NaN) gets -99.
    """
    wave, flux, err = arrays
    lines = [spectrum_header_comment_lines(spectrum), "\n", "wavelength,flux,fluxerr\n"]
    linefmt = "%.3f,%8.5e,%8.5e\n"
    for i in range(wave.size):
        e = err[i] if err is not None else np.nan
        lines.append(linefmt % (wave[i], flux[i], e if (np.isfinite(e) and e) else -99))
    return "".join(lines)


@csrf_exempt
@login_or_basic_auth_required
def download_photometry(request, slug):

    if 'HTTP_AUTHORIZATION' in request.META.keys():
        auth_method, credentials = request.META['HTTP_AUTHORIZATION'].split(' ', 1)
        credentials = base64.b64decode(credentials.strip()).decode('utf-8')
        username, password = credentials.split(':', 1)
        user = auth.authenticate(username=username, password=password)
    else:
        user = request.user

        
    # Streamed (#929): same text as before, written one point at a time; the per-point service call
    # decides which points of each visible set are included.
    from YSE_App.services import download_stream

    transient = Transient.objects.filter(slug=slug)
    transient_fields = download_stream.serialized(transient)[0]['fields']
    header = snana_header_comment_lines(transient_fields)

    authorized_phot = list(PhotometryService.GetAuthorizedTransientPhotometry_ByUser_ByTransient(user, transient[0].id))
    phot_sets = []
    for p, head in zip(authorized_phot, download_stream.serialized(authorized_phot)):
        telescope = head['fields']['instrument'].split(' - ')[0]
        instrument = head['fields']['instrument'].split(' - ')[1]
        phot_sets.append((p.id, telescope.replace(' ','_'), instrument.replace(' ','_')))

    chunks = download_stream.snana_chunks(user, header, phot_sets)
    response = StreamingHttpResponse(download_stream.buffered(chunks), content_type='text/plain')
    response['Content-Disposition'] = 'attachment; filename=%s' % '%s_data.snana.txt'%slug

    return response

def bulk_photometry_zip_response(user, transients, options=None):
    """Zip of one photometry CSV per transient, limited to what ``user`` may see (shared with the search page, #284).

    ``options`` (``services.download_options.PhotometryOptions``, #848) narrows the points: date or
    phase range, bands, data-quality flags. Without it the output is as before.
    """
    s = BytesIO()
    archive = zipfile.ZipFile(s, 'w', zipfile.ZIP_DEFLATED)
    skipped = []  # (transient name, MJD, band, reason) for README.txt (#809)
    if options is not None and not options.active:
        options = None
    n_left_out = 0
    for transient in transients:
        
        content = ""
        native = []
        epoch = None
        if options is not None and options.phase_range:
            from YSE_App.services.download_options import transient_reference
            epoch = transient_reference(transient, options.reference)

        data = {transient.name:{'transient':{},'host':{},'photometry':{},'spectra':{}}}
        data[transient.name]['transient'] = json.loads(serializers.serialize("json", Transient.objects.filter(name=transient.name), use_natural_foreign_keys=True))
        from YSE_App.services.visibility import redact_transient_export_header_fields

        header_fields = redact_transient_export_header_fields(
            data[transient.name]['transient'][0]['fields']
        )
        for k in header_fields.keys():
            content += "# %s: %s\n"%(k.upper(),header_fields[k])

        content += "\n"
        content += "MJD,FLT,FLUXCAL,FLUXCALERR,MAG,MAGERR,MAGSYS,TELESCOPE,INSTRUMENT,DQ\n"
        linefmt =  "%.3f,%s,%.3f,%.3f,%.3f,%.3f,%s,%s,%s,%s\n"


        # Get photometry by user & transient
        authorized_phot = PhotometryService.GetAuthorizedTransientPhotometry_ByUser_ByTransient(user, transient.id)
        if len(authorized_phot):
            data[transient.name]['photometry'] = json.loads(serializers.serialize("json", authorized_phot,use_natural_foreign_keys=True))

            # Get data points
            for p,pd in zip(authorized_phot,range(len(data[transient.name]['photometry']))):

                telescope = data[transient.name]['photometry'][pd]['fields']['instrument'].split(' - ')[0]
                instrument = data[transient.name]['photometry'][pd]['fields']['instrument'].split(' - ')[1]

                photdata = PhotometryService.GetAuthorizedTransientPhotData_ByPhotometry(user, p.id, includeBadData=True).order_by('obs_date')
                from YSE_App.services.download_stream import serialized_rows
                data[transient.name]['photometry'][pd]['data'] = serialized_rows(photdata.select_related('catalog_info', 'photometry'))

                for d in data[transient.name]['photometry'][pd]['data']:
                    mjd = date_to_mjd(d['fields']['obs_date'])
                    # Data-quality flags by name; ";" because the file is comma-separated.
                    data_quality = ';'.join(str(q) for q in (d['fields'].get('data_quality') or []))
                    if options is not None:
                        from YSE_App.services.spectral_phase import phase_days
                        phase = phase_days(mjd, epoch[0], epoch[1]) if epoch is not None else None
                        if not options.keeps(mjd, d['fields']['band'].split(' - ')[-1], data_quality, phase):
                            n_left_out += 1
                            continue
                    osc = d['fields'].get('osc')
                    if osc:
                        from YSE_App.services.catalog_photometry import fluxcal

                        native.append(json.dumps(dict(osc, mjd=mjd, magnitude=d['fields']['mag'],
                                                      telescope=telescope, instrument=instrument, band=d['fields']['band'],
                                                      mag_err=d['fields']['mag_err'])))
                        pair = fluxcal(d['fields']['mag'], d['fields']['mag_err'])
                        if pair and not osc.get('limit'):
                            content += linefmt % (
                                mjd, d['fields']['band'].split(' - ')[-1], *pair, d['fields']['mag'],
                                d['fields']['mag_err'] or 0, d['fields']['mag_sys'], telescope, instrument, data_quality)
                        continue
                    if d['fields']['flux'] and d['fields']['flux_zero_point'] and not d['fields']['mag']:
                        if d['fields']['flux_err']: flux_err = d['fields']['flux_err']
                        else: flux_err = 0

                        flux = d['fields']['flux']*10**(0.4*(d['fields']['flux_zero_point']-27.5))
                        flux_err = flux_err*10**(0.4*(d['fields']['flux_zero_point']-27.5))
                        mag = -2.5*np.log10(flux)+27.5
                        mag_err = 2.5/np.log(10)*flux_err/flux

                        content += linefmt%(
                            mjd,d['fields']['band'].split(' - ')[1],flux,flux_err,mag,mag_err,d['fields']['mag_sys'],telescope,instrument,data_quality)

                    elif not d['fields']['flux'] and d['fields']['mag']:
                        if d['fields']['mag_err']: mag_err = d['fields']['mag_err']
                        else: mag_err = 0

                        flux = 10**(-0.4*(d['fields']['mag']-27.5))
                        flux_err = 0.4*np.log(10)*flux*mag_err

                        content += linefmt%(
                            mjd,d['fields']['band'].split(' - ')[1],flux,flux_err,d['fields']['mag'],mag_err,d['fields']['mag_sys'],telescope,instrument,data_quality)

                    elif d['fields']['flux'] and d['fields']['flux_zero_point'] and d['fields']['mag']:
                        if d['fields']['flux_err']: flux_err = d['fields']['flux_err']
                        else: flux_err = 0
                        if d['fields']['mag_err']: mag_err = d['fields']['mag_err']
                        else: mag_err = 0

                        flux = d['fields']['flux']*10**(0.4*(d['fields']['flux_zero_point']-27.5))
                        flux_err = flux_err*10**(0.4*(d['fields']['flux_zero_point']-27.5))

                        content += linefmt%(
                            mjd,d['fields']['band'].split(' - ')[1],flux,flux_err,d['fields']['mag'],mag_err,d['fields']['mag_sys'],telescope,instrument,data_quality)

                    else:
                        # Same points as before (#809); the reason says what is missing.
                        if d['fields']['flux'] and not d['fields']['flux_zero_point']:
                            if d['fields']['mag']:
                                reason = 'flux without a flux zero point (magnitude present but not used with flux)'
                            else:
                                reason = 'flux without a flux zero point and no magnitude'
                        else:
                            reason = 'no flux and no magnitude'
                        skipped.append((transient.name, mjd, d['fields']['band'].split(' - ')[-1], reason))

        archive.writestr('%s.csv'%transient.name,content)
        if native:
            archive.writestr('%s.osc.jsonl' % transient.name, '\n'.join(native) + '\n')

    readme = [
        'YSE-PZ bulk photometry export',
        '',
        'One CSV per transient. Columns: MJD, FLT, FLUXCAL, FLUXCALERR, MAG, MAGERR, MAGSYS, TELESCOPE,',
        'INSTRUMENT, DQ. FLUXCAL is in units with zero point 27.5. DQ lists the data-quality flags set on',
        'the point, separated by ";" (empty: none). Flagged points are included, not removed.',
        '',
        'Points skipped (no usable flux, or flux without a flux zero point): %d' % len(skipped),
    ]
    for name, mjd, band, reason in skipped:
        readme.append('%s  MJD %.3f  %s  %s' % (name, mjd, band, reason))
    if options is not None:
        readme += ['', 'Download options (points outside them are left out: %d)' % n_left_out]
        readme += ['  ' + line for line in options.describe()]
    archive.writestr('README.txt', '\n'.join(readme) + '\n')
    archive.close()
    response = HttpResponse(s.getvalue(), content_type='application/x-zip-compressed')
    response['Content-Disposition'] = 'attachment; filename=YSEPZ_transient_photometry.zip'
    return response

def _bulk_photometry_query_transients(user, query):
    """Transients of a saved Explorer query that ``user`` may list."""
    try:
        names = run_explorer_query_cached(query, user=user if user is not None else AnonymousUser())
    except PageQueryRefused:
        raise Http404('Invalid Query')
    transients = Transient.objects.filter(name__in=names).order_by('-disc_date')
    return filter_listed_transients(user, transients)


@csrf_exempt
@login_or_basic_auth_required
def download_bulk_photometry_by_id(request, query_id):
    """Bulk photometry zip of a saved query identified by its id, so any title works (#810)."""
    if 'HTTP_AUTHORIZATION' in request.META.keys():
        auth_method, credentials = request.META['HTTP_AUTHORIZATION'].split(' ', 1)
        credentials = base64.b64decode(credentials.strip()).decode('utf-8')
        username, password = credentials.split(':', 1)
        user = auth.authenticate(username=username, password=password)
    else:
        user = request.user

    query = Query.objects.filter(pk=query_id).first()
    if query is None:
        raise Http404('Invalid Query')
    return bulk_photometry_zip_response(user, _bulk_photometry_query_transients(user, query))


@csrf_exempt
@login_or_basic_auth_required
def download_bulk_photometry(request, query_title):

    if 'HTTP_AUTHORIZATION' in request.META.keys():
        auth_method, credentials = request.META['HTTP_AUTHORIZATION'].split(' ', 1)
        credentials = base64.b64decode(credentials.strip()).decode('utf-8')
        username, password = credentials.split(':', 1)
        user = auth.authenticate(username=username, password=password)
    else:
        user = request.user


    query = Query.objects.filter(title=unquote(query_title))
    if len(query):
        transients = _bulk_photometry_query_transients(user, query[0])

    elif query_title in yse_python_queries.python_query_reg.all:
        transients = yse_python_queries.run_python_query(query_title, user)
        transients = filter_listed_transients(user, transients)
    else:
        raise Http404('Invalid Query')

    return bulk_photometry_zip_response(user, transients)

@csrf_exempt
@login_or_basic_auth_required
def download_spectra(request, slug):

    if 'HTTP_AUTHORIZATION' in request.META.keys():
        auth_method, credentials = request.META['HTTP_AUTHORIZATION'].split(' ', 1)
        credentials = base64.b64decode(credentials.strip()).decode('utf-8')
        username, password = credentials.split(':', 1)
        user = auth.authenticate(username=username, password=password)
    else:
        user = request.user


    transient = Transient.objects.get(slug=slug)
    
    st = BytesIO()
    archive = zipfile.ZipFile(st, 'w', zipfile.ZIP_DEFLATED)
    authorized_spectra = SpectraService.GetAuthorizedTransientSpectrum_ByUser_ByTransient(user, transient.id, includeBadData=True)
    # "Download selected" on the Spectra tab (#812): ?ids=1,2 narrows the authorized set; never widens it.
    if request.GET.get('ids'):
        selected_ids = [int(i) for i in request.GET['ids'].split(',') if i.strip().isdigit()]
        authorized_spectra = authorized_spectra.filter(id__in=selected_ids)
    if len(authorized_spectra):
        # Pixels from arrays rows or TransientSpecData rows (#891), only for the authorized spectra.
        from YSE_App.common import spectrum_arrays
        authorized_spectra = list(authorized_spectra)
        pixels = spectrum_arrays.arrays_for([s.id for s in authorized_spectra])

        for s in authorized_spectra:
            if s.id in pixels:
                archive.writestr(spectrum_csv_name(transient.name, s), spectrum_csv_content(s, pixels[s.id]))

    archive.close()
    response = HttpResponse(st.getvalue(), content_type='application/x-zip-compressed')
    response['Content-Disposition'] = 'attachment; filename=%s_spectra.zip'%transient.name
    return response

def _parse_spectrum_file(uploaded):
    """``[(wavelength, flux[, flux_err]), ...]`` from an uploaded ASCII spectrum (#898).

    Columns are separated by whitespace or commas; ``#`` lines and blank lines are skipped. Raises
    ValueError naming the first bad line, before anything is written.
    """
    pixels = []
    for number, raw in enumerate(uploaded, start=1):
        line = raw.decode('utf-8', errors='replace').strip() if isinstance(raw, bytes) else str(raw).strip()
        if not line or line.startswith('#'):
            continue
        values = [v for v in (line.split(',') if ',' in line else line.split())]
        values = [v.strip() for v in values if v.strip()]
        if len(values) not in (2, 3):
            raise ValueError('line %d has %d columns; expected wavelength, flux and optionally its error'
                             % (number, len(values)))
        try:
            pixels.append(tuple(float(v) for v in values))
        except ValueError:
            raise ValueError('line %d is not numbers: %s' % (number, line[:80]))
    if not pixels:
        raise ValueError('the file has no data lines')
    return pixels


def _upload_form_errors(form) -> str:
    parts = []
    for name, errors in form.errors.items():
        field = form.fields.get(name)
        label = (field.label if field is not None and field.label else name.replace('_', ' ')).capitalize()
        parts.append('%s: %s' % (label, ' '.join(str(e) for e in errors)))
    return '; '.join(parts)


# After a failed upload the entered values (all but the file) come back on the transient page (#902).
_UPLOAD_RETRY_KEY = 'spectrum_upload_retry'
_UPLOAD_RETRY_FIELDS = ('instrument', 'obs_group', 'obs_date', 'spec_phase', 'data_quality', 'reference')
_UPLOAD_RETRY_LISTS = ('permissions', 'pis')


def _remember_failed_upload(request, transient_id):
    """Keep the submitted values in the session for the next view of that transient's page.

    Only for browser sessions: scripts posting with HTTP basic auth get no session row.
    """
    if 'HTTP_AUTHORIZATION' in request.META or not request.user.is_authenticated:
        return
    values = {name: str(request.POST.get(name) or '')[:512] for name in _UPLOAD_RETRY_FIELDS}
    for name in _UPLOAD_RETRY_LISTS:
        values[name] = [str(v)[:512] for v in request.POST.getlist(name)[:200]]
    # datetime-local only shows YYYY-MM-DDTHH:MM[:SS]; the form also accepts a space separator.
    values['obs_date'] = values['obs_date'].strip().replace(' ', 'T', 1)
    request.session[_UPLOAD_RETRY_KEY] = {'transient': transient_id, 'values': values}


def _spectrum_upload_form_for(request, transient):
    """``(form, retried)``: the upload form, filled in again after a failed upload of this transient."""
    retry = request.session.pop(_UPLOAD_RETRY_KEY, None) if hasattr(request, 'session') else None
    if isinstance(retry, dict) and retry.get('transient') == transient.id:
        values = {k: v for k, v in (retry.get('values') or {}).items() if v not in ('', [], None)}
        return SpectrumUploadForm(initial=values), True
    return SpectrumUploadForm(), False


@csrf_exempt
@login_or_basic_auth_required
def upload_spectrum(request):
    """The spectrum upload form of the transient page (summary tab).

    A failed upload goes back to the transient's page with the reason (#898); nothing is written
    unless the form and the file are both good.
    """
    from django.contrib import messages

    if request.method == 'POST':
        form = SpectrumUploadForm(request.POST, request.FILES)
        transient_id = str(request.POST.get('transient') or '')
        back = Transient.objects.filter(pk=int(transient_id)).first() if transient_id.isdigit() else None
        if form.is_valid():
            try:
                pixels = _parse_spectrum_file(request.FILES['filename'])
            except ValueError as exc:
                form.add_error('filename', str(exc))
        if form.is_valid():
            transient = Transient.objects.filter(id=form.data['transient'])[0]
            tspec = TransientSpectrum.objects.filter(transient=transient).\
                filter(instrument=form.data['instrument']).\
                filter(obs_group=form.data['obs_group']).\
                filter(obs_date=form.cleaned_data['obs_date'])

            # Group-membership and ownership checks (flag-gated, YSE_App.common.authz).
            from YSE_App.common.authz import upload_denial
            denial = upload_denial(
                request.user, form.cleaned_data.get('permissions') or [], list(tspec[:1]))
            if denial:
                return HttpResponseForbidden(denial)

            specdict = {'transient':transient,'ra':form.data['ra'],
                        'dec':form.data['dec'],'obs_date':form.cleaned_data['obs_date'],
                        'obs_group':ObservationGroup.objects.filter(id=form.data['obs_group'])[0],
                        'instrument':Instrument.objects.filter(id=form.data['instrument'])[0],
                        'created_by':request.user,'modified_by':request.user}
            
            if form.data['spec_phase']:
                specdict['spec_phase'] = form.data['spec_phase']
            #if form.data['data_quality']:
            #    specdict['data_quality'] = DataQuality.objects.get(pk=form.data['data_quality'])
            if not len(tspec):
                tspec = TransientSpectrum.objects.create(**specdict)
                if form.data.get('data_quality'):
                    tspec.data_quality.add(DataQuality.objects.get(pk=form.data['data_quality']))
            else:
                tspec.update(**specdict)
                tspec = tspec[0]
            tspec.save()
            # Reference (#646): stored on a new spectrum; an existing one keeps its own.
            from YSE_App.data_utils import apply_upload_reference
            apply_upload_reference(tspec, form.cleaned_data.get('reference'))

            if form.cleaned_data.get('permissions'):
                for p in form.cleaned_data['permissions']:
                    tspec.groups.add(Group.objects.filter(name=p)[0])
                tspec.save()

            # PIs (#446): an upload that names PIs sets them; one that names none keeps any already set.
            if form.cleaned_data.get('pis'):
                tspec.pis.set(form.cleaned_data['pis'])

            # replaces any old pixels; stored as arrays (#492)
            from YSE_App.common import spectrum_arrays
            n = spectrum_arrays.write_pixels(tspec, pixels, user=request.user)
            messages.success(request, 'Spectrum uploaded (%d pixels).' % n)
            return redirect('transient_detail', slug=transient.slug)
        if back is not None:
            _remember_failed_upload(request, back.id)
            messages.error(request, 'Spectrum not uploaded. %s' % _upload_form_errors(form))
            return redirect('transient_detail', slug=back.slug)
        return render(request, 'YSE_App/spectrum_upload_page.html', {'errors': _upload_form_errors(form)}, status=400)
    return render(request, 'YSE_App/spectrum_upload_page.html', {'errors': ''})

@csrf_exempt
@login_or_basic_auth_required
def change_status_for_query(request, query_id, status_id):
    """Set every transient a saved dashboard query selects to one status (#398).

    One UPDATE instead of save() per transient: on a large query (Auto Ignore)
    the per-row saves -- galactic coordinates, audit log, auto-publish rules --
    ran for minutes until the request timed out. The auto-publisher's periodic
    sweep still evaluates the changed transients. Answers JSON with the count;
    the old redirect was re-sent by the browser as a PATCH to the dashboard.
    """
    q = get_object_or_404(UserQuery, pk=query_id)
    if request.user.is_authenticated:
        if q.user_id != request.user.id and not request.user.is_staff:
            return JsonResponse({'msg': 'error: that saved query belongs to another user'}, status=403)
        acting_user = request.user
    else:
        # HTTP basic auth (scripts): the decorator checked the credentials but does
        # not log the caller in, so keep the old behaviour and credit the query owner.
        acting_user = q.user
    new_status = get_object_or_404(TransientStatus, pk=status_id)

    if q.query:
        try:
            transients = Transient.objects.filter(name__in=run_explorer_query_cached(q.query, user=acting_user))
        except PageQueryRefused as exc:
            return JsonResponse({'msg': 'error: this saved query may not be used here (%s); no status changed' % exc},
                                status=403)
        except Exception as exc:  # noqa: BLE001 - saved SQL can fail or time out
            logger.exception('change_status_for_query: query %s failed', query_id)
            return JsonResponse({'msg': 'error: the saved query failed (%s); no status changed' % type(exc).__name__},
                                status=502)
    elif q.python_query:
        try:
            transients = yse_python_queries.run_python_query(q.python_query, acting_user)
        except KeyError:
            raise Http404('Invalid Query')
    else:
        transients = Transient.objects.none()

    from django.utils import timezone

    pks = list(transients.values_list('pk', flat=True))
    n_changed = Transient.objects.filter(pk__in=pks).exclude(status=new_status).update(
        status=new_status, modified_by=acting_user, modified_date=timezone.now())

    return JsonResponse({
        'msg': 'success: %d of %d transients changed to %s' % (n_changed, len(pks), new_status.name),
        'n_changed': n_changed,
        'n_selected': len(pks),
    })

def _followup_tab_redirect(slug):
    return HttpResponseRedirect(
        reverse_lazy('transient_detail', kwargs={'slug': slug}) + '#followup_tab'
    )


@login_required
def delete_followup(request,followup_id):
    """Delete a parent follow-up, or only withdraw the caller's own requests.

    Several people can request the same object for the same night, so a
    non-staff user whose parent also carries other people's requests only
    removes their own child rows; the parent and everyone else's stay.
    """
    from YSE_App.services.followup_requests import recompute_parent_priority

    followup = get_object_or_404(TransientFollowup,pk=followup_id)
    slug = followup.transient.slug
    others = followup.requests.exclude(requestor=request.user).exists()
    if others and not request.user.is_staff:
        followup.requests.filter(requestor=request.user).delete()
        recompute_parent_priority(followup)
    else:
        followup.delete()
    return _followup_tab_redirect(slug)


@login_required
def delete_followup_request(request, request_id):
    """Delete one TransientFollowupRequest (own only unless staff).

    The parent follow-up is deleted once its last request is gone;
    otherwise its consolidated priority is recomputed.
    """
    from django.core.exceptions import PermissionDenied
    from YSE_App.services.followup_requests import recompute_parent_priority

    child = get_object_or_404(
        TransientFollowupRequest.objects.select_related('followup__transient'),
        pk=request_id,
    )
    if child.requestor_id != request.user.id and not request.user.is_staff:
        raise PermissionDenied('You can only delete your own follow-up requests.')
    parent = child.followup
    slug = parent.transient.slug
    child.delete()
    if parent.requests.exists():
        recompute_parent_priority(parent)
    else:
        parent.delete()
    return _followup_tab_redirect(slug)
    
SEARCH_PER_PAGE_CHOICES = (25, 50, 100, 200)
#: Request header of the facet sidebar's partial reload (#842, UI preview only).
SEARCH_PARTIAL_HEADER = 'X-YSE-Partial'


def search_results_queryset(user=None):
    """Base queryset for the search page: the dashboard annotations plus the FKs the table shows.

    With ``user``, only the objects that user may see listed (#607).
    """
    qs = Transient.objects.all()
    if user is not None:
        qs = filter_listed_transients(user, qs)
    return annotate_dashboard_transient_fields(
        qs.select_related('best_spec_class').order_by('-disc_date', '-pk')
    )


def build_search_table(request, params=None):
    """``(filterset, table, per_page)`` for the search page: filtered, sorted and paginated from ``request.GET``.

    Shared by the search page and the transient page's list stepping (#850), so both
    see the same rows in the same order.
    """
    from YSE_App.filters.transient_search import TransientSearchFilterSet, quick_search_params
    from .table_utils import SearchTransientTable

    if params is None:
        params = quick_search_params(request.GET)
    filterset = TransientSearchFilterSet(params, queryset=search_results_queryset(request.user),
                                         request=request)
    cone = filterset.cone

    try:
        per_page = int(params.get('per_page', SEARCH_PER_PAGE_CHOICES[0]))
    except (TypeError, ValueError):
        per_page = SEARCH_PER_PAGE_CHOICES[0]
    if per_page not in SEARCH_PER_PAGE_CHOICES:
        per_page = SEARCH_PER_PAGE_CHOICES[0]

    excluded = () if cone else ('separation',)
    if not filterset.uses_gal_b:
        excluded = excluded + ('gal_b',)
    annotation_column = filterset.annotation_column_spec
    if annotation_column is None:
        excluded = excluded + ('annotation_value',)
    table = SearchTransientTable(filterset.qs, prefix='', exclude=excluded)
    if annotation_column is not None:
        table.columns['annotation_value'].column.verbose_name = filterset.annotation_column_label
    RequestConfig(request, paginate={'per_page': per_page}).configure(table)
    return filterset, table, per_page


@method_decorator(login_required, name='dispatch')
class SearchResultsView(TemplateView):
    """``/search/``: the shared ``TransientSearchFilterSet`` as a form over a sortable table (#284).

    The query string is the whole state (filters, ``sort``, ``page``,
    ``per_page``), so a URL reproduces a search. The header box's ``q`` is
    expanded by ``quick_search_params`` (a name, or coordinates for a cone),
    as before. Results are one query per page (bounding box + EXISTS
    subqueries, the dashboard's recent-photometry annotations, the stat-row
    LEFT JOIN) plus the paginator's COUNT and the form's choice lists.
    """

    template_name = 'YSE_App/search_results.html'

    def get_context_data(self, **kwargs):
        from YSE_App.filters.transient_search import FIELD_GROUPS, quick_search_params

        context = super().get_context_data(**kwargs)
        params = quick_search_params(self.request.GET)
        filterset, table, per_page = build_search_table(self.request, params)
        cone = filterset.cone

        from YSE_App.common.ui_preview import ui_preview_enabled

        preview = ui_preview_enabled(self.request)
        # The spectral-phase filters (#848) are part of the new layout preview.
        shown_groups = [(title, names) for title, names in FIELD_GROUPS if preview or title not in PREVIEW_FIELD_GROUPS]
        visible = {name for _, names in shown_groups for name in names}
        form = filterset.form
        groups = []
        counts = filterset.group_counts()
        for title, names in shown_groups:
            groups.append({
                'title': title,
                'key': title.lower(),
                'fields': [form[name] for name in names],
                'active': counts.get(title, 0),
            })
        # Parameters the form does not render (legacy API names, ``q``) travel
        # as hidden inputs so a resubmitted form keeps them; ``page`` resets.
        carried = [
            (key, value)
            for key in params
            for value in params.getlist(key)
            if key not in visible and key not in ('page', 'per_page', 'ordering', 'q') and value != ''
        ]
        chips = []
        for name, label, value in filterset.active_filters():
            without = params.copy()
            without.pop(name, None)
            without.pop('page', None)
            chips.append({'name': name, 'label': label, 'value': value, 'remove_url': '?' + without.urlencode()})

        context.update({
            'filterset': filterset,
            'filter_groups': groups,
            'ordering_field': form['ordering'],
            'carried_params': carried,
            'active_chips': chips,
            'cone': cone,
            'annotation_column': filterset.annotation_column_label,
            'table': table,
            'result_count': table.page.paginator.count if hasattr(table, 'page') else None,
            'per_page': per_page,
            'per_page_choices': SEARCH_PER_PAGE_CHOICES,
            'all_transient_statuses': TransientStatus.objects.order_by('name'),
            'api_url': '%s?%s' % (reverse('transient-list'), params.urlencode()) if params else reverse('transient-list'),
            'bulk_params': self._bulk_params(params),
            'export_url': '%s?%s' % (reverse('search_export_csv'), self._bulk_params(params)),
            'bulk_result': self.request.GET.get('bulk_result') or None,
            'all_transient_tags': TransientTag.objects.order_by('name'),
        })
        context.update(self._save_search_context(params, filterset))
        # Backwards-compatible name used by older templates/tests.
        context['transient_search_results'] = (table, 'Search Results', 'Search Results', filterset)
        context['obs_tonight'] = self._obs_tonight_context(filterset, context['result_count'])
        context['selection_save'] = self._selection_save_context(filterset)
        context['search_facets'] = self._facets_context(filterset, params)
        context['rule_builder'] = self._rule_builder_context(params)
        context['download_menu'] = self._download_menu_context(params, preview)
        return context

    def _download_menu_context(self, params, preview):
        """Download -> Spectra / Photometry (#848) for preview users: the search's own parameters."""
        if not preview:
            return None
        from YSE_App.download_views import download_menu_context

        return download_menu_context(reverse('search_download_spectra'), reverse('search_download_photometry'),
                                     self._bulk_params(params))

    def _facets_context(self, filterset, params):
        """The facet sidebar with live counts (#842), UI preview only; ``None`` otherwise."""
        from YSE_App.common.ui_preview import ui_preview_enabled
        from YSE_App.services.search_facets import build_facets, facet_counts

        if not ui_preview_enabled(self.request):
            return None
        counts = facet_counts(filterset, self.request.user, params)
        return build_facets(counts, params)

    def _rule_builder_context(self, params):
        """The rule builder (#843) in the facet sidebar, UI preview only; not for the partial reload."""
        from YSE_App.common.ui_preview import ui_preview_enabled

        if not ui_preview_enabled(self.request) or self.request.headers.get(SEARCH_PARTIAL_HEADER) == 'search':
            return None
        from YSE_App.selection_views import rule_builder_context

        return rule_builder_context(self.request, mode='save', search_params=self._bulk_params(params))

    def get(self, request, *args, **kwargs):
        """The page; with ``X-YSE-Partial: search`` (preview only) the parts a facet click changes, as JSON."""
        from django.utils.cache import add_never_cache_headers, patch_vary_headers
        from YSE_App.common.ui_preview import ui_preview_enabled

        if not ui_preview_enabled(request):
            return super().get(request, *args, **kwargs)
        context = self.get_context_data(**kwargs)
        if request.headers.get(SEARCH_PARTIAL_HEADER) != 'search':
            response = self.render_to_response(context)
            patch_vary_headers(response, (SEARCH_PARTIAL_HEADER,))
            return response
        response = JsonResponse(self._partial_payload(request, context))
        patch_vary_headers(response, (SEARCH_PARTIAL_HEADER,))
        add_never_cache_headers(response)
        return response

    @staticmethod
    def _partial_payload(request, context):
        """Fragments and values the facet script swaps in without reloading the page (#842)."""
        from django.template.loader import render_to_string

        def part(name):
            return render_to_string('YSE_App/search/%s.html' % name, context, request=request)

        count = context.get('result_count')
        obs = context.get('obs_tonight') or {}
        return {
            'facets_html': part('_facet_list'),
            'groups_html': part('_filter_groups'),
            'chips_html': part('_chips'),
            'table_html': part('_table'),
            'result_count': count,
            'count_text': '' if count is None else '%d match%s' % (count, '' if count == 1 else 'es'),
            'select_all_label': 'All %s matches (ignores ticks)' % ('' if count is None else count),
            'bulk_params': context.get('bulk_params', ''),
            'save_params': context.get('save_search_params', ''),
            'save_title': context.get('save_search_title', ''),
            'save_sql': context.get('save_search_sql') or '',
            'save_blocked': bool(context.get('save_search_error')),
            'selection_name': (context.get('selection_save') or {}).get('name', ''),
            'api_url': context.get('api_url', ''),
            'export_url': context.get('export_url', ''),
            'obs_blocked': obs.get('blocked', ''),
            'download_params': (context.get('download_menu') or {}).get('params', ''),
            'has_errors': bool(context['filterset'].form.errors),
        }

    def _selection_save_context(self, filterset):
        """"Save as Selection" (#841) for preview users: teams to share with, name suggestion, last error."""
        from YSE_App.common.ui_preview import ui_preview_enabled
        from YSE_App.services.search_queries import default_search_title
        from YSE_App.services.selections import team_choices

        if not ui_preview_enabled(self.request):
            return None
        return {
            'teams': team_choices(self.request.user),
            'name': default_search_title(filterset) if filterset.is_valid() else '',
            'error': self.request.GET.get('selection_error') or None,
        }

    def _obs_tonight_context(self, filterset, result_count):
        """"Observable tonight" (#854) for preview users: only on a filtered search of at most MAX_OBJECTS."""
        from YSE_App.common.ui_preview import ui_preview_enabled
        from YSE_App.services.observable_tonight import MAX_OBJECTS

        if not ui_preview_enabled(self.request):
            return None
        filters = [name for name, _, _ in filterset.active_filters() if name != 'ordering']
        if not filters:
            blocked = 'set at least one filter first. It is a last step on a short list, never the whole database.'
        elif result_count is not None and result_count > MAX_OBJECTS:
            blocked = ('this search has %d matches; it works on at most %d. Add filters to narrow it.'
                       % (result_count, MAX_OBJECTS))
        else:
            blocked = ''
        return {'blocked': blocked}

    @staticmethod
    def _bulk_params(params):
        search_params = params.copy()
        for key in _SEARCH_STATE_KEYS:
            search_params.pop(key, None)
        return search_params.urlencode()

    def _save_search_context(self, params, filterset):
        """The "Save as SQL query" modal: compiled SQL preview, title suggestion, last result."""
        from explorer.models import Query
        from YSE_App.services.search_queries import (
            SearchSaveError,
            compile_search_sql,
            default_search_title,
        )

        search_params = params.copy()
        for key in ('page', 'saved_query', 'saved_user_query', 'save_error'):
            search_params.pop(key, None)
        ctx = {
            'save_search_params': search_params.urlencode(),
            'save_search_sql': None,
            'save_search_error': None,
            'save_search_title': default_search_title(filterset) if filterset.is_valid() else '',
            'saved_query': None,
            'saved_user_query_id': None,
            'save_error': self.request.GET.get('save_error') or None,
            'can_open_explorer': self.request.user.is_staff or self.request.user.is_superuser,
        }
        try:
            ctx['save_search_sql'] = compile_search_sql(search_params, request=self.request)
        except SearchSaveError as exc:
            ctx['save_search_error'] = str(exc)
        saved_id = self.request.GET.get('saved_query')
        if saved_id and saved_id.isdigit():
            ctx['saved_query'] = Query.objects.filter(pk=int(saved_id)).first()
            uq = self.request.GET.get('saved_user_query')
            ctx['saved_user_query_id'] = int(uq) if uq and uq.isdigit() else None
        return ctx


@login_required
@require_POST
def save_search(request):
    """POST from the search page: save the current search as an Explorer query (#287).

    Fields: ``title``, ``params`` (the search page's query string),
    ``add_to_dashboard`` (checkbox). Redirects back to the same search with
    ``saved_query=<id>`` (and ``saved_user_query=<id>``) for the confirmation,
    or with ``save_error=<message>``.
    """
    from django.http import QueryDict
    from YSE_App.services.search_queries import SearchSaveError, save_search_query

    params = QueryDict(request.POST.get('params', ''), mutable=True)
    for key in ('page', 'saved_query', 'saved_user_query', 'save_error'):
        params.pop(key, None)
    search_url = request.build_absolute_uri('%s?%s' % (reverse('search'), params.urlencode()))
    back = params.copy()
    try:
        result = save_search_query(
            request.user, params, request.POST.get('title', ''),
            add_to_dashboard=request.POST.get('add_to_dashboard') in ('on', 'true', '1'),
            request=request, search_url=search_url,
        )
    except SearchSaveError as exc:
        back['save_error'] = str(exc)
        return HttpResponseRedirect('%s?%s' % (reverse('search'), back.urlencode()))
    back['saved_query'] = str(result['query'].id)
    if result['user_query'] is not None:
        back['saved_user_query'] = str(result['user_query'].id)
    return HttpResponseRedirect('%s?%s' % (reverse('search'), back.urlencode()))

SEARCH_BULK_MAX_ROWS = 5000
# Filter groups of the search form shown only with the UI preview on (#848).
PREVIEW_FIELD_GROUPS = ('Spectra',)
SEARCH_BULK_PHOTOMETRY_MAX_ROWS = 300
SEARCH_EXPORT_MAX_ROWS = 50000
_SEARCH_STATE_KEYS = ('page', 'saved_query', 'saved_user_query', 'save_error', 'bulk_result', 'selection_error')


def _csv_safe(value):
    """Neutralise spreadsheet formula injection in a text cell (``=``, ``+``, ``-``, ``@``, tab, CR)."""
    if isinstance(value, str) and value and value[0] in '=+-@\t\r':
        return "'" + value
    return value


def _search_bulk_redirect(params, message):
    back = params.copy()
    for key in _SEARCH_STATE_KEYS:
        back.pop(key, None)
    back['bulk_result'] = message
    return HttpResponseRedirect('%s?%s' % (reverse('search'), back.urlencode()))


@login_required
@require_POST
def search_bulk_action(request):
    """POST from the search page: act on the selected rows, or on every row the search matches (#287, #284).

    Fields: ``action`` (``status``, ``add_tag``, ``photometry``, or for preview users
    ``repeat_followup``, which shows the review page of #853), ``status_id`` / ``tag_id``
    for the first two, ``params`` (the search's query string) and either one
    ``transient_id`` per ticked row or ``select_all=1`` for every match of
    ``params``. Needs POST and the CSRF token (the global middleware). Only
    transients the user may see listed (``filter_listed_transients``, the
    rule of the API and the dashboard, #607) are touched, whatever ids were posted;
    changing a status or tag is open to any logged-in user, as the status
    dropdown and ``PATCH /api/transients/`` are.
    """
    from django.http import QueryDict
    from django.utils import timezone
    from YSE_App.filters.transient_search import TransientSearchFilterSet, quick_search_params

    params = QueryDict(request.POST.get('params', ''), mutable=True)
    for key in _SEARCH_STATE_KEYS:
        params.pop(key, None)
    action = request.POST.get('action', '')
    actions = ('status', 'add_tag', 'photometry')
    if ui_preview_enabled(request):
        # Repeat follow-up (#853): a review page first, for preview users only.
        actions += ('repeat_followup',)
    if action not in actions:
        return _search_bulk_redirect(params, 'Choose an action first.')

    status_obj = tag_obj = None
    if action == 'status':
        status_obj = TransientStatus.objects.filter(pk=request.POST.get('status_id') or 0).first() \
            if str(request.POST.get('status_id', '')).isdigit() else None
        if status_obj is None:
            return _search_bulk_redirect(params, 'Choose a status first.')
    elif action == 'add_tag':
        tag_obj = TransientTag.objects.filter(pk=request.POST.get('tag_id') or 0).first() \
            if str(request.POST.get('tag_id', '')).isdigit() else None
        if tag_obj is None:
            return _search_bulk_redirect(params, 'Choose a tag first.')

    limit = SEARCH_BULK_PHOTOMETRY_MAX_ROWS if action == 'photometry' else SEARCH_BULK_MAX_ROWS
    if action == 'repeat_followup':
        from YSE_App import bulk_followup_views

        limit = bulk_followup_views.MAX_OBJECTS
    if request.POST.get('select_all') in ('1', 'true', 'on'):
        filterset = TransientSearchFilterSet(
            quick_search_params(params), queryset=Transient.objects.all(), request=request)
        if not filterset.is_valid():
            return _search_bulk_redirect(params, 'That search is not valid, so nothing was changed.')
        pks = list(filterset.qs.values_list('pk', flat=True)[:limit + 1])
    else:
        pks = [int(v) for v in request.POST.getlist('transient_id') if v.isdigit()][:limit + 1]
    if len(pks) > limit:
        return _search_bulk_redirect(
            params, 'Too many rows for this action (limit %d); narrow the search first.' % limit)
    if not pks:
        return _search_bulk_redirect(params, 'No transients selected.')

    rows = filter_listed_transients(request.user, Transient.objects.filter(pk__in=pks))
    visible_pks = list(rows.values_list('pk', flat=True))

    if action == 'repeat_followup':
        # Unlisted ids are counted as skipped there, without their names.
        return bulk_followup_views.render_review(request, pks, '%s?%s' % (reverse('search'), params.urlencode()))
    if action == 'photometry':
        return bulk_photometry_zip_response(
            request.user, Transient.objects.filter(pk__in=visible_pks).order_by('-disc_date'))
    if action == 'status':
        n_changed = Transient.objects.filter(pk__in=visible_pks).exclude(status=status_obj).update(
            status=status_obj, modified_by=request.user, modified_date=timezone.now())
        return _search_bulk_redirect(
            params, 'Status set to %s on %d of %d transients.' % (status_label(status_obj.name), n_changed, len(visible_pks)))
    through = Transient.tags.through
    have = set(through.objects.filter(transienttag_id=tag_obj.pk, transient_id__in=visible_pks)
               .values_list('transient_id', flat=True))
    through.objects.bulk_create(
        [through(transient_id=pk, transienttag_id=tag_obj.pk) for pk in visible_pks if pk not in have],
        ignore_conflicts=True)
    return _search_bulk_redirect(
        params, 'Tag %s added to %d of %d transients.' % (tag_obj.name, len(visible_pks) - len(have), len(visible_pks)))


@login_required
def search_export_csv(request):
    """``/search/export/?<search params>``: the search's rows as CSV (#284).

    Same filters and ordering as the page, restricted to transients the user may
    see, at most ``SEARCH_EXPORT_MAX_ROWS`` rows (a trailing comment line says
    when it was cut). Read-only, so GET, like the page itself.
    """
    import csv
    from YSE_App.filters.transient_search import TransientSearchFilterSet, quick_search_params

    params = quick_search_params(request.GET)
    filterset = TransientSearchFilterSet(params, queryset=Transient.objects.all(), request=request)
    if not filterset.is_valid():
        return HttpResponse('Invalid search: %s' % filterset.form.errors.as_text(), status=400, content_type='text/plain')
    qs = filter_listed_transients(request.user, filterset.qs)
    # Stat columns as the user may see them (#607): the values the table shows.
    from YSE_App.services.photstat_visibility import STAT_EXPORT_FIELDS, annotate_stat_fields

    qs, stat = annotate_stat_fields(qs, request.user, STAT_EXPORT_FIELDS)
    from YSE_App.services.redshift_sql import annotate_best_redshift

    qs = annotate_best_redshift(qs)  # full precedence list (#736)
    columns = [
        ('name', 'name'), ('ra', 'ra'), ('dec', 'dec'), ('gal_l', 'gal_l'), ('gal_b', 'gal_b'),
        ('disc_date', 'disc_date'), ('status', 'status__name'), ('obs_group', 'obs_group__name'),
        ('best_spec_class', 'best_spec_class__name'), ('photo_class', 'photo_class__name'),
        ('redshift', 'redshift'), ('host_redshift', 'host__redshift'), ('best_redshift', 'best_redshift'),
        ('mw_ebv', 'mw_ebv'),
        ('peak_mag', stat['peak_mag']), ('last_det_mag', stat['last_detected_mag']),
        ('last_det_mjd', stat['last_detected_mjd']), ('num_det', stat['num_det_global']),
    ]
    rows = list(qs.values_list(*[lookup for _, lookup in columns])[:SEARCH_EXPORT_MAX_ROWS + 1])
    truncated = len(rows) > SEARCH_EXPORT_MAX_ROWS
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="yse_pz_search.csv"'
    writer = csv.writer(response)
    writer.writerow([label for label, _ in columns])
    from YSE_App.common.utc_dates import utc_day

    for row in rows[:SEARCH_EXPORT_MAX_ROWS]:
        # Dates as plain YYYYMMDD.ddd UTC (#807); the MJD columns stay MJD.
        writer.writerow([_csv_safe(utc_day(v) if hasattr(v, 'isoformat') else ('' if v is None else v)) for v in row])
    if truncated:
        writer.writerow(['# truncated at %d rows; narrow the search' % SEARCH_EXPORT_MAX_ROWS])
    return response


#@login_required
#def atlas_forced_phot(request,slug):
#
#    from YSE_App.data_ingest import kirstys_script
#    
#    transient = Transient.objects.get(slug=slug)
#
#    ### request forced photometry for this transient.name from ATLAS
#    ###  transient.ra, transient.dec
#
#    ### save the photometry to the database
#
#    context = {'msg':'success'}
#    #response = HttpResponse(context, content_type='text/plain') #JsonResponse(context)
#    return JsonResponse(context) #HttpResponse('')

    
from YSE_App.services.ztf_forced import ZTF_FORCED_PHOT_LOG_PREFIX  # noqa: E402,F401


@login_required
def ztf_forced_phot(request,slug):
    """Request ZTF forced photometry; the allocation path, throttle and legacy script live in
    ``services.ztf_forced`` (shared with the automatic follow-up enrichment, #114)."""
    from YSE_App.services import ztf_forced

    transient = Transient.objects.get(slug=slug)
    outcome = ztf_forced.submit_forced_phot(transient, request.user)
    return JsonResponse({'msg': outcome.message}, status=outcome.http_status)


@login_required
def atlas_forced_phot(request, slug):
    """Request ATLAS forced photometry through the user's 'atlas' allocation (master hotfix #977)."""
    from YSE_App.services import ztf_forced

    transient = get_object_or_404(Transient, slug=slug)
    return JsonResponse({'msg': ztf_forced.submit_atlas_forced_phot(transient, request.user)})


@login_required
@require_http_methods(["GET", "POST"])
def desi_lookup(request, slug):
    """The DESI button (#738). POST queues a DESI lookup for this object (its host's redshift, or a host
    match when it has none); GET returns the latest result. Same permission as the ZTF button
    (any signed-in user); rate-limited per object and per user in ``services.desi_hosts``."""
    from YSE_App.services import desi_hosts

    transient = get_object_or_404(Transient.objects.select_related('host'), slug=slug)
    if request.method == 'POST':
        status, message, job = desi_hosts.request_lookup(transient, request.user)
        body = desi_hosts.lookup_status(transient) if job is not None else {}
        body.update({'msg': message, 'job_id': getattr(job, 'pk', None)})
        return JsonResponse(body, status=status)
    return JsonResponse(desi_hosts.lookup_status(transient))

