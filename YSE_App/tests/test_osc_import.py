"""Open Supernova Catalog import (#887-#889, #892-#895): parser, matching, writer, TNS check and commands.

Synthetic entries only; no network (TNS is a fake client).
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from collections import Counter
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase

from YSE_App.catalog_import import guard, instruments, matching, osc, osc_fetch, osc_tns, report, tns_public
from YSE_App.catalog_import.osc_writer import EntryNotImported, Writer, lookup_names, preview_entry
from YSE_App.common import spectrum_arrays
from YSE_App.common.collaboration_groups import PUBLIC_COLLABORATION_GROUP_NAME
from YSE_App.common.quality_mask import PhotFlag, SpecFlag
from YSE_App.models import (
    AlternateTransientNames,
    Instrument,
    Transient,
    TransientPhotData,
    TransientClass,
    TransientPhotometry,
    TransientSpecData,
    TransientSpectrum,
)
from YSE_App.models.catalog_models import (
    CatalogDataMatch,
    CatalogEntry,
    CatalogEntrySource,
    CatalogImportAttempt,
    CatalogInstrumentAlias,
    CatalogSource,
    TransientCatalogQuantity,
    TransientPhotDataCatalogInfo,
    TransientPhotometryCatalogInfo,
    TransientSpectrumCatalogInfo,
)
from YSE_App.tests.fixtures_minimal import (
    audit_fields,
    create_instrument_stack,
    create_minimal_transient,
    create_test_user,
    ensure_transient_statuses,
)

NAME = 'SN2099zz'

ENTRY = {
    'schema': 'https://github.com/astrocatalogs/supernovae/blob/abc1234/SCHEMA.md',
    'name': NAME,
    'sources': [
        {'name': '2099ApJ...1..1A', 'bibcode': '2099ApJ...1..1A', 'reference': 'Author et al. (2099)', 'alias': '1'},
        {'name': 'Example survey', 'url': 'https://example.invalid/survey', 'alias': '2', 'secondary': True},
        {'name': 'Model paper', 'bibcode': '2099MNRAS.2..2B', 'alias': '3'},
    ],
    'alias': [
        {'value': NAME, 'source': '1'},
        {'value': '<a id="EX99abc">EX99abc</a>', 'source': '2'},
    ],
    'ra': [{'value': '10:00:00.00', 'u_value': 'hours', 'source': '1,2'}],
    'dec': [{'value': '-30:30:00.0', 'u_value': 'degrees', 'source': '1,2'}],
    'discoverdate': [{'value': '2099/01/02.5', 'source': '2'}],
    'redshift': [
        {'value': '0.0300', 'kind': 'cmb', 'source': '1'},
        {'value': '0.0312', 'e_value': '0.0004', 'kind': 'heliocentric', 'source': '1'},
    ],
    'claimedtype': [{'value': 'Candidate', 'source': '2'}, {'value': 'Ia', 'source': '1'}],
    'ebv': [{'value': '0.05', 'e_value': '0.001', 'derived': True, 'source': '1'}],
    'maxabsmag': [{'value': '-20.1', 'derived': True, 'source': '1'}],
    'maxvisualabsmag': [{'value': '-19.3', 'derived': True, 'source': '1'}],
    'maxvisualband': [{'value': 'V', 'derived': True, 'source': '1'}],
    'maxvisualdate': [{'value': '2099/01/20', 'derived': True, 'source': '1'}],
    'host': [{'value': 'NGC 99999', 'source': '1'}],
    'hostra': [{'value': '10:00:01.00', 'u_value': 'hours', 'source': '1'}],
    'hostdec': [{'value': '-30:30:05.0', 'u_value': 'degrees', 'source': '1'}],
    'errors': [{'value': '2099ApJ...1..1A', 'kind': 'bibcode', 'extra': 'dec'}],
    'velocity': [{'value': '5000', 'u_value': 'km/s', 'source': '3', 'model': '1'}],
    'futurekey': 'an unmapped top-level value',
    'photometry': [
        {'time': '88000.5', 'u_time': 'MJD', 'band': 'B', 'magnitude': '15.20', 'e_magnitude': '0.03',
         'system': 'Vega', 'telescope': 'Nowhere 1m', 'instrument': 'NoCam', 'source': '1'},
        {'time': '88001.5', 'u_time': 'MJD', 'band': 'B', 'magnitude': '15.10', 'e_lower_magnitude': '0.02',
         'e_upper_magnitude': '0.04', 'telescope': 'Nowhere 1m', 'instrument': 'NoCam', 'source': '1',
         'includeshost': True},
        {'time': '87990.5', 'u_time': 'MJD', 'band': "r'", 'magnitude': '22.5', 'e_magnitude': '0.4',
         'fluxdensity': '3.3', 'e_fluxdensity': '1.2', 'u_fluxdensity': 'µJy', 'zeropoint': '23.9',
         'upperlimit': True, 'upperlimitsigma': '3.0', 'source': '2'},
        {'time': ['88010', '88020'], 'u_time': 'MJD', 'energy': ['0.5', '8.0'], 'u_energy': 'keV',
         'flux': '1.5e-14', 'u_flux': 'ergs/s/cm^2', 'telescope': 'Chandra', 'source': '1',
         'newphotkey': 'kept in extra'},
        {'time': '88030', 'u_time': 'MJD', 'frequency': '8.5', 'u_frequency': 'GHz', 'fluxdensity': '120',
         'e_fluxdensity': '20', 'u_fluxdensity': 'µJy', 'source': '1'},
        {'time': '88000', 'u_time': 'MJD', 'band': 'g', 'magnitude': '15.5', 'model': '1', 'realization': '1',
         'source': '3'},
        {'time': '88001', 'u_time': 'MJD', 'band': 'g', 'magnitude': '15.4', 'model': '1', 'realization': '2',
         'source': '3'},
    ],
    'spectra': [
        {'time': '88005', 'u_time': 'MJD', 'u_wavelengths': 'nm', 'u_fluxes': 'Uncalibrated',
         'data': [['400.0', '1.0'], ['400.5', '1.1'], ['401.0', 'nan']], 'instrument': 'NoSpec',
         'telescope': 'Nowhere 1m', 'deredshifted': True, 'exclude': {'above': '9000'}, 'source': '1',
         'filename': 'sn2099zz-20990106.flm'},
        {'u_wavelengths': 'Angstrom', 'u_fluxes': 'erg/s/cm^2/Angstrom', 'u_errors': 'erg/s/cm^2/Angstrom',
         'data': [['5000', '2e-16', '1e-17'], ['5005', '2.1e-16', '1e-17']], 'vacuumwavelengths': True,
         'source': '2'},
    ],
    'models': [
        {'alias': '1', 'code': 'MOSFiT', 'name': 'default', 'version': '1.0', 'source': '3',
         'score': {'kind': 'WAIC', 'value': '10.0'},
         'realizations': [{'alias': '1', 'parameters': {'texplosion': {'value': -5.0}}}, {'alias': '2'}]},
    ],
}


def entry(**changes):
    out = copy.deepcopy(ENTRY)
    out.update(changes)
    return out


class OSCParserTests(SimpleTestCase):

    def setUp(self):
        self.plan = osc.parse_entry(NAME, entry())

    def test_historical_citations_are_order_independent(self):
        for (name, alias), (keep, discard) in osc._HISTORICAL_CITATIONS.items():
            sources = [{'alias': alias, 'bibcode': keep},
                       {'alias': alias, 'name' if discard.startswith('Discorso') else 'bibcode': discard}]
            for rows in (sources, sources[::-1]):
                plan = osc.parse_entry(name, {'sources': rows})
                self.assertEqual([s['bibcode'] for s in plan['sources']], [keep])
                self.assertTrue(any('Resolved OSC' in w for w in plan['warnings']))

    def test_changed_or_unrecognized_source_collision_requires_review(self):
        a = {'alias': '4', 'bibcode': '1996ApJ...459..438S'}
        b = {'alias': '4', 'bibcode': 'another paper'}
        for name in ('SN1006A', NAME):
            with self.assertRaisesRegex(ValueError, 'Conflicting OSC source alias'):
                osc.parse_entry(name, {'sources': [a, b]})
        self.assertEqual(len(osc.parse_entry(NAME, {'sources': [a, a]})['sources']), 1)

    def test_transient_fields(self):
        t = self.plan['transient']
        self.assertEqual(t['name'], '2099zz')
        self.assertAlmostEqual(t['ra'], 150.0)
        self.assertAlmostEqual(t['dec'], -30.5)
        self.assertEqual(t['disc_date'].isoformat(), '2099-01-02T12:00:00+00:00')
        self.assertEqual(t['disc_date_precision'], 'day')
        self.assertEqual((t['redshift'], t['redshift_err'], t['redshift_kind']), (0.0312, 0.0004, 'heliocentric'))
        self.assertEqual(t['spec_class'], 'SN Ia')
        self.assertEqual(t['mw_ebv'], 0.05)
        # The visual-band peak, not the brightest point in any band.
        self.assertEqual((t['abs_mag_peak'], t['abs_mag_peak_band']), (-19.3, 'V'))
        self.assertEqual(t['aliases'], [NAME, 'EX99abc'])
        self.assertEqual(t['host']['name'], 'NGC 99999')
        self.assertAlmostEqual(t['host']['ra'], 150.0 + 15.0 / 3600.0)

    def test_everything_is_kept(self):
        keys = {q['key'] for q in self.plan['quantities']}
        self.assertTrue({'alias', 'ra', 'dec', 'redshift', 'claimedtype', 'errors', 'maxabsmag'} <= keys)
        self.assertEqual(self.plan['extra'], {'futurekey': 'an unmapped top-level value'})
        cmb = [q for q in self.plan['quantities'] if q['key'] == 'redshift' and q['kind'] == 'cmb'][0]
        self.assertEqual((cmb['value'], cmb['value_float']), ('0.0300', 0.03))
        error = [q for q in self.plan['quantities'] if q['key'] == 'errors'][0]
        self.assertEqual(error['extra'], {'extra': 'dec'})
        self.assertEqual(len(self.plan['sources']), 3)
        self.assertEqual(self.plan['warnings'], [
            'spectrum 0 (sn2099zz-20990106.flm): 1 non-numeric fluxes stored as NaN',
            'spectrum 1 (no filename): no time; discovery/peak date used',
        ])

    def test_photometry(self):
        points = [p for s in self.plan['photometry_sets'] for p in s['points']]
        self.assertEqual(len(points), 5)
        kinds = sorted(osc.point_kind(p) for p in points)
        self.assertEqual(kinds, ['limit', 'magnitude', 'magnitude', 'radio', 'xray'])
        mag, asym = [p for p in points if p['band'] == 'B']
        self.assertEqual((mag['mag'], mag['mag_err'], mag['mag_sys']), (15.2, 0.03, 'Vega'))
        self.assertAlmostEqual(asym['mag_err'], 0.03)
        self.assertEqual(asym['quality_flags'], ['NOT_DIFFERENCED'])
        limit = [p for p in points if p['info']['upperlimit']][0]
        # A limit carries no mag_err (the light curve would count it as a detection) but its flux pair.
        self.assertIsNone(limit['mag_err'])
        self.assertEqual(limit['info']['e_magnitude'], 0.4)
        self.assertEqual((limit['flux'], limit['flux_err'], limit['flux_zero_point']), (3.3, 1.2, 23.9))
        xray = [p for p in points if osc.point_kind(p) == 'xray'][0]
        self.assertEqual((xray['mjd'], xray['info']['time_start'], xray['info']['time_end']), (88015.0, 88010.0, 88020.0))
        self.assertEqual((xray['info']['energy_low'], xray['info']['energy_high']), (0.5, 8.0))
        self.assertEqual(xray['band'], '0.5-8 keV')
        self.assertIsNone(xray['mag'])
        self.assertEqual(xray['info']['extra'], {'newphotkey': 'kept in extra'})
        radio = [p for p in points if osc.point_kind(p) == 'radio'][0]
        self.assertEqual(radio['band'], '8.5 GHz')

    def test_model_data_are_skipped(self):
        # Not imported yet (Ryan, 2026-10-28): only counted.
        self.assertEqual(self.plan['model_rows'], {'fits': 1, 'photometry': 2, 'quantities': 1})
        self.assertNotIn('velocity', {q['key'] for q in self.plan['quantities']})
        self.assertNotIn('models', self.plan)
        self.assertNotIn('models', self.plan['extra'] or {})

    def test_refereed_distance_and_tns_names(self):
        refereed = {s['alias']: s['refereed'] for s in self.plan['sources']}
        self.assertEqual(refereed, {'1': True, '2': None, '3': True})
        self.assertFalse(osc.is_refereed('2099ATel.1234....1A'))
        t = self.plan['transient']
        self.assertAlmostEqual(t['distance_mpc'], 0.0312 * osc.SPEED_OF_LIGHT_KMS / osc.HUBBLE_CONSTANT)
        self.assertEqual(t['distance_basis'], 'redshift')
        self.assertEqual(t['iau_names'], ['2099zz'])
        close = osc.parse_entry(NAME, entry(lumdist=[{'value': '15.0', 'u_value': 'Mpc', 'source': '1'}]))
        self.assertEqual((close['transient']['distance_mpc'], close['transient']['distance_basis']), (15.0, 'lumdist'))

    def test_spectra(self):
        first, second = self.plan['spectra']
        self.assertEqual([round(w, 3) for w, f, e in first['pixels']], [4000.0, 4005.0, 4010.0])
        self.assertEqual(sorted(first['quality_flags']), ['DEREDSHIFTED', 'NOT_FLUX_CALIBRATED'])
        self.assertEqual(first['info']['exclude'], {'above': '9000'})
        # No time: the discovery date stands in, flagged.
        self.assertTrue(second['info']['time_missing'])
        discovered = osc.parse_osc_date('2099/01/02.5')[0]
        self.assertAlmostEqual(second['mjd'], (discovered - osc.MJD_EPOCH).total_seconds() / 86400.0)
        self.assertEqual(second['wavelength_medium'], 'vacuum')
        self.assertEqual(second['pixels'][0], (5000.0, 2e-16, 1e-17))

    def test_helpers(self):
        self.assertEqual(osc.yse_name('SN1987A'), '1987A')
        self.assertEqual(osc.yse_name('ASASSN-13av'), 'ASASSN-13av')
        self.assertEqual(osc.yse_class_name('IIn'), 'SN IIn')
        self.assertEqual(osc.yse_class_name('Ic BL'), 'SN Ic-BL')
        self.assertEqual(osc.yse_class_name('TDE'), 'TDE')
        self.assertIsNone(osc.yse_class_name('Candidate'))
        self.assertIsNone(osc.yse_class_name('II?'))
        self.assertEqual(osc.parse_osc_date('1987/02')[1], 'month')
        self.assertEqual(osc.parse_osc_date('0185/12/07'), (None, None))
        self.assertAlmostEqual(osc.sexagesimal_to_degrees('-00:30:00', 'degrees', False), -0.5)
        self.assertAlmostEqual(osc.sexagesimal_to_degrees('150.5', 'degrees', True), 150.5)
        self.assertEqual(osc.time_to_mjd('2450000.5', 'JD'), 50000.0)
        self.assertEqual(osc_fetch.entry_key('<a id="LSQ12fhs">LSQ12fhs<_a>.json'), 'LSQ12fhs')
        self.assertEqual(osc_fetch.lookup({'SN2011fe': ('r', 'p')}, '2011fe'), ('r', 'p'))

    def test_plan_fields_match_the_models(self):
        def names(model):
            return {f.name for f in model._meta.get_fields()}

        self.assertLessEqual(set(osc.PHOT_INFO_FIELDS), names(TransientPhotDataCatalogInfo))
        self.assertLessEqual(set(osc.SPEC_INFO_FIELDS), names(TransientSpectrumCatalogInfo))
        self.assertLessEqual(set(osc.QUANTITY_FLOAT_FIELDS + osc.QUANTITY_TEXT_FIELDS + osc.QUANTITY_BOOL_FIELDS),
                             names(TransientCatalogQuantity))
        self.assertLessEqual(set(osc.SOURCE_FIELDS), names(CatalogSource))


class ExclusionAndNameTests(SimpleTestCase):
    """2026-11-26: test entries are skipped; names a latin1 column cannot hold are not queried."""

    def test_excluded_entries(self):
        for name in ('test_25_20171001', 'test20170930', 'test_Sladjana1_20171002', 'TEST_nikola_20171001',
                     'mbr144.26.1005', 'mbr145.32.271'):
            with self.subTest(name=name):
                self.assertIsNotNone(osc.excluded(name))
        for name in ('SN2011fe', 'PTF11kly', 'ASASSN-14lp', 'LSQ12test', 'mbr144'):
            with self.subTest(name=name):
                self.assertIsNone(osc.excluded(name))

    def test_lookup_names(self):
        self.assertEqual(lookup_names(['SN2010ab', 'SN 2010\u2013ab', 'caf\u00e9', '\u03b1 Cen']),
                         ['SN2010ab', 'caf\u00e9'])


class MatchingTests(SimpleTestCase):

    def test_bands(self):
        self.assertEqual(matching.normalize_band("r'"), 'r')
        self.assertEqual(matching.normalize_band('W1'), 'UVW1')
        self.assertNotEqual(matching.normalize_band('r'), matching.normalize_band('R'))

    def test_photometry(self):
        O = matching.Obs
        existing = [O('a', 100.000, 5, 'B', 15.0), O('b', 100.015, 5, 'B', 15.1), O('c', 100.0, 6, 'V', 15.0),
                    O('u', 200.0, 1, 'r', 18.0)]
        new = [O(1, 100.001, 5, 'B', 15.3),       # strong match, nearest is 'a'
               O(2, 100.014, 5, 'B', 14.0),       # strong: values may differ with reduction -> 'b'
               O(3, 100.0, 7, 'V', 15.0),         # another known instrument: no match
               O(4, 200.005, 1, 'r', 19.0),       # weak (Unknown), magnitudes too far apart
               O(5, 200.005, 1, 'r', 18.2),       # weak match
               O(6, 100.5, 5, 'B', 15.0)]         # too late
        found = {m.new.key: (m.existing.key, m.weak) for m in matching.match_photometry(new, existing, unknown_id=1)}
        self.assertEqual(found, {1: ('a', False), 2: ('b', False), 5: ('u', True)})

    def test_spectra_and_decisions(self):
        O = matching.Obs
        existing = [O('s', 100.0, 5, wavelength_min=3500, wavelength_max=9000)]
        found = matching.match_spectra([O(1, 100.3, 5, wavelength_min=8500, wavelength_max=10500),
                                        O(2, 100.3, 5, wavelength_min=4000, wavelength_max=9500)], existing)
        self.assertEqual([(m.new.key, m.existing.key) for m in found], [(2, 's')])
        self.assertEqual(matching.decide(None, True), matching.NEW)
        self.assertEqual(matching.decide(found[0], False), matching.KEPT_EXISTING)
        self.assertEqual(matching.decide(found[0], True), matching.SUPERSEDED_EXISTING)
        found[0].weak = True
        self.assertEqual(matching.decide(found[0], True), matching.REVIEW)




TNS_CSV = (
    '"2026-10-29 00:00:00"\n'
    '"objid","name_prefix","name","ra","declination","redshift","typeid","type","reporting_group",'
    '"discoverydate","internal_names"\n'
    '"1","SN","2099aaa","150.0001","-30.5001","0.031","1","SN Ia","ZTF","2099-01-02 12:00:00","EX99abc, ZTF99abc"\n'
    '"2","AT","2099bbb","10:00:00.00","+05:00:00.0","","","","ATLAS","2099-02-01 00:00:00","ATLAS99x"\n'
    '"3","SN","1987A","83.8667","-69.2697","","","SN II","","1987-02-24 00:00:00",""\n'
)


def _tns_file(directory, zipped=False):
    import zipfile

    path = os.path.join(directory, 'tns_public_objects.csv')
    with open(path, 'w') as handle:
        handle.write(TNS_CSV)
    if not zipped:
        return path
    with zipfile.ZipFile(path + '.zip', 'w') as archive:
        archive.write(path, 'tns_public_objects.csv')
    return path + '.zip'


class TNSPublicObjectsTests(SimpleTestCase):
    """#905: the bulk file of TNS public objects."""

    def test_index(self):
        tmp = tempfile.mkdtemp()
        for zipped in (False, True):
            objects = tns_public.PublicObjects.load(_tns_file(tmp, zipped))
            self.assertEqual(len(objects), 3)
            self.assertEqual(objects.name('SN 2099aaa')['objname'], '2099aaa')
            self.assertEqual(objects.name('1987A')['object_type'], {'name': 'SN II'})
            self.assertEqual([o['objname'] for o in objects.internal('ztf99abc')], ['2099aaa'])
            self.assertEqual([o['objname'] for o in objects.cone(150.0, -30.5, 3.0)], ['2099aaa'])
            self.assertEqual(objects.cone(150.0, -30.5, 0.1), [])
            sexagesimal = objects.name('2099bbb')
            self.assertAlmostEqual(sexagesimal['radeg'], 150.0)
            self.assertAlmostEqual(sexagesimal['decdeg'], 5.0)


