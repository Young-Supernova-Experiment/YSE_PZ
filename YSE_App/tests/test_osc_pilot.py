"""OSC pilot regressions. All users, names, addresses and measurements are synthetic."""
from types import SimpleNamespace as Row

from django.test import SimpleTestCase

from YSE_App.catalog_import import instruments, matching, osc, positions, report, tns_public
from YSE_App.common.filter_display import display_filter_label, telescope_display_name, telescope_display_symbol
from YSE_App.common.quality_mask import SpecFlag
from YSE_App.services import catalog_photometry as phot, photstat


class PilotTests(SimpleTestCase):
    def test_dense_series_preserves_endpoints_sparse_band_and_discovery(self):
        from YSE_App.view_utils import _downsample_phot_rows_for_display

        for n in (3001, 5999, 6001):
            rows = [Row(obs_date=i, discovery_point=i == 51, band_id=int(i == 40)) for i in range(n)]
            shown = _downsample_phot_rows_for_display(rows, 3000)
            self.assertEqual(len(shown), 3000)
            self.assertTrue({0, 40, 51, n-1} <= {p.obs_date for p in shown})

    def test_linear_reference_preserved_and_download_uses_magnitude(self):
        from YSE_App.services.download_stream import snana_obs_line

        raw = dict(time=80000, magnitude=15, fluxdensity=100, zeropoint=1e8, band='B')
        point = osc._parse_phot_point(raw, [])
        self.assertEqual(point['info']['zeropoint'], 1e8)
        self.assertEqual(point['flux_zero_point'], 20)
        self.assertIsNone(osc.magnitude_zero_point(15, 1e8, 10))
        self.assertIsNone(osc.magnitude_zero_point(15, 1e8, None))
        fields = dict(osc={'zeropoint': 1e8}, obs_date='2099-01-01T00:00:00Z', data_quality=[],
                      flux=100, flux_zero_point=1e8, mag=15, mag_err=None, mag_sys='AB', band='Example - B')
        line = snana_obs_line(fields, 'Example', 'Camera')
        self.assertEqual(float(line.split()[3]), 1e5)
        fields['osc']['limit'] = 'upper'
        self.assertIsNone(snana_obs_line(fields, 'Example', 'Camera'))

    def test_labels(self):
        for band in ('U', 'u', 'R', 'r', 'I', 'i'):
            self.assertEqual(display_filter_label(band), band)
        self.assertEqual(telescope_display_symbol('Thacher-Cam', None, 'Thacher'), 'circle_cross')
        self.assertEqual(telescope_display_name('PTF', 'P48'), 'PTF')
        self.assertEqual(telescope_display_name('ZTF-Cam', 'P48'), 'ZTF')
        self.assertEqual(telescope_display_name('Example', 'LCO-Clay'), 'LCO-Clay')
        rules = instruments.Rules.load()
        for tel, inst in [('P48+CFH12k', ''), ('P48', 'CFH12K'), ('Palomar 48-in', 'CFH12k')]:
            self.assertEqual(rules.rule_target(tel, inst)[:2], ('P48', 'CFH12k'))
        self.assertIsNone(rules.rule_target('LCO 1 m', ''))
        self.assertIsNone(rules.rule_target('', 'CFH12K'))
        self.assertEqual(rules.rule_target('', 'Swift XRT').instrument, 'XRT')
        self.assertEqual(rules.rule_target('LCO-1m', 'Sinistro').telescope, 'LCOGT 1m')

    def test_photometry_census_and_import_use_the_same_provenance(self):
        data = {'sources': [{'alias': str(i), 'bibcode': ref} for i, ref in enumerate((
            '2016AJ....151...33G', '2017arXiv171102671A', '2012ApJ...745...70P',
            '2012ApJ...760L..33B', '2016MNRAS.459.1039T'), 1)], 'photometry': []}
        cases = [
            ('LCO-1m', '', 52700, 'V', '1', 'Swope', 'CCD Camera'),
            ('LCO-1m', '', 57300, 'V', '2', 'LCOGT 1m', 'Unknown'),
            ('LCO 1 m', '', 57300, 'V', '1', '', ''),
            ('LCO 1.0m', '', 52700, 'V', '1,2', '', ''),
            ('Swift', 'WISE', 55223, 'W1', '3', 'WISE', 'WISE'),
            ('WISE', '', 56140, 'B', '4', 'Wise Observatory', 'PI'),
            ('', 'CFH12K', 56000, 'R', '5', 'P48', 'CFH12k'),
            ('', 'CFH12K', 52000, 'R', '5', '', ''),
        ]
        for tel, inst, time, band, source, expected_tel, expected_inst in cases:
            data['photometry'].append(dict(telescope=tel, instrument=inst, time=time, band=band,
                                           magnitude=19, source=source))
        plan = osc.parse_entry('Synthetic', data)
        from collections import Counter

        expected = Counter(('photometry', t, i) for *_, t, i in cases)
        self.assertEqual(instruments.census([('Synthetic', data)]), expected)
        self.assertEqual(Counter(('photometry', g['telescope'] or '', g['instrument'] or '')
                                 for g in plan['photometry_sets'] for p in g['points']), expected)
        self.assertEqual(plan['photometry_sets'][0]['points'][0]['info']['telescope'], 'LCO-1m')

    def test_limits_and_missing_errors(self):
        p = photstat.PhotPoint(1, 1, mag=20, catalog=True, upper=True)
        self.assertFalse(photstat.is_detection(p))
        self.assertEqual(photstat.limiting_mag(p), 20)
        self.assertIsNone(phot.threshold(20, None))
        self.assertEqual(phot.threshold(20, 25), 100)
        self.assertEqual(phot.threshold(0, 0), 1)
        p.upper = False
        self.assertTrue(photstat.is_detection(p))
        p.catalog = False
        self.assertFalse(photstat.is_detection(p))

    def test_preferred_and_ambiguous_reductions(self):
        data = {'sources': [{'alias': str(i), 'bibcode': '%dMNRAS.123..456A' % (2090+i)} for i in (1, 2)],
                'photometry': [dict(time=90000+n, band='R', telescope=tel, magnitude=15+i/100, source=str(i))
                               for i, tel in [(1, 'KAIT'), (2, 'kait4')] for n in range(3)]}
        def roles():
            plan = osc.parse_entry('SN2099abc', data)
            return [phot.reduction(s['points'][0]['info']['extra']) for s in plan['photometry_sets']]
        self.assertEqual(roles(), ['alternate', 'preferred'])
        data['sources'][1]['secondary'] = True
        self.assertEqual(roles(), ['review', 'review'])
        data['photometry'][0]['band'] = 'r'
        self.assertEqual(roles(), [None, None])

    def test_missing_time_and_calibration(self):
        from YSE_App.view_utils import _spectrum_display

        m = matching.Match(matching.Obs('new', 10, 1, uncertain=True), matching.Obs('old', 10, 1), False, 0)
        for refereed in (False, True):
            self.assertEqual(matching.decide(m, refereed), matching.REVIEW)
        s = Row(quality_mask=int(SpecFlag.NOT_FLUX_CALIBRATED), catalog_info=Row(u_fluxes='Uncalibrated'))
        self.assertEqual(_spectrum_display(s), 'uncalibrated')
        s.quality_mask |= int(SpecFlag.REJECTED)
        self.assertEqual(_spectrum_display(s), 'flagged')

    def test_position_requires_transient_and_no_conflict(self):
        ned = dict(names='SN 2099abc', types='SN', ra='45', dec='3', unc='0.3')
        empty = tns_public.PublicObjects([])
        self.assertIsNone(positions.candidate('SN2099abc', dict(ned, types='G'), empty))
        self.assertIsNone(positions.candidate('SN2099xyz', ned, empty))
        row = positions.candidate('SN2099abc', ned, empty)
        self.assertEqual(row['ra'], 45)
        objects = tns_public.PublicObjects([{'name': '2099abc', 'ra': '40', 'declination': '4'}])
        self.assertIsNone(positions.candidate('SN2099abc', ned, objects))
        plan = dict(entry_name='SN2099abc', transient=dict(ra=None, dec=None))
        positions.supplement(plan, {'SN2099abc': row})
        self.assertEqual(plan['extra']['yse_position']['source'], 'NED')
        self.assertEqual(plan['transient']['dec'], 3)

    def test_supplement_rejects_out_of_range_coordinates(self):
        import tempfile
        with tempfile.NamedTemporaryFile(mode='w') as handle:
            handle.write('{"SN2099abc":{"source":"SIMBAD","ra":360,"dec":0}}')
            handle.flush()
            with self.assertRaises(ValueError):
                positions.read(handle.name)

    def test_cached_positions(self):
        import tempfile
        from unittest.mock import Mock
        client = Mock()
        client.overview.return_value = [dict(ptype='SN', CrossID_list='SN 2099abc', equ_j2000_lon='5',
                                             equ_j2000_lat='1', unc_sma='1')]
        with tempfile.TemporaryDirectory() as directory:
            for _ in range(2):
                rows = positions.collect(['SN2099abc'], directory + '/cache', client, tns_public.PublicObjects([]))
                self.assertEqual(rows['SN2099abc']['ra'], 5)
            client.overview.assert_called_once_with('SN2099abc')

    def test_only_limits(self):
        rows = [dict(entry='Example', counts={'photometry_by_kind': {'limit': 2}}, preview={'action':'create'})]
        self.assertEqual(dict(report.pilot_candidates(rows))['only limits'], 'Example')

    def test_sdss_exact_release_pairs(self):
        from YSE_App.catalog_import.reductions import SAKO, SDSS_EARLIER
        for earlier in SDSS_EARLIER:
            data = {'sources': [{'alias': '1', 'bibcode': earlier}, {'alias': '2', 'bibcode': SAKO}],
                    'photometry': [dict(time=mjd, telescope='SDSS', magnitude=21, system='SDSS',
                                        band=b, upperlimit=limit, source=source)
                                   for mjd, b, limit, source in [(55000, 'g', False, '1'),
                                                                (55000, 'g', True, '2'),
                                                                (55001, 'r', False, '1'),
                                                                (55001.001, 'r', False, '2'),
                                                                (55002, 'R', False, '1'),
                                                                (55002, 'r', False, '2')]]}
            def roles():
                return [phot.reduction(p['info']['extra']) for g in osc.parse_entry('Example', data)['photometry_sets']
                        for p in g['points']]
            self.assertEqual(roles(), ['alternate', None, None, 'preferred', None, None])
            data['photometry'].append(data['photometry'][0].copy())
            self.assertEqual(roles(), ['alternate', None, None, 'preferred', None, None])
            data['photometry'][-1]['magnitude'] = 21.1
            self.assertEqual(roles(), [None] * 7)

    def test_fiber_requires_matching_spectrum(self):
        filename = 'GM13_0123_53111_022.dat'
        header = dict(PLATEID=123, MJD=53111, FIBERID=22, RA=11, DEC=22, PLUG_RA=12, PLUG_DEC=23)
        row = positions.fiber_position(filename, header, 'synthetic')
        self.assertEqual((row['ra'], row['dec']), (12, 23))
        self.assertIsNone(positions.fiber_position(filename, dict(header, FIBERID=23), 'synthetic'))
        self.assertIsNone(positions.fiber_position(filename, dict(header, PLUG_RA=400), 'synthetic'))
        plan = dict(entry_name='Example', transient=dict(ra=None, dec=None))
        with self.assertRaises(ValueError):
            positions.supplement(plan, {'Example': row})
        plan['spectra'] = [{'info': {'filename': filename}}]
        positions.supplement(plan, {'Example': row})
        self.assertTrue(positions.approximate(plan['extra']))
        self.assertIn('fiber', row['note'])


