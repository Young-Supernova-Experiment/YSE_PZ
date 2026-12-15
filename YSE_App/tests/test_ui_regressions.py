"""Regression tests for UI fixes. All users and data are synthetic."""

import os
import unittest
from unittest import mock

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import get_script_prefix, reverse, set_script_prefix
from explorer.models import Query

from YSE_App import views
from YSE_App.common.filter_display import (
    band_display_color,
    display_filter_label,
    normalize_filter_name,
    plot_legend_label,
    telescope_display_name,
    telescope_display_symbol,
)
from YSE_App.common.magnitude_format import format_magnitude, format_magnitude_with_error
from YSE_App.models import Transient, UserQuery
from YSE_App.table_utils import MagnitudeColumn, annotate_dashboard_transient_fields
from YSE_App.tests.fixtures_minimal import (
    attach_synthetic_photometry,
    audit_fields,
    create_minimal_transient,
    create_test_user,
)
from YSE_App.views import explorer_query_cache_key


class FilterDisplayTests(TestCase):
    def test_normalize_r_family_filters(self):
        self.assertEqual(normalize_filter_name('r-ZTF'), 'r')
        self.assertEqual(normalize_filter_name('r-WFT'), 'r')
        self.assertEqual(normalize_filter_name('r'), 'r')
        self.assertEqual(normalize_filter_name('R-Cousins'), 'r')

    def test_r_family_shares_swope_red(self):
        swope_r = band_display_color('r', '#DC143C')  # the database value does not win
        ztf_r = band_display_color('r-ZTF', None)
        wft_r = band_display_color('r-WFT', None)
        self.assertEqual(swope_r, ztf_r)
        self.assertEqual(swope_r, wft_r)
        self.assertEqual(swope_r, '#d44e46')

    def test_telescope_symbol_groups_ztf(self):
        self.assertEqual(telescope_display_symbol('ZTF-Cam'), 'diamond')
        self.assertEqual(telescope_display_symbol('Unknown'), 'triangle')

    def test_atlas_cyan_and_orange_are_c_and_o(self):
        # There is no ATLAS g or r: cyan is c, orange is o, in label and colour.
        for name in ('cyan-ATLAS', 'cyan', 'c', 'C', 'c-ATLAS', 'cyan-ATLAS-forced'):
            with self.subTest(name=name):
                self.assertEqual(normalize_filter_name(name), 'c')
                self.assertEqual(display_filter_label(name), 'c')
        for name in ('orange-ATLAS', 'orange', 'o', 'O', 'o-ATLAS', 'orange-ATLAS-forced'):
            with self.subTest(name=name):
                self.assertEqual(normalize_filter_name(name), 'o')
                self.assertEqual(display_filter_label(name), 'o')
        self.assertEqual(band_display_color('cyan-ATLAS', None), '#2890a1')
        self.assertEqual(band_display_color('c', None), '#2890a1')
        self.assertEqual(band_display_color('o', None), '#dd703d')
        self.assertEqual(
            plot_legend_label('orange-ATLAS', instrument_name='ACAM1', telescope_name='ATLAS'), 'ATLAS o')

    def test_display_filter_label_shortens_instrument_suffix(self):
        self.assertEqual(display_filter_label('r-ZTF'), 'r')
        self.assertEqual(display_filter_label('g-WFT'), 'g')
        self.assertEqual(display_filter_label('r'), 'r')

    def test_telescope_display_name_shortens_instrument(self):
        self.assertEqual(telescope_display_name('ZTF-Cam', 'ZTF'), 'ZTF')
        self.assertEqual(telescope_display_name('ZTF-Cam', None), 'ZTF')
        self.assertEqual(telescope_display_name(None, '1m-SWOPE'), 'Swope')

    def test_plot_legend_label_telescope_and_filter_separate(self):
        self.assertEqual(
            plot_legend_label('r-ZTF', instrument_name='ZTF-Cam', telescope_name='ZTF'),
            'ZTF r',
        )
        self.assertEqual(
            plot_legend_label('g-WFT', instrument_name='WFT', telescope_name=None),
            'WFT g',
        )


class MagnitudeFormatTests(TestCase):
    def test_two_decimal_places(self):
        self.assertEqual(format_magnitude(18.3248572), '18.32')
        self.assertEqual(format_magnitude(None), '-')

    def test_mag_with_error(self):
        self.assertEqual(format_magnitude_with_error(18.324, 0.0891), '18.32 ± 0.09')