class InstrumentRulesTests(SimpleTestCase):
    """#1003: Ryan's mappings and the automatic Telescope/Instrument."""

    def test_rules(self):
        rules = instruments.Rules.load()
        expected = {
            ('Sánchez', ''): ('Carlos Sánchez Telescope', 'Unknown'),
            ('Sanchez', ''): ('Carlos Sánchez Telescope', 'Unknown'),
            ('SDSS', ''): ('SDSS', 'SDSS'), ('PS1', ''): ('PS1', 'GPC1'), ('Pan-STARRS1', 'GPC'): ('PS1', 'GPC1'),
            ('Pan-STARRS2', ''): ('PS2', 'GPC2'), ('Catalina Schmidt', ''): ('CSS', 'CSS'),
            ('GAIA', 'Astrometric'): ('Gaia', 'Gaia'), ('kait2', ''): ('KAIT', 'KAIT2'),
            ('kait4', ''): ('KAIT', 'KAIT4'), ('P48', ''): ('P48', 'P48'), ('p48', ''): ('P48', 'P48'),
            ('PTF48', ''): ('P48', 'CFH12k'), ('PAIRITEL', ''): ('PAIRITEL', '2MASS'),
            ('nickel2', ''): ('Nickel', 'Nickel2'), ('Hubble', 'ACS'): ('HST', 'ACS'),
            # 2026-11-25: CfA, FLWO, MDM and Mt. Laguna strings
            ('CfA3_KEP', ''): ('1.2-m FLWO', 'KeplerCam'), ('', 'CfA3_KEP'): ('1.2-m FLWO', 'KeplerCam'),
            ('CfA4_KEP1', ''): ('1.2-m FLWO', 'KeplerCam1'), ('CfA3_MINI', ''): ('1.2-m FLWO', 'Minicam'),
            ('CfA3_4SH', ''): ('1.2-m FLWO', '4Shooter'), ('FLWO', 'KeplerCam'): ('1.2-m FLWO', 'KeplerCam'),
            ('MDM 1.3m+2.4m+SITe', ''): ('MDM 1.3m+2.4m', 'SITe'),
            ('Mt. Laguna 1m+Loral', ''): ('Mt. Laguna 1m', 'Loral'),
        }
        for (tel, inst), target in expected.items():
            with self.subTest(telescope=tel, instrument=inst):
                self.assertEqual(rules.rule_target(tel, inst)[:2], target)

    def test_automatic(self):
        rules = instruments.Rules.load()
        self.assertIsNone(rules.rule_target('Sánchez', 'ExampleCam'))
        self.assertIsNone(rules.rule_target('NTT', 'EFOSC'))
        self.assertEqual(rules.auto_target('NTT', 'EFOSC')[:2], ('NTT', 'EFOSC'))
        self.assertEqual(rules.auto_target('CTIO 4m', '')[:2], ('CTIO 4m', 'CTIO 4m'))
        self.assertEqual(rules.auto_target('', 'KEP1')[:2], ('KEP1', 'KEP1'))
        self.assertEqual(rules.auto_target('', 'ESO-NTT - EFOSC2-NTT')[:2], ('ESO-NTT', 'EFOSC2-NTT'))
        for tel, inst in (('', ''), ('', 'None'), ('', 'Other - Other')):
            self.assertIsNone(rules.auto_target(tel, inst))