class ReviewDecisionsTests(SimpleTestCase):
    def test_filename_and_missing_pixels(self):
        import math
        data = [[4000, 'bad', 'bad'], ['-', 1, 1], [4100, 5, 1]]
        plan = osc.parse_entry('Synthetic', {'spectra': [
            dict(filename=f, data=data) for f in ('sn02fa.blue.29oct02.fits', 'sn1990E-19900319-01-mmt.fits',
                                                  'sn.31feb02.fits', 'sn.28jan.fits')]})
        self.assertEqual([s['mjd'] for s in plan['spectra']], [52576, 47969])
        first = plan['spectra'][0]
        self.assertEqual(first['info']['extra']['yse_date_source'], 'filename')
        self.assertEqual(len(first['pixels']), 2)
        self.assertTrue(all(math.isnan(v) for v in first['pixels'][0][1:]))
        data = {'spectra': [dict(time=55555, filename='x.29oct02.fits', data=data)]}
        self.assertEqual(osc.parse_entry('Synthetic', data)['spectra'][0]['mjd'], 55555)

    def test_filter_and_duplicate_scope(self):
        tns = tns_public.PublicObjects([dict(name='2019abc', discoverydate='2019-11-04', discoverymag='19.56',
                                             filter='orange')])
        base = dict(source='1', time=58791.5, magnitude=19.6)
        entry = {'sources': [dict(alias='1', name='Transient Name Server')],
                 'photometry': [base, base, dict(base, upperlimit=True), dict(base, time=58792.5),
                                dict(base, telescope='Swift', band='w1'), dict(base, telescope='kait4', band='CLEAR')]}
        plan = osc.parse_entry('AT2019abc', entry, tns=tns)
        points = [p for g in plan['photometry_sets'] for p in g['points']]
        self.assertEqual([p['band'] for p in points], ['orange', 'Unknown', 'Unknown', 'W1', 'clear'])
        self.assertEqual(points[3]['info']['band'], 'w1')
        self.assertTrue(points[1]['info']['upperlimit'])

    def test_equipment_scope(self):
        data = {'sources': [dict(alias='1', bibcode='2016AJ....151...33G')],
                'photometry': [dict(source='1', telescope=t, time=55000, magnitude=17)
                               for t in ('LCO-2.5m', 'CTIO-0.9m', 'PTF48', 'iPTF', 'LCOGT 1m at Site')],
                'spectra': [dict(time=54515, telescope='Clay_Mag_2', instrument='MagE', data=[[4000, 1]])]}
        plan = osc.parse_entry('Synthetic', data)
        self.assertEqual([(g['telescope'], g['instrument']) for g in plan['photometry_sets']],
                         [('du Pont', 'CCD Camera'), ('CTIO-0.9m', 'Unknown'), ('P48', 'CFH12k'),
                          ('LCOGT 1m', 'Unknown')])
        self.assertEqual(plan['spectra'][0]['telescope'], 'Magellan-Clay')
        self.assertTrue(osc.excluded('ESSENCEc005'))
        self.assertTrue(osc.excluded('2MASSJ02051081-0447150'))
        self.assertFalse(osc.excluded('ESSENCEm038'))

    def test_gaia_and_swift(self):
        data = {'sources': [dict(alias='1', name='Gaia Photometric Science Alerts'),
                            dict(alias='2', name='Transient Name Server')],
                'photometry': [dict(time=57500+i*0.001, source=str(i), magnitude=17, telescope=t,
                                    instrument=c, band=b) for t, c, b in [('Gaia', 'Astrometric', 'G'),
                                                                         ('Swift', 'UVOT', 'U')] for i in (1, 2)]}
        groups = osc.parse_entry('Synthetic', data)['photometry_sets']
        self.assertEqual([phot.reduction(g['points'][0]['info']['extra']) for g in groups],
                         ['preferred', 'alternate', None, None])

    def test_catalog_citations_are_metadata_only(self):
        entry = dict(sources=[dict(alias='4', bibcode='2017ApJ...835...64G'), dict(alias='9', name='Survey')],
                     alias=[dict(value='Example', source='4')],
                     photometry=[dict(time=55000, magnitude=19, source='4,9')],
                     spectra=[dict(time=55000, data=[[4000, 1]], source='9,4')])
        plan = osc.parse_entry('Example', entry)
        self.assertEqual(plan['quantities'][0]['source_aliases'], ('4',))
        self.assertEqual(plan['photometry_sets'][0]['source_aliases'], ('9',))
        self.assertEqual(plan['spectra'][0]['source_aliases'], ('9',))
        self.assertEqual(entry['photometry'][0]['source'], '4,9')
        entry['spectra'] = [dict(time=55000, source='4')]
        self.assertFalse(osc.parse_entry('Example', entry)['spectra'])
        entry['photometry'][0]['source'] = '4'
        with self.assertRaisesRegex(ValueError, 'OSC-only'):
            osc.parse_entry('PTF12dam', entry)

    def test_confirmed_comet(self):
        self.assertTrue(osc.excluded('ASASSN-18xc'))
        self.assertTrue(osc.excluded('AT2018hdf'))
        self.assertFalse(osc.excluded('ASASSN-18xd'))

    def test_rochester_maxima_do_not_become_observations_or_peaks(self):
        tns = tns_public.PublicObjects([dict(name='2019xyz', discoverydate='2019-11-04', discoverymag='19.56',
                                             filter='g')])
        peak = dict(time=58791.5, magnitude=19.6, source='1,2', u_time='MJD')
        entry = {'sources': [dict(alias='1', name='Transient Name Server'), dict(alias='2', name='Latest Supernovae')],
                 'discoverdate': [dict(value='2019/11/04', source='1,2')],
                 'maxvisualabsmag': [dict(value='-19', source='1,2', derived=True)],
                 'maxdate': [dict(value='2019/11/04', source='2')],
                 'maxabsmag': [dict(value='-18', source='1')],
                 'photometry': [peak, dict(peak, time=58790.5), dict(peak, source='1'),
                                dict(peak, upperlimit=True), dict(peak, band='R')]}
        plan = osc.parse_entry('AT2019xyz', entry, tns=tns)
        points = [p for g in plan['photometry_sets'] for p in g['points']]
        self.assertEqual([p['band'] for p in points], ['g', 'Unknown', 'R'])
        self.assertTrue(points[1]['info']['upperlimit'])
        self.assertEqual({q['key'] for q in plan['quantities']}, {'discoverdate', 'maxabsmag'})
        self.assertEqual(plan['transient']['abs_mag_peak'], -18)
        self.assertIsNone(plan['transient']['abs_mag_peak_date'])
        self.assertTrue(plan['transient']['disc_date'])

    def test_rochester_maximum_cannot_supply_a_spectrum_date(self):
        entry = {'sources': [dict(alias='7', name='Latest Supernovae')],
                 'maxdate': [dict(value='2019/04/03', source='7')],
                 'spectra': [dict(data=[[4000, 1]])]}
        plan = osc.parse_entry('Synthetic', entry)
        self.assertFalse(plan['spectra'])
        self.assertTrue(any('no time and no discovery/peak date' in w for w in plan['warnings']))

    def test_reviewed_series_preserves_unpaired_data_and_sources(self):
        entry = {'sources': [dict(alias=str(j), bibcode=b) for j, b in enumerate(
            ['2012MNRAS.425.1789S', '2019MNRAS.490.3882S', '2015MNRAS.452.4307P', '2018arXiv180505810L'], 1)],
                 'photometry': [dict(time=56500, magnitude=16, telescope='KAIT4', source='1,2', band='V'),
                                dict(time=56505, magnitude=17, instrument='KAIT', source='3', band='V'),
                                dict(time=56507, magnitude=18, instrument='KAIT', source='3', band='V', upperlimit=True),
                                dict(time=56960, magnitude=16, telescope='LCO', source='4', band='V')]}
        a, b, c = osc.parse_entry('SN2013dy', entry)['photometry_sets']
        self.assertEqual(a['source_aliases'], ('2',))
        self.assertEqual(a['points'][0]['source_aliases'], ('2',))
        self.assertEqual(len(osc.parse_entry('SN2013dy', entry)['sources']), 3)
        self.assertEqual(len(osc.parse_entry('Other', entry)['sources']), 4)
        self.assertEqual(a['preferred_reference'], '2019MNRAS.490.3882S')
        self.assertIsNone(phot.reduction(b['points'][0]['info']['extra']))
        self.assertIsNone(phot.reduction(b['points'][1]['info']['extra']))
        self.assertEqual((c['telescope'], c['instrument']), ('LCOGT 1m', 'CCD Camera'))

        entry['photometry'][1]['time'] = 56500.01
        entry['photometry'][1]['magnitude'] = 16.04
        a, b, c = osc.parse_entry('SN2013dy', entry)['photometry_sets']
        self.assertEqual([phot.reduction(g['points'][0]['info']['extra']) for g in (a, b)],
                         ['preferred', 'alternate'])
        self.assertEqual(a['points'][0]['info']['extra']['yse_reduction']['preferred_reference'],
                         '2019MNRAS.490.3882S')

    def test_archive_midpoint(self):
        from unittest.mock import patch
        row = dict(entry='Example', first_start_mjd=53000.99, last_start_mjd=53001.01, last_seconds=600)
        raw = dict(source='1', filename='example.dat', data=[[4100, 1]])
        entry = dict(sources=[dict(alias='1', bibcode='2009A&A...507...85B')], spectra=[raw])
        with patch('YSE_App.catalog_import.reviewed._snls_log', return_value={'example.dat': row}):
            spec = osc.parse_entry('Example', entry)['spectra'][0]
            self.assertAlmostEqual(spec['mjd'], 53001 + 300/86400)
            self.assertFalse(spec['info']['time_missing'])
            self.assertFalse(osc.parse_entry('Other', entry)['spectra'])
            raw['time'] = 53002
            self.assertEqual(osc.parse_entry('Example', entry)['spectra'][0]['mjd'], 53002)