# The fixture account reads all data as a service reader; staff alone no longer do (#706).
@override_settings(DATA_SERVICE_READER_USERNAMES=['pdash_pagination_user'])
class PersonalDashboardPaginationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = create_test_user(username='pdash_pagination_user')
        self.client = Client()
        self.client.force_login(self.user)
        self.transient_names = []
        for i in range(15):
            t = create_minimal_transient(
                self.user,
                name=f'pdash-page-{i:02d}',
                ra=10.0 + i * 0.01,
            )
            self.transient_names.append(t.name)

        names_sql = "', '".join(self.transient_names)
        sql = (
            "SELECT name FROM YSE_App_transient "
            f"WHERE name IN ('{names_sql}') ORDER BY name"
        )
        explorer_query = Query.objects.create(
            title='All transients in YSE PZ',
            sql=sql,
            description='Pagination regression test query',
            snapshot=False,
            created_by_user=self.user,
        )
        self.user_query = UserQuery.objects.create(
            user=self.user,
            query=explorer_query,
            **audit_fields(self.user),
        )
        cache.set(
            explorer_query_cache_key(self.user_query.query.id),
            self.transient_names,
            timeout=3600,
        )

    @mock.patch.dict(os.environ, {'YSE_PERSONAL_DASHBOARD_DEFER': '1'})
    def test_section_fragment_respects_prefixed_page_param(self):
        prefix = self.user_query.query.title.replace(' ', '') + '-'
        page1_url = (
            f'/personaldashboard/section/{self.user_query.id}/'
            f'?{prefix}page=1'
        )
        page2_url = (
            f'/personaldashboard/section/{self.user_query.id}/'
            f'?{prefix}page=2'
        )
        page1 = self.client.get(page1_url)
        page2 = self.client.get(page2_url)
        self.assertEqual(page1.status_code, 200)
        self.assertEqual(page2.status_code, 200)
        body1 = page1.content.decode()
        body2 = page2.content.decode()
        self.assertIn(f'{prefix}page=2', body1)
        self.assertNotEqual(body1, body2)
        names_on_page1 = [n for n in self.transient_names if n in body1]
        names_on_page2 = [n for n in self.transient_names if n in body2]
        self.assertGreater(len(names_on_page1), 0)
        self.assertGreater(len(names_on_page2), 0)
        self.assertLessEqual(len(names_on_page1), 10)
        self.assertLessEqual(len(names_on_page2), 10)
        self.assertEqual(len(set(names_on_page1) & set(names_on_page2)), 0)

    @mock.patch.dict(os.environ, {'YSE_PERSONAL_DASHBOARD_DEFER': '1'})
    def test_deferred_shell_passes_query_string_to_section_loader(self):
        prefix = self.user_query.query.title.replace(' ', '') + '-'
        response = self.client.get(f'/personaldashboard/?{prefix}page=2')
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('window.location.search', body)
        self.assertIn('sectionUrl', body)

    def test_each_saved_query_has_its_own_section_endpoint_in_both_modes(self):
        other = self._add_second_panel()
        url = reverse('personaldashboard')
        self.addCleanup(set_script_prefix, get_script_prefix())
        # The test client bypasses WSGIHandler's script-prefix setup.
        set_script_prefix('/yse_test/')
        for defer in ('0', '1'):
            with self.subTest(defer=defer), mock.patch.dict(os.environ, {'YSE_PERSONAL_DASHBOARD_DEFER': defer}):
                response = self.client.get(url, SCRIPT_NAME='/yse_test')
                for panel in (self.user_query, other):
                    self.assertContains(response, f'id="pdash-section-{panel.pk}"')
                    self.assertContains(response, f'data-url="/yse_test/personaldashboard/section/{panel.pk}/"')
                if defer == '0':
                    self.assertContains(response, 'data-table-param="AlltransientsinYSEPZ-sort"')
                    self.assertContains(response, 'data-table-param="AlltransientsinYSEPZ-page"')

    def test_sort_and_page_fetch_only_the_requested_saved_query(self):
        self._add_second_panel()
        url = reverse('personaldashboard_section', args=[self.user_query.pk])
        prefix = 'AlltransientsinYSEPZ-'
        with mock.patch.object(views, 'run_explorer_query_cached', return_value=self.transient_names) as query:
            response = self.client.get(url, {
                f'{prefix}sort': 'name_string',
                f'{prefix}page': 2,
                'Secondpanel-page': 3,
            })
        query.assert_called_once_with(self.user_query.query, user=self.user)
        self.assertContains(response, f'data-table-param="{prefix}sort"')
        self.assertContains(response, f'data-table-param="{prefix}page"')
        self.assertContains(response, 'Secondpanel-page=3')
        self.assertNotContains(response, 'pdash-page-09')
        body = response.content.decode()
        self.assertLess(body.index('pdash-page-10'), body.index('pdash-page-14'))

    def _add_second_panel(self):
        query = Query.objects.create(
            title='Second panel', sql=self.user_query.query.sql, created_by_user=self.user,
        )
        cache.set(explorer_query_cache_key(query.pk), self.transient_names, timeout=3600)
        return UserQuery.objects.create(user=self.user, query=query, **audit_fields(self.user))


class MagnitudeColumnTests(TestCase):
    def test_render_formats_to_two_decimals(self):
        col = MagnitudeColumn()
        self.assertEqual(col.render(17.4567), '17.46')

    def test_dashboard_last_detection_still_numeric(self):
        from YSE_App.services import photstat

        user = create_test_user(username='mag_col_user')
        transient = create_minimal_transient(user, name='mag-col-test')
        attach_synthetic_photometry(user, transient, n_points=2)
        photstat.recompute(transient.pk)
        row = annotate_dashboard_transient_fields(
            Transient.objects.filter(pk=transient.pk)
        ).first()
        self.assertIsInstance(row.photstat.last_detected_mag, float)