def _setup_world(test_class, username):
    test_class.user = create_test_user(username)
    ensure_transient_statuses(test_class.user)
    audit = audit_fields(test_class.user)
    _, instrument, _ = create_instrument_stack(test_class.user, obs_group_name=username)
    test_class.telescope = instrument.telescope
    test_class.unknown, _ = Instrument.objects.get_or_create(name='Unknown', defaults={'telescope': instrument.telescope,
                                                                                       **audit})
    test_class.nocam, _ = Instrument.objects.get_or_create(name='NoCam', defaults={'telescope': instrument.telescope,
                                                                                   **audit})
    for name in ('SN Ia', 'SN II'):
        TransientClass.objects.get_or_create(name=name, defaults=audit)


def _existing_point(user, transient, instrument, mjd, band='B', mag=15.25):
    from YSE_App.models import ObservationGroup, PhotometricBand

    audit = audit_fields(user)
    group, _ = ObservationGroup.objects.get_or_create(name='YSE-test', defaults=audit)
    header = TransientPhotometry.objects.create(transient=transient, instrument=instrument, obs_group=group, **audit)
    band_row, _ = PhotometricBand.objects.get_or_create(instrument=instrument, name=band, defaults=audit)
    return TransientPhotData.objects.create(photometry=header, band=band_row, obs_date=osc.mjd_to_datetime(mjd),
                                            mag=mag, mag_err=0.05, **audit)


class OSCWriterTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        _setup_world(cls, 'osc_import_test')

    def apply(self, data=None, name=NAME):
        plan = osc.parse_entry(name, data or entry(), origin='test/%s.json' % name)
        return Writer(self.user).apply_entry(plan)

    def test_catalog_quantities_survive_download_and_plot(self):
        from YSE_App.services.download_stream import serialized_rows
        from YSE_App.services.catalog_photometry import native_values
        from YSE_App import view_utils

        self.apply()
        rows = TransientPhotData.objects.select_related('catalog_info', 'band__instrument')
        records = [r['fields']['osc'] for r in serialized_rows(rows)]
        limit = next(r for r in records if r.get('limit'))
        self.assertAlmostEqual(limit['flux_limit'], 10**(0.4*(23.9-22.5)))
        self.assertEqual(limit['upperlimitsigma'], 3)
        radio = rows.get(catalog_info__frequency=8.5)
        self.assertEqual(list(native_values(radio.catalog_info)), [('fluxdensity', 120, 'µJy', 20)])
        view_utils._load_heavy_plot_stack()
        self.assertEqual(len(view_utils._native_panels(rows, 400)), 2)
        writer = Writer(self.user)
        self.assertNotEqual(writer.band(self.nocam, 'R'), writer.band(self.nocam, 'r'))

    def test_unabsorbed_xray_flux_units(self):
        from YSE_App.services.catalog_photometry import native_values
        from YSE_App import view_utils

        data = entry()
        xray = next(p for p in data['photometry'] if 'energy' in p)
        xray.update(unabsorbedflux='2e-14', e_unabsorbedflux='3e-15')
        self.apply(data=data)
        row = TransientPhotData.objects.select_related('catalog_info', 'band__instrument').get(
            catalog_info__unabsorbedflux__isnull=False)
        info = row.catalog_info
        self.assertIn(('unabsorbedflux', 2e-14, 'ergs/s/cm^2', 3e-15), list(native_values(info)))
        view_utils._load_heavy_plot_stack()
        self.assertEqual(len(view_utils._native_panels([row], 400)), 2)
        info.u_flux = None
        self.assertIsNone(info.u_unabsorbedflux)
        info.extra = {'u_unabsorbedflux': 'W/m²'}
        self.assertEqual(info.u_unabsorbedflux, 'W/m²')

    def test_new_transient_takes_everything_from_the_osc(self):
        result = self.apply()
        self.assertTrue(result['created'])
        t = Transient.objects.get(name='2099zz')
        self.assertEqual(t.status.name, 'Ignore')
        self.assertEqual(t.obs_group.name, 'OSC')
        self.assertEqual((t.redshift, t.redshift_source), (0.0312, 'OSC'))
        self.assertEqual(t.mw_ebv, 0.05)
        self.assertEqual(t.best_spec_class.name, 'SN Ia')
        self.assertEqual(t.disc_date.isoformat(), '2099-01-02T12:00:00+00:00')
        self.assertEqual(set(AlternateTransientNames.objects.filter(transient=t).values_list('name', flat=True)),
                         {NAME, 'EX99abc'})

        entry_row = CatalogEntry.objects.get(catalog='OSC', entry_name=NAME)
        self.assertTrue(entry_row.created_transient)
        self.assertEqual(entry_row.tns_status, CatalogEntry.TNS_PENDING)
        self.assertEqual(entry_row.import_values['iau_names'], ['2099zz'])
        self.assertEqual(entry_row.extra, {'futurekey': 'an unmapped top-level value'})
        self.assertEqual(CatalogEntrySource.objects.filter(entry=entry_row).count(), 3)
        self.assertTrue(CatalogSource.objects.get(bibcode='2099ApJ...1..1A').refereed)
        z = TransientCatalogQuantity.objects.get(transient=t, key='redshift', kind='heliocentric')
        self.assertEqual((z.value, z.e_value), ('0.0312', 0.0004))

        # About 134 Mpc: the OSC host is not linked; Prost/Blast decide (#893).
        self.assertIsNone(t.host)
        self.assertEqual(entry_row.host_check['status'], 'prost_blast_precedence')

        points = TransientPhotData.objects.filter(photometry__transient=t)
        self.assertEqual(points.count(), 5)
        self.assertEqual(TransientPhotDataCatalogInfo.objects.filter(phot_data__in=points).count(), 5)
        limit = points.get(catalog_info__upperlimit=True)
        self.assertIsNone(limit.mag_err)
        self.assertEqual((limit.flux, limit.flux_zero_point), (3.3, 23.9))
        self.assertEqual(limit.band.instrument.name, 'Unknown')
        self.assertEqual(points.filter(band__name='B').first().photometry.instrument, self.nocam)
        xray = points.get(catalog_info__energy_low=0.5)
        self.assertEqual(xray.catalog_info.extra, {'newphotkey': 'kept in extra'})
        self.assertEqual(points.get(catalog_info__includeshost=True).quality_mask, int(PhotFlag.NOT_DIFFERENCED))
        for header in TransientPhotometry.objects.filter(transient=t):
            self.assertEqual(list(header.groups.values_list('name', flat=True)), [PUBLIC_COLLABORATION_GROUP_NAME])
            self.assertTrue(TransientPhotometryCatalogInfo.objects.filter(photometry=header, entry=entry_row).exists())

        # Spectra are arrays, not pixel rows (#492).
        spectra = TransientSpectrum.objects.filter(transient=t)
        self.assertEqual(spectra.count(), 2)
        self.assertFalse(TransientSpecData.objects.filter(spectrum__in=spectra).exists())
        first = spectra.get(catalog_info__filename='sn2099zz-20990106.flm')
        w, f, e = spectrum_arrays.arrays_for([first.id])[first.id]
        self.assertEqual(list(w), [4000.0, 4005.0, 4010.0])
        self.assertIsNone(e)
        self.assertTrue(first.quality_mask & int(SpecFlag.DEREDSHIFTED))
        self.assertTrue(first.quality_mask & int(SpecFlag.WAVELENGTH_MEDIUM_UNKNOWN))
        self.assertEqual(list(first.groups.values_list('name', flat=True)), [PUBLIC_COLLABORATION_GROUP_NAME])

        # No model data (#892, not yet).
        self.assertFalse(TransientCatalogQuantity.objects.filter(transient=t, key='velocity').exists())
        self.assertEqual(result['model_rows_skipped'], {'fits': 1, 'photometry': 2, 'quantities': 1})

    def test_close_object_gets_the_osc_host(self):
        self.apply(entry(lumdist=[{'value': '15.0', 'u_value': 'Mpc', 'source': '1'}]))
        t = Transient.objects.get(name='2099zz')
        self.assertEqual(t.host.name, 'NGC 99999')
        self.assertEqual(CatalogEntry.objects.get().host_check['status'], 'link_osc_host')

    def test_no_listed_distance_counts_as_far(self):
        self.apply(entry(redshift=[]))
        self.assertIsNone(Transient.objects.get(name='2099zz').host)
        self.assertEqual(CatalogEntry.objects.get().host_check['status'], 'prost_blast_precedence')

    def test_existing_transient_only_gains_data(self):
        existing = create_minimal_transient(self.user, name='2099zz', ra=150.001, dec=-30.5, status_name='Watch')
        existing.redshift = 0.5
        existing.save()
        result = self.apply()
        self.assertFalse(result['created'])
        existing.refresh_from_db()
        self.assertEqual((existing.status.name, existing.ra, existing.redshift), ('Watch', 150.001, 0.5))
        self.assertIsNone(existing.mw_ebv)
        self.assertIsNone(existing.best_spec_class)
        self.assertIsNone(existing.host)
        entry_row = CatalogEntry.objects.get()
        self.assertFalse(entry_row.created_transient)
        self.assertIsNone(entry_row.tns_status)
        self.assertEqual(TransientPhotData.objects.filter(photometry__transient=existing).count(), 5)

    def test_duplicate_from_refereed_paper_supersedes_yse(self):
        existing = create_minimal_transient(self.user, name='2099zz', ra=150.0, dec=-30.5)
        ours = _existing_point(self.user, existing, self.nocam, 88000.505)
        result = self.apply()
        self.assertEqual(result['photometry'].get(matching.SUPERSEDED_EXISTING), 1)
        ours.refresh_from_db()
        self.assertTrue(ours.quality_mask & int(PhotFlag.REJECTED))
        match = CatalogDataMatch.objects.get(existing_phot_data=ours)
        self.assertEqual((match.decision, match.weak, match.previous_quality_mask), ('superseded_existing', False, 0))
        self.assertIsNotNone(match.catalog_phot_data)
        # Reverting restores YSE's point.
        call_command('import_osc', '--revert', NAME, '--apply', '--database', guard.database_name(), stdout=StringIO())
        ours.refresh_from_db()
        self.assertEqual(ours.quality_mask, 0)
        self.assertFalse(CatalogEntry.objects.exists())

    def test_duplicate_from_unrefereed_source_keeps_yse(self):
        existing = create_minimal_transient(self.user, name='2099zz', ra=150.0, dec=-30.5)
        ours = _existing_point(self.user, existing, self.nocam, 88000.505)
        data = entry()
        data['sources'][0] = {'name': '2099ATel.1234....1A', 'bibcode': '2099ATel.1234....1A', 'alias': '1'}
        result = self.apply(data)
        self.assertEqual(result['photometry'].get(matching.KEPT_EXISTING), 1)
        ours.refresh_from_db()
        self.assertEqual(ours.quality_mask, 0)
        match = CatalogDataMatch.objects.get(existing_phot_data=ours)
        self.assertIsNone(match.catalog_phot_data)
        self.assertEqual(match.catalog_record['mag'], 15.2)
        self.assertEqual(TransientPhotData.objects.filter(photometry__transient=existing).count(), 5)  # 4 OSC + ours

    def test_reimport_preview_and_large_photometric_difference(self):
        t = create_minimal_transient(self.user, name='2099zz', ra=150.0, dec=-30.5)
        old = _existing_point(self.user, t, self.nocam, 88000.505, mag=18.)
        result = self.apply()
        self.assertEqual(result['photometry']['review'], 1)
        old.refresh_from_db()
        self.assertFalse(old.quality_mask & int(PhotFlag.REJECTED))
        preview = preview_entry(osc.parse_entry(NAME, entry()))
        self.assertEqual(preview['photometry'], result['photometry'])
        self.assertEqual(preview['spectra'], result['spectra'])

    def test_reimport_replaces_its_own_rows(self):
        self.apply()
        t = Transient.objects.get(name='2099zz')

        def state():
            return (TransientPhotData.objects.filter(photometry__transient=t).count(),
                    TransientSpectrum.objects.filter(transient=t).count(),
                    TransientCatalogQuantity.objects.filter(transient=t).count(),
                    AlternateTransientNames.objects.filter(transient=t).count(), CatalogSource.objects.count())

        before = state()
        result = self.apply()
        self.assertFalse(result['created'])
        self.assertEqual(result['matched_by'], 'imported before')
        self.assertEqual(before, state())
        entry_row = CatalogEntry.objects.get()
        self.assertTrue(entry_row.created_transient)  # carried over
        self.assertEqual(entry_row.tns_status, CatalogEntry.TNS_PENDING)
        self.assertFalse(CatalogDataMatch.objects.exists())  # its own earlier rows are not duplicates

    def test_match_by_alias_and_by_position(self):
        by_alias = create_minimal_transient(self.user, name='EX99abc', ra=1.0, dec=1.0)
        self.assertEqual(self.apply()['transient'], by_alias.name)
        CatalogEntry.objects.all().delete()
        other_plan = osc.parse_entry('SN2099yy', entry(alias=[], name='SN2099yy'))
        near = create_minimal_transient(self.user, name='nearby-candidate', ra=150.0 + 0.5 / 3600, dec=-30.5)
        self.assertEqual(preview_entry(other_plan)['transient'], near)
        self.assertIsNone(preview_entry(other_plan, match_radius=0)['transient'])

    def test_entry_without_position_or_match_is_refused(self):
        writer = Writer(self.user)
        with self.assertRaises(EntryNotImported):
            writer.apply_entry(osc.parse_entry(NAME, entry(ra=[], dec=[])))
        self.assertFalse(CatalogEntry.objects.exists())
        # The writer's caches were dropped with the rolled-back entry.
        self.assertTrue(writer.apply_entry(osc.parse_entry(NAME, entry()))['created'])

    def test_instrument_aliases(self):
        # Alias rows (with optional time ranges) win; then an instrument of that name; then Unknown.
        audit = audit_fields(self.user)
        ptf = Instrument.objects.create(name='CFH12k-test', telescope=self.telescope, **audit)
        ztf = Instrument.objects.create(name='ZTF-Cam-test', telescope=self.telescope, **audit)
        CatalogInstrumentAlias.objects.create(telescope='P48', instrument='', mjd_max=58194, yse_instrument=ptf, **audit)
        CatalogInstrumentAlias.objects.create(telescope='p48', instrument='', mjd_min=58194, yse_instrument=ztf, **audit)
        resolver = instruments.InstrumentResolver()
        self.assertEqual(resolver.resolve('P48', None, 58193.99), ptf)
        self.assertEqual(resolver.resolve('P48', None, 58194.01), ztf)
        self.assertEqual(resolver.resolve('P48', None, 56000), ptf)
        self.assertEqual(resolver.resolve('P48', None, 59000), ztf)
        self.assertEqual(resolver.resolve(None, 'Nowhere 1m - NoCam'), self.nocam)
        self.assertEqual(resolver.resolve('Elsewhere', 'Nothing'), self.unknown)

    def test_generic_gmos_ignores_legacy_site_alias(self):
        audit = audit_fields(self.user)
        camera = Instrument.objects.create(name='GMOS', telescope=self.telescope, **audit)
        CatalogInstrumentAlias.objects.create(telescope='Gemini', instrument='GMOS', yse_instrument=camera, **audit)
        self.assertEqual(instruments.InstrumentResolver().resolve('Gemini', 'GMOS'), self.unknown)

    def test_sanchez_with_one_stored_spelling(self):
        # Simulate a database that retains only one of the two alias strings.
        for stored in ('Sanchez', 'Sánchez'):
            with self.subTest(stored=stored):
                counts = Counter({('photometry', stored, ''): 1})
                instruments.apply_plan(instruments.plan(counts, instruments.Rules.load()), self.user)
                resolver = instruments.InstrumentResolver()
                camera = resolver.resolve('Sánchez', None)
                self.assertEqual(camera, resolver.resolve('Sanchez', ''))
                self.assertEqual((camera.telescope.name, camera.name), ('Carlos Sánchez Telescope', 'Unknown'))
                self.assertEqual(resolver.resolve('', ''), self.unknown)
                CatalogInstrumentAlias.objects.filter(yse_instrument=camera).delete()

    def test_duplicate_target_is_held_until_alias_identifies_one_camera(self):
        audit = audit_fields(self.user)
        rules = instruments.Rules({'rules': [dict(telescope='Combined', target_telescope=self.telescope.name,
                                                  target_instrument='DuplicateCam')]})
        counts = Counter({('photometry', 'Combined', ''): 3})
        stale = instruments.plan(counts, rules)
        for _ in range(2):
            camera = Instrument.objects.create(name='DuplicateCam', telescope=self.telescope, **audit)
        rows = instruments.plan(counts, rules)
        self.assertEqual(rows[0].action, 'review')
        self.assertIn('review duplicate', instruments.describe(rows[0]))
        for planned in (stale, rows):
            self.assertEqual(instruments.apply_plan(planned, self.user), {'held for review': 1})
        self.assertEqual(Instrument.objects.filter(name='DuplicateCam').count(), 2)
        CatalogInstrumentAlias.objects.create(telescope='Combined', instrument='', yse_instrument=camera, **audit)
        self.assertEqual(instruments.plan(counts, rules)[0].yse_instrument, camera)

    def test_p48_header_camera_is_unambiguous_only_when_one_copy_has_headers(self):
        from YSE_App.models import ObservationGroup

        audit = audit_fields(self.user)
        tel = self.telescope
        tel.name = 'P48'
        tel.save(update_fields=['name'])
        rows = [Instrument.objects.create(name='CFH12k', telescope=tel, **audit) for _ in range(2)]
        counts = Counter({('photometry', 'P48+CFH12k', ''): 2})
        rules = instruments.Rules.load()
        self.assertEqual(instruments.plan(counts, rules)[0].action, 'review')
        self.apply()
        group = ObservationGroup.objects.create(name='Synthetic P48', **audit)
        for camera in rows:
            TransientPhotometry.objects.create(transient=CatalogEntry.objects.get(entry_name=NAME).transient,
                                               instrument=camera, obs_group=group, **audit)
            result = instruments.plan(counts, rules)[0]
            if camera == rows[0]:
                self.assertEqual(result.yse_instrument, camera)
            else:
                self.assertEqual(result.action, 'review')

    def test_plan_and_apply_from_a_census(self):
        # #1003: rules first, then an existing instrument of that name, then Telescope/Instrument.
        audit = audit_fields(self.user)
        gpc1 = Instrument.objects.create(name='GPC1', telescope=self.telescope, **audit)
        counts = Counter({('photometry', 'PS1', ''): 50, ('photometry', 'Pan-STARRS1', 'GPC'): 5,
                          ('photometry', 'kait3', ''): 7, ('photometry', 'CTIO 4m', ''): 4,
                          ('photometry', 'Nowhere 1m', 'NoCam'): 3, ('spectra', '', 'ESO-NTT - EFOSC2-NTT'): 2,
                          ('photometry', '', ''): 9, ('spectra', '', 'Other - Other'): 1})
        rows = {(r.telescope, r.instrument): r for r in instruments.plan(counts, instruments.Rules.load())}
        self.assertEqual((rows[('PS1', '')].action, rows[('PS1', '')].yse_instrument), ('use', gpc1))
        self.assertEqual(rows[('Pan-STARRS1', 'GPC')].yse_instrument, gpc1)
        self.assertEqual(rows[('kait3', '')].target[:2], ('KAIT', 'KAIT3'))
        self.assertEqual((rows[('CTIO 4m', '')].action, rows[('CTIO 4m', '')].target.how), ('create', 'auto'))
        self.assertEqual(rows[('Nowhere 1m', 'NoCam')].yse_instrument, self.nocam)
        self.assertEqual(rows[('', 'ESO-NTT - EFOSC2-NTT')].target[:2], ('ESO-NTT', 'EFOSC2-NTT'))
        self.assertEqual(rows[('', '')].action, 'unknown')
        self.assertEqual(rows[('', 'Other - Other')].action, 'unknown')

        done = instruments.apply_plan(rows.values(), self.user)
        self.assertEqual(done['instruments created'], 3)  # KAIT3, CTIO 4m, EFOSC2-NTT
        self.assertEqual(done['aliases'], 6)
        again = instruments.apply_plan(instruments.plan(counts, instruments.Rules.load()), self.user)
        self.assertNotIn('instruments created', again)  # idempotent
        resolver = instruments.InstrumentResolver()
        self.assertEqual(resolver.resolve('kait3', None).name, 'KAIT3')
        self.assertEqual(resolver.resolve('kait3', None).telescope.name, 'KAIT')
        self.assertEqual(resolver.resolve('PS1', ''), gpc1)
        self.assertEqual(resolver.resolve('', ''), self.unknown)

class FakeTNS:
    def __init__(self, objects, cone=()):
        self.objects, self.cone, self.calls = objects, list(cone), []

    def get_object(self, name, photometry=False, spectra=False):
        self.calls.append(('get', name))
        return self.objects.get(name, {})

    def search(self, ra, dec, radius_arcsec=3.0, **extra):
        self.calls.append(('search', round(ra, 3), round(dec, 3)))
        return [{'objname': n} for n in self.cone]


class OSCTNSCheckTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        _setup_world(cls, 'osc_tns_test')

    def setUp(self):
        # An object with no TNS name in the OSC, classified II there; TNS knows it as 2099aaa, an Ia.
        data = entry(alias=[{'value': 'EX99abc', 'source': '2'}], claimedtype=[{'value': 'II', 'source': '1'}])
        Writer(self.user).apply_entry(osc.parse_entry('EX99abc', data))
        self.transient = Transient.objects.get(name='EX99abc')
        self.reply = {'objname': '2099aaa', 'radeg': 150.0001, 'decdeg': -30.5001, 'object_type': {'name': 'SN Ia'}}

    def test_fiber_position_never_used_for_cone_or_import_match(self):
        from YSE_App.catalog_import import positions
        from YSE_App.catalog_import.osc_writer import match_transient

        current = CatalogEntry.objects.get()
        plan = osc.parse_entry('OtherSynthetic', entry(alias=[]))
        plan['transient'].update(ra=self.transient.ra, dec=self.transient.dec, iau_names=[], aliases=[])
        self.assertEqual(match_transient(plan)[0], self.transient)
        plan['extra'] = {'yse_position': {'approximate': True, 'note': 'fiber',
                                          'ra': self.transient.ra, 'dec': self.transient.dec}}
        self.assertIsNone(match_transient(plan)[0])
        current.extra = plan['extra']
        current.save(update_fields=['extra'])
        self.assertEqual(positions.position_note(self.transient), 'fiber')
        plan['extra'] = None
        self.assertIsNone(match_transient(plan)[0])
        self.assertIsNone(osc_tns._lookup(current, None, None)[0])
        self.assertIsNone(osc_tns._lookup_bulk(current, tns_public.PublicObjects([]))[0])

    def test_cone_search_hit_renames_and_takes_tns_values(self):
        client = FakeTNS({'2099aaa': self.reply}, cone=['2099aaa'])
        osc_tns.run(dry_run=True, client=client, interval=0)
        self.assertEqual(CatalogEntry.objects.get().tns_status, CatalogEntry.TNS_PENDING)  # dry run
        osc_tns.run(dry_run=False, client=client, interval=0, user=self.user)
        t = Transient.objects.get(pk=self.transient.pk)
        self.assertEqual((t.name, t.ra, t.dec, t.TNS_spec_class, t.best_spec_class.name),
                         ('2099aaa', 150.0001, -30.5001, 'SN Ia', 'SN Ia'))
        self.assertTrue(AlternateTransientNames.objects.filter(transient=t, name='EX99abc').exists())
        entry_row = CatalogEntry.objects.get()
        self.assertEqual((entry_row.tns_status, entry_row.tns_name), (CatalogEntry.TNS_UPDATED, '2099aaa'))
        self.assertEqual(osc_tns.pending_entries().count(), 0)

    def test_values_changed_by_hand_are_kept(self):
        self.transient.ra = 150.002
        self.transient.save()
        osc_tns.run(dry_run=False, client=FakeTNS({'2099aaa': self.reply}, cone=['2099aaa']), interval=0, user=self.user)
        t = Transient.objects.get(pk=self.transient.pk)
        self.assertEqual((t.name, t.ra), ('2099aaa', 150.002))

    def test_bulk_file_matches_by_internal_name_without_requests(self):
        objects = tns_public.PublicObjects.load(_tns_file(tempfile.mkdtemp()))
        counts = osc_tns.run(dry_run=False, objects=objects, user=self.user)
        self.assertEqual(counts['checked'], 1)
        t = Transient.objects.get(pk=self.transient.pk)
        self.assertEqual((t.name, t.ra, t.TNS_spec_class), ('2099aaa', 150.0001, 'SN Ia'))
        entry_row = CatalogEntry.objects.get()
        self.assertEqual(entry_row.tns_status, CatalogEntry.TNS_UPDATED)
        self.assertIn('internal name EX99abc', entry_row.tns_note)

    def test_bulk_file_command(self):
        path = _tns_file(tempfile.mkdtemp(), zipped=True)
        out = StringIO()
        call_command('osc_tns_check', '--tns-file', path, '--max', '0', stdout=out)
        self.assertIn('TNS file %s: 3 objects' % path, out.getvalue())
        self.assertIn('would update', out.getvalue())
        self.assertEqual(CatalogEntry.objects.get().tns_status, CatalogEntry.TNS_PENDING)
        call_command('osc_tns_check', '--tns-file', path, '--max', '0', '--apply', '--database', guard.database_name(),
                     stdout=StringIO())
        self.assertEqual(Transient.objects.get(pk=self.transient.pk).name, '2099aaa')

    def test_conflict_and_not_found(self):
        create_minimal_transient(self.user, name='2099aaa', ra=1.0, dec=1.0)
        osc_tns.run(dry_run=False, client=FakeTNS({'2099aaa': self.reply}, cone=['2099aaa']), interval=0, user=self.user)
        self.assertEqual(CatalogEntry.objects.get().tns_status, CatalogEntry.TNS_CONFLICT)
        self.assertEqual(Transient.objects.get(pk=self.transient.pk).name, 'EX99abc')

        CatalogEntry.objects.update(tns_status=CatalogEntry.TNS_PENDING)
        osc_tns.run(dry_run=False, client=FakeTNS({}, cone=[]), interval=0, user=self.user)
        self.assertEqual(CatalogEntry.objects.get().tns_status, CatalogEntry.TNS_NOT_FOUND)


class ImportOSCCommandTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        _setup_world(cls, 'osc_import_cmd')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, NAME + '.json')
        with open(self.path, 'w') as handle:
            json.dump({NAME: ENTRY}, handle)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_writes_nothing(self):
        out = StringIO()
        call_command('import_osc', self.tmp.name, stdout=out)
        self.assertIn('would create 2099zz', out.getvalue())
        self.assertIn('Dry run: 1 entries', out.getvalue())
        self.assertFalse(Transient.objects.filter(name='2099zz').exists())
        self.assertFalse(CatalogEntry.objects.exists())
        self.assertFalse(CatalogImportAttempt.objects.exists())

    def test_dry_run_skips_excluded_entries_and_odd_names(self):
        with open(os.path.join(self.tmp.name, 'test_5_20171001.json'), 'w') as handle:
            json.dump({'test_5_20171001': entry(name='test_5_20171001')}, handle)
        with open(os.path.join(self.tmp.name, 'SN2099yy.json'), 'w') as handle:
            json.dump({'SN2099yy': entry(name='SN2099yy', alias=[{'value': 'SN2099yy', 'source': '1'},
                                                                 {'value': 'PSN J10\u2013x', 'source': '1'}])}, handle)
        out, err = StringIO(), StringIO()
        call_command('import_osc', self.tmp.name, '--quiet', stdout=out, stderr=err)
        self.assertIn('test_5_20171001: skip: excluded', out.getvalue())
        self.assertIn('SN2099yy: would create', out.getvalue())
        self.assertIn('Dry run: 3 entries, 0 written (0 new transients), 0 failed, 1 excluded', out.getvalue())
        self.assertEqual(err.getvalue(), '')

    def test_apply_records_attempts_and_retries_failures(self):
        broken = os.path.join(self.tmp.name, 'SN2099yy.json')
        with open(broken, 'w') as handle:
            handle.write('{not json')
        out, err = StringIO(), StringIO()
        call_command('import_osc', self.tmp.name, '--apply', '--user', self.user.username, '--no-tns',
                     '--database', guard.database_name(),
                     stdout=out, stderr=err)
        self.assertIn('created 2099zz', out.getvalue())
        self.assertIn('failures by stage: parse 1', out.getvalue())
        failed = CatalogImportAttempt.objects.get(entry_key='SN2099yy')
        self.assertEqual((failed.stage, failed.status, failed.attempts), ('parse', 'failed', 1))
        self.assertEqual(CatalogImportAttempt.objects.get(entry_key=NAME).status, 'ok')

        with open(broken, 'w') as handle:
            json.dump({'SN2099yy': entry(alias=[], name='SN2099yy', ra=[{'value': '11:00:00', 'source': '1'}])}, handle)
        call_command('import_osc', '--retry-failed', '--apply', '--user', self.user.username, '--no-tns',
                     '--database', guard.database_name(),
                     stdout=StringIO(), stderr=StringIO())
        retried = CatalogImportAttempt.objects.get(entry_key='SN2099yy')
        self.assertEqual((retried.status, retried.attempts), ('ok', 2))
        self.assertTrue(CatalogEntry.objects.filter(entry_name='SN2099yy').exists())


class DatabaseGuardTests(TestCase):
    """#904: writing commands name the database first."""

    @classmethod
    def setUpTestData(cls):
        _setup_world(cls, 'osc_guard_test')

    def test_apply_needs_the_database_name(self):
        path = os.path.join(tempfile.mkdtemp(), NAME + '.json')
        with open(path, 'w') as handle:
            json.dump({NAME: ENTRY}, handle)
        for extra in ([], ['--database', 'some_other_db']):
            with self.assertRaises(CommandError):
                call_command('import_osc', path, '--apply', '--user', self.user.username, '--no-tns', *extra,
                             stdout=StringIO())
        self.assertFalse(CatalogEntry.objects.exists())
        for command, args in (('catalog_instruments', ['--census', path, '--load', '--apply',
                                                       '--user', self.user.username]),
                              ('osc_tns_check', ['--apply'])):
            with self.assertRaises(CommandError):
                call_command(command, *args, stdout=StringIO())

    def test_dry_run_names_the_database(self):
        path = os.path.join(tempfile.mkdtemp(), NAME + '.json')
        with open(path, 'w') as handle:
            json.dump({NAME: ENTRY}, handle)
        out = StringIO()
        call_command('catalog_instruments', '--census', path, '--load', stdout=out)
        self.assertIn('Using database %s' % guard.database_name(), out.getvalue())


class ReportSummaryTests(SimpleTestCase):
    """#906: a dry-run report summarised for review."""

    def _report(self):
        plan = osc.parse_entry(NAME, entry())
        lines = [
            {'entry': NAME, 'counts': osc.plan_counts(plan), 'warnings': plan['warnings'],
             'preview': {'action': 'add data to 2099zz (matched by name 2099zz)',
                         'instruments': {'Nowhere 1m / NoCam': 'Unknown'},
                         'photometry': {'new': 3, 'kept_existing': 1, 'superseded_existing': 1},
                         'spectra': {'new': 2}, 'host': {'status': 'discrepant', 'osc_host': 'NGC 99999'}}},
            {'entry': 'SN2099yy', 'origin': 'x/SN2099yy.json', 'stage': 'parse', 'error': 'unreadable'},
        ]
        path = os.path.join(tempfile.mkdtemp(), 'report.jsonl')
        with open(path, 'w') as handle:
            handle.write('\n'.join(json.dumps(line) for line in lines) + '\n')
        return path

    def test_summary_and_review_files(self):
        lines = list(report.read(self._report()))
        summary = report.summarise(lines)
        self.assertEqual(summary['entries'], 1)
        self.assertEqual(summary['failures_by_stage'], {'parse': 1})
        self.assertEqual(summary['actions'], {'would add data': 1})
        self.assertEqual(summary['photometry_decisions']['superseded_existing'], 1)
        self.assertEqual(summary['host'], {'discrepant': 1})
        self.assertEqual(summary['unknown_instruments'], {'Nowhere 1m / NoCam': 1})
        self.assertEqual(summary['warnings']['non-numeric fluxes stored as NaN'], 1)
        out_dir = tempfile.mkdtemp()
        counts = report.write_review_files(lines, out_dir)
        self.assertEqual(counts, {'review_duplicates.csv': 1, 'host_discrepancies.csv': 1, 'failures.csv': 1,
                                  'sample_matches.csv': 1})

    def test_excluded_and_preview_failures(self):
        lines = [{'entry': 'test_1', 'excluded': '^test', 'counts': {}},
                 {'entry': NAME, 'counts': {}, 'warnings': [], 'error': 'OperationalError()', 'stage': 'preview'}]
        summary = report.summarise(lines)
        self.assertEqual(summary['actions'], {'excluded': 1, 'failed': 1})
        self.assertEqual(summary['failures_by_stage'], {'preview': 1})

    def test_latest_keeps_last_line_per_entry(self):
        lines = [{'entry': 'A', 'counts': {}, 'preview': {'action': 'create A'}},
                 {'entry': 'B', 'origin': 'x/B.json', 'stage': 'parse', 'error': 'bad'},
                 {'entry': 'A', 'counts': {}, 'preview': {'action': 'add data to A (matched by name A)'}},
                 {'entry': 'C', 'counts': {}}]
        kept, repeated = report.latest(lines)
        self.assertEqual(repeated, 1)
        self.assertEqual([line['entry'] for line in kept], ['B', 'A', 'C'])
        self.assertEqual(kept[1]['preview']['action'], 'add data to A (matched by name A)')

    def test_command_reports_repeated_runs(self):
        path = self._report()
        with open(path) as handle:
            text = handle.read()
        with open(path, 'a') as handle:
            handle.write(text)
        out, err = StringIO(), StringIO()
        call_command('osc_report_summary', path, stdout=out, stderr=err)
        self.assertIn('entries: 1', out.getvalue())
        self.assertIn('2 older lines', err.getvalue())

    def test_pilot_candidates(self):
        def line(name, action, **preview):
            return {'entry': name, 'counts': {}, 'preview': dict(preview, action=action)}
        lines = [
            line('SN2011fe', 'add data to 2011fe (matched by name 2011fe)', photometry={'superseded_existing': 2}),
            line('SN2001aa', 'skip: no match and no position'),
            line('SN2002bb', 'add data to 2002bb (matched by name 2002bb)', photometry={'superseded_existing': 1}),
            line('PS1-13abc', 'add data to 2013xyz (matched by alternate name PS1-13abc)'),
            line('SN2003cc', 'create SN2003cc', host={'status': 'discrepant', 'distance_mpc': 20.0}),
            line('SN2004dd', 'create SN2004dd', host={'status': 'consistent', 'distance_mpc': 80.0}),
            {'entry': 'SN2005ee', 'counts': {}, 'error': 'boom', 'stage': 'preview',
             'preview': {'action': 'skip: no match and no position'}},
        ]
        picked = dict(report.pilot_candidates(lines, skip=['SN2011fe']))
        self.assertEqual(picked['no position'], 'SN2001aa')
        self.assertEqual(picked['no IAU name, matched by alternate name'], 'PS1-13abc')
        self.assertEqual(picked['superseded_existing'], 'SN2002bb')
        self.assertIsNone(picked['review'])
        self.assertEqual(picked['host at or within 20 Mpc'], 'SN2003cc')
        self.assertEqual(picked['host farther than 20 Mpc'], 'SN2004dd')

    def test_command_pilot(self):
        out, err = StringIO(), StringIO()
        call_command('osc_report_summary', self._report(), '--pilot', 'SN2011fe', 'SN1987A', stdout=out, stderr=err)
        self.assertEqual(out.getvalue().strip(), 'SN2011fe SN1987A %s' % NAME)
        self.assertIn('superseded_existing', err.getvalue())
        self.assertIn('(none in this report)', err.getvalue())

    def test_command(self):
        out = StringIO()
        call_command('osc_report_summary', self._report(), stdout=out)
        self.assertIn('entries: 1', out.getvalue())
        self.assertIn('superseded_existing', out.getvalue())


class OriginTests(SimpleTestCase):
    def test_sites_and_spellings(self):
        for dec, tel, camera in [
                ('+40:00:01', 'Gemini North', 'GMOS-N'), ('-40:00:01', 'Gemini South', 'GMOS-S'),
                ('40', 'Gemini', 'GMOS'), ('-40', 'Gemini', 'GMOS'), ('91', 'Gemini', 'GMOS'),
                ('unknown', 'Gemini', 'GMOS')]:
            data = {'dec': [{'value': dec}], 'photometry': [
                dict(telescope='Gemini', instrument='GMOS', time=57000, magnitude=19),
                dict(instrument='Gemini-N - GMOS', time=57001, magnitude=19),
                dict(telescope='P60', instrument='SEDM', time=59000, magnitude=19),
                dict(instrument='P60 - SED-Machine', time=59001, magnitude=19)]}
            groups = osc.parse_entry('Synthetic', data)['photometry_sets']
            expected = Counter([('photometry', tel, camera), ('photometry', 'Gemini North', 'GMOS-N'),
                                ('photometry', 'P60', 'SED-Machine'), ('photometry', 'P60', 'SED-Machine')])
            self.assertEqual(instruments.census([('Synthetic', data)]), expected)
            self.assertEqual(Counter(('photometry', g['telescope'], g['instrument'])
                                     for g in groups for p in g['points']), expected)

    def test_spectrum_evidence(self):
        data = {'sources': [{'alias': str(i), 'bibcode': b} for i, b in enumerate(
            ('2017ApJ...850...89G', '2013ApJ...773...53F', '1975ApJ...200..574K'), 1)]}
        rows = [
            ('1', '', '', 'x_DUP_WF_1', 54000, 'LCO-duPont', 'WFCCD'),
            ('1', 'ESO-NTT', '', 'x_ntt_em.fits', 54000, 'ESO-NTT', 'EMMI'),
            ('1', '', '', 'DUP_WF/xNTT_EMX', 54000, None, None),
            ('1', 'Other', 'CCD', 'x_DUP_WF', 54000, 'Other', 'CCD'),
            ('1', '', '', 'DUP_WF_NTT_EM', 54000, None, None),
            ('2', 'CLA', 'LD', '', 54000, 'Magellan-Clay', 'LDSS'),
            ('2', '', '', 'x_DUP_WF', 54000, None, None),
            ('3', '', 'P200 - DBSP', 'x-hale.flm', 41500, 'P200', 'Multichannel Spectrometer'),
            ('1', '', 'P200 - DBSP', 'x-hale.flm', 41500, 'P200', 'Unknown'),
            ('1', 'P200', 'DBSP', '', [41500, 55000], 'P200', 'Unknown'),
            ('1', 'P200', 'DBSP', '', 55000, 'P200', 'DBSP'),
            ('1', 'NTT', 'EMMI', '', 56000, 'ESO-NTT', 'Unknown')]
        data['spectra'] = [dict(source=s, telescope=t, instrument=i, filename=f, time=m,
                                data=[[4000, 1], [4100, 2]]) for s, t, i, f, m, *_ in rows]
        plan = osc.parse_entry('Synthetic', data)
        self.assertEqual([(r['telescope'], r['instrument']) for r in plan['spectra']],
                         [(t, i) for *_, t, i in rows])
        self.assertEqual(instruments.census([('Synthetic', data)]),
                         Counter(('spectra', t or '', i or '') for *_, t, i in rows))
        self.assertFalse(plan['spectra'][7]['info']['extra']['yse_origin']['review'])
        for index in (3, 4, 8, 9, 11):
            self.assertTrue(plan['spectra'][index]['info']['extra']['yse_origin']['review'])
        self.assertEqual(plan['spectra'][7]['info']['instrument'], 'P200 - DBSP')

    def test_publication_scope(self):
        data = {'sources': [{'alias': '1', 'bibcode': '2010AJ....139..519C'},
                            {'alias': '2', 'bibcode': '2018arXiv180400025B'}],
                'photometry': [dict(time=53300, source='1', observatory='LCO', band=b, magnitude=20)
                               for b in ('B', 'J', 'R')]}
        for s in ('2', '1,2'):
            data['photometry'].append(dict(time=57300, source=s, telescope='LCO', magnitude=20))
        data['photometry'].append(dict(time=53300, source='1', telescope='By eye', magnitude=20))
        self.assertEqual([(g['telescope'], g['instrument']) for g in osc.parse_entry('Synthetic', data)['photometry_sets']],
                         [('Swope', 'SITe3'), ('du Pont', 'WIRC'), (None, None),
                          ('LCOGT 1m', 'Unknown'), ('LCO', None), ('By eye', None)])

    def test_existing_publication_targets(self):
        data = {'sources': [{'alias': '1', 'name': 'OGLE-IV Transient Detection System'},
                            {'alias': '2', 'bibcode': '2018arXiv180400025B'}],
                'photometry': [dict(time=57300, source='1', band='I', magnitude=20),
                               dict(time=57300, source='2', telescope='Mag', magnitude=20),
                               dict(time=57300, source='2', telescope='MDM', magnitude=20)]}
        expected = [('1.3 m OGLE Warsaw Telescope', 'OGLE-IV Cam'),
                    ('Magellan-Baade', 'Unknown'), ('MDM-2.4', 'Unknown')]
        self.assertEqual(instruments.census([('Synthetic', data)]),
                         Counter(('photometry', t, i) for t, i in expected))
        rules = instruments.Rules.load()
        self.assertEqual([rules.rule_target(*pair)[:2] for pair in expected], expected)

    def test_explicit_gmos_sites(self):
        data = {'spectra': [dict(telescope=t, instrument=i, time=57000, data=[[4000, 1], [4100, 2]])
                            for t, i in [('Gemini North', 'GMOS'), ('Gemini', 'GMOS-N'),
                                         ('GeminiSouth', 'GMOSImaging'), ('Gemini-S', 'GMOS-N'),
                                         ('Gemini', 'GMOS')]]}
        expected = [('Gemini North', 'GMOS-N'), ('Gemini North', 'GMOS-N'), ('Gemini South', 'GMOS-S'),
                    (None, None), ('Gemini', 'GMOS')]
        spectra = osc.parse_entry('Synthetic', data)['spectra']
        self.assertEqual([(s['telescope'], s['instrument']) for s in spectra], expected)
        self.assertEqual(spectra[0]['info']['instrument'], 'GMOS')
        self.assertTrue(spectra[3]['info']['extra']['yse_origin']['review'])

    def test_gmos_upload_choices(self):
        from YSE_App.forms import SpectrumUploadForm

        self.assertTrue({'GMOS', 'GMOS-N', 'GMOS-S'}.issubset(SpectrumUploadForm.spec_instruments))

    def test_published_setup_exceptions(self):
        data = {'sources': [{'alias': '1', 'bibcode': '2011ApJ...731L..11N'},
                            {'alias': '2', 'bibcode': '2013A&A...555A.142I'},
                            {'alias': '3', 'bibcode': '2017ApJ...850...89G'}],
                'photometry': [dict(telescope='Gemini-S', instrument='GPC1', time=55142.31,
                                    magnitude=20, source=s, band=b) for s, b in [('1', 'g'), ('2', 'g'), ('1', 'z')]],
                'spectra': [dict(instrument='ESO-NTT - EMMI', source=s, time=t, filename=f,
                                 data=[[4000, 1], [4100, 2]]) for s, t, f in [
                    ('2', 55302, 'x_20100414.ascii'), ('2', 55604, 'x_20110211.ascii'),
                    ('1', 55302, 'x_20100414.ascii'), ('2', 55604, 'other.ascii')]]}
        data['spectra'].append(dict(telescope='Clay_Mag_2', instrument='LDSS3-Two', filename='x_CLA_LD_01.fits',
                                    source='3', time=54000, data=[[4000, 1], [4100, 2]]))
        plan = osc.parse_entry('Synthetic', data)
        self.assertEqual(instruments.census([('Synthetic', data)]), Counter({
            ('photometry', 'Gemini South', 'GMOS-S'): 1, ('photometry', 'Gemini-S', 'GPC1'): 2,
            ('spectra', 'ESO-NTT', 'EFOSC2-NTT'): 2, ('spectra', 'ESO-NTT', 'Unknown'): 2,
            ('spectra', 'Clay_Mag_2', 'LDSS3-Two'): 1}))
        self.assertEqual(plan['spectra'][0]['mjd'], 55302)
        self.assertTrue(plan['spectra'][0]['info']['extra']['yse_origin']['review'])
        self.assertFalse(plan['spectra'][1]['info']['extra']['yse_origin']['review'])
        self.assertFalse(any('conflicting CSP filename' in w for w in plan['warnings']))
