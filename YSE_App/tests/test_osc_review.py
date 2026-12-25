"""Reviewed corrections applied during the OSC import (#1173). Synthetic entries only; no network."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from collections import Counter
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase

from YSE_App.catalog_import import guard, instruments, osc
from YSE_App.catalog_import.osc_writer import EntryNotImported, Writer, match_transient
from YSE_App.catalog_import.review import FORMAT, Review
from YSE_App.models import AlternateTransientNames, Transient
from YSE_App.models.catalog_models import CatalogEntry, CatalogImportAttempt
from YSE_App.tests.test_osc_import import ENTRY, NAME, _setup_world, entry

PAPER = {'name': '2098ApJ...9..9Z', 'bibcode': '2098ApJ...9..9Z'}
B1 = {'time': '88000.5', 'magnitude': '15.20', 'band': 'B'}
B2 = {'time': '88001.5', 'magnitude': '15.10', 'band': 'B'}


def review(record, name=NAME, **more):
    return Review({'format': FORMAT, 'entries': {name: record}, **more}, digest='abc')


def parse(record, data=None, name=NAME):
    return osc.parse_entry(name, data or entry(), review=review(record, name).record(name))


def points(plan):
    return [dict(p, telescope=s['telescope'], instrument=s['instrument'], aliases=s['source_aliases'])
            for s in plan['photometry_sets'] for p in s['points']]


def phot(*ops, **more):
    return dict(counts={'photometry': 7}, photometry=[dict({'note': 'reviewed'}, **op) for op in ops], **more)


class ReviewParserTests(SimpleTestCase):

    def test_no_record_changes_nothing(self):
        self.assertEqual(osc.parse_entry(NAME, entry(), review=None), osc.parse_entry(NAME, entry()))
        self.assertIsNone(review({'notes': ['x']}).record('Another'))

    def test_magnitude_keeps_the_submitted_value_and_note(self):
        original = entry()
        plan = parse(phot({'index': 0, 'old': B1, 'set': {'magnitude': '15.548'},
                           'note': 'Added back 0.348 mag.', 'reference': 'https://example.invalid/paper'}), original)
        point = next(p for p in points(plan) if p['mag'] == 15.548)
        trace = point['info']['extra']['yse_review']
        self.assertEqual(trace['submitted'], {'magnitude': '15.20'})
        self.assertEqual(trace['note'], 'Added back 0.348 mag.')
        self.assertEqual(plan['extra']['yse_review']['file_sha256'], 'abc')
        self.assertEqual(original, ENTRY)

    def test_limit_drop_setup_and_role(self):
        plan = parse(phot({'index': 0, 'old': B1, 'set': {'upperlimit': True}},
                          {'index': 1, 'old': B2, 'setup': ['Other 2m', 'NewCam'], 'role': 'alternate'},
                          {'index': 2, 'old': {'magnitude': '22.5'}, 'drop': True}))
        rows = points(plan)
        self.assertTrue(next(p for p in rows if p['mag'] == 15.2)['info']['upperlimit'])
        moved = next(p for p in rows if p['mag'] == 15.1)
        self.assertEqual((moved['telescope'], moved['instrument']), ('Other 2m', 'NewCam'))
        self.assertEqual(moved['info']['extra']['yse_reduction']['role'], 'alternate')
        self.assertFalse(any(p['mag'] == 22.5 for p in rows))

    def test_citation_added_and_reused(self):
        plan = parse(phot({'index': 0, 'old': B1, 'cite': [PAPER]}, {'index': 1, 'old': B2, 'cite': [PAPER]}))
        added = [s for s in plan['sources'] if s['bibcode'] == PAPER['bibcode']]
        self.assertEqual(len(added), 1)
        cited = [p for p in points(plan) if p['mag'] in (15.2, 15.1)]
        self.assertEqual({tuple(p['aliases']) for p in cited}, {(added[0]['alias'],)})
        self.assertEqual(cited[0]['info']['extra']['yse_review']['submitted']['source'], ['2099ApJ...1..1A'])

    def test_corrected_source(self):
        plan = parse({'sources': [{'alias': '1', 'old': '2099ApJ...1..1A', 'new': PAPER}]})
        source = next(s for s in plan['sources'] if s['alias'] == '1')
        self.assertEqual(source['bibcode'], PAPER['bibcode'])
        self.assertEqual(source['extra']['yse_review'], {'submitted': '2099ApJ...1..1A'})

    def test_added_point_and_spectrum_changes(self):
        plan = parse({'add_photometry': [{'row': {'time': '88002', 'u_time': 'MJD', 'magnitude': '15.9', 'band': 'V'},
                                          'cite': [PAPER], 'note': 'Printed, not in OSC.'}],
                      'counts': {'spectra': 2},
                      'spectra': [{'index': 0, 'old': {'time': '88005'}, 'set': {'time': '88006'}, 'note': 'log'},
                                  {'index': 1, 'old': {'source': '2'}, 'drop': True, 'note': 'host only'}]})
        self.assertTrue(next(p for p in points(plan) if p['mag'] == 15.9)['info']['extra']['yse_review']['added'])
        self.assertEqual([s['mjd'] for s in plan['spectra']], [88006.0])

    def test_position_values_and_names(self):
        plan = parse({'rename': 'SN2099zz-NGC1',
                      'position': {'old': [150.0, -30.5], 'ra': 151.0, 'dec': -30.0, 'reference': 'paper'},
                      'quantities': [{'key': 'alias', 'old': {'value': NAME}, 'new': None, 'note': 'another object'},
                                     {'key': 'redshift', 'old': {'value': '0.0312'}, 'new': {'value': '0.05'},
                                      'cite': [PAPER], 'note': 'measured'},
                                     {'key': 'host', 'old': {'value': 'NGC 99999'}, 'new': None, 'note': 'too far'}]})
        t = plan['transient']
        self.assertEqual((plan['entry_name'], t['name'], t['iau_names']), ('SN2099zz-NGC1', 'SN2099zz-NGC1', []))
        self.assertNotIn(NAME, t['aliases'])
        self.assertEqual((t['ra'], t['dec'], t['redshift'], t['host']['name']), (151.0, -30.0, 0.05, None))
        trace = plan['extra']['yse_review']
        self.assertEqual(trace['original_name'], NAME)
        self.assertEqual({r['key'] for r in trace['removed']}, {'alias', 'redshift', 'host'})

    def test_any_difference_from_the_reviewed_entry_fails(self):
        for record in (phot({'index': 0, 'old': B2, 'drop': True}),
                       {'counts': {'photometry': 8}},
                       {'position': {'old': None, 'ra': 1.0, 'dec': 1.0, 'reference': 'x'}},
                       {'position': {'old': [150.1, -30.5], 'ra': 1.0, 'dec': 1.0, 'reference': 'x'}},
                       {'sources': [{'alias': '1', 'old': 'other', 'new': PAPER}]},
                       {'quantities': [{'key': 'host', 'old': {'value': 'NGC 1'}, 'new': None, 'note': 'x'}]}):
            with self.subTest(record=record), self.assertRaisesMessage(ValueError, NAME):
                parse(record)

    def test_invalid_files_are_refused(self):
        op = {'index': 0, 'old': B1, 'note': 'x'}
        for record in ({'typo': 1}, {'exclude': 'x', 'notes': ['y']}, {'exclude': ''},
                       phot(dict(op, drop=True, set={'magnitude': '1'})), phot(op, op), phot(dict(op, set={'model': '1'})),
                       phot({'index': 0, 'old': B1, 'note': ''}), {'photometry': [op]},
                       {'position': {'old': None, 'ra': 361, 'dec': 0, 'reference': 'x'}},
                       {'position': {'old': None, 'ra': 1, 'dec': 0, 'reference': 'x', 'approximate': True}},
                       {'same_as': {'name': NAME}},
                       {'quantities': [{'key': 'alias', 'old': None, 'new': {'value': 'x'}, 'note': 'x'}]}):
            with self.subTest(record=record), self.assertRaises(ValueError):
                review(record)
        with self.assertRaises(ValueError):
            Review({'format': 'other', 'entries': {}})
        with self.assertRaises(ValueError):
            Review({'format': FORMAT, 'entries': {'A': {'same_as': {'name': 'B', 'wait': True}}, 'B': {'exclude': 'x'}}})
        with self.assertRaises(ValueError):
            review({'notes': ['x']}, added={'New': {'from': 'unknown', 'entry': {}}})

    def test_census_uses_the_reviewed_setup(self):
        used = review(phot({'index': 0, 'old': B1, 'setup': ['Other 2m', 'NewCam']}))
        counts = instruments.census([(NAME, entry())], used)
        self.assertEqual(counts[('photometry', 'Other 2m', 'NewCam')], 1)
        self.assertEqual(instruments.census([(NAME, entry())], review({'exclude': 'x'})), Counter())


class ReviewWriterTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        _setup_world(cls, 'osc_review_test')

    def setUp(self):
        self.result = Writer(self.user).apply_entry(osc.parse_entry(NAME, entry()))
        self.transient = Transient.objects.get(name='2099zz')

    def test_separate_objects_are_not_matched_by_position(self):
        other = entry(alias=[])
        self.assertEqual(match_transient(osc.parse_entry('Other', copy.deepcopy(other)))[0], self.transient)
        plan = parse({'separate': True}, other, 'Other')
        self.assertIsNone(match_transient(plan)[0])

    def test_separate_objects_are_not_matched_by_alternate_name(self):
        AlternateTransientNames.objects.create(transient=self.transient, name='SURVEY99a', created_by=self.user,
                                               modified_by=self.user)
        far = entry(alias=[], ra=[{'value': '11:00:00', 'source': '1'}])
        self.assertEqual(match_transient(osc.parse_entry('SURVEY99a', copy.deepcopy(far)))[0], self.transient)
        self.assertIsNone(match_transient(parse({'separate': True}, copy.deepcopy(far), 'SURVEY99a'))[0])
        # Its own name still finds it.
        self.assertEqual(match_transient(parse({'separate': True}, entry()))[0], self.transient)

    def test_added_objects_can_be_separate(self):
        item = {'from': NAME, 'entry': entry(alias=[])}
        for separate, expected in ((False, self.transient), (True, None)):
            data = {'format': FORMAT, 'entries': {NAME: {'notes': ['Two objects.']}},
                    'added': {'Other': dict(item, separate=separate)}}
            (name, raw, record), = Review(data).added(NAME)
            plan = osc.parse_entry(name, copy.deepcopy(raw), review=record)
            self.assertEqual(match_transient(plan)[0], expected)

    def test_reviewed_identity_joins_the_named_transient(self):
        far = entry(alias=[], ra=[{'value': '11:00:00', 'source': '1'}])
        plan = parse({'same_as': {'name': NAME, 'wait': True}}, far, 'Other')
        self.assertEqual(match_transient(plan), (self.transient, 'reviewed identity %s' % NAME))
        waiting = parse({'same_as': {'name': 'SN2099yy', 'wait': True}}, far, 'Other')
        with self.assertRaises(EntryNotImported):
            Writer(self.user).apply_entry(waiting)

    def test_kept_position_survives_the_tns_check(self):
        from YSE_App.catalog_import import osc_tns

        plan = parse({'position': {'old': [165.0, -30.5], 'ra': 165.0, 'dec': -31.0, 'reference': 'review',
                                   'keep': True}},
                     entry(alias=[], ra=[{'value': '11:00:00', 'source': '1'}]), 'SN2099yy')
        Writer(self.user).apply_entry(plan)
        row = CatalogEntry.objects.get(entry_name='SN2099yy')
        osc_tns._apply(row, {'objname': '2099yy', 'radeg': 165.0, 'decdeg': 31.0, 'object_type': {}}, 'name', self.user)
        self.assertEqual((row.transient.ra, row.transient.dec), (165.0, -31.0))


class ReviewCommandTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        _setup_world(cls, 'osc_review_cmd')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = os.path.join(tmp.name, 'data')
        os.mkdir(self.data)
        self.file = os.path.join(tmp.name, 'review.json')
        far = [{'value': '12:00:00', 'source': '1'}]
        # 'Alpha' sorts before its target, so it must be imported in the second pass.
        self.write('Alpha', entry(name='Alpha', alias=[], ra=far))
        self.write(NAME, ENTRY)
        self.write('SN2099yy', entry(name='SN2099yy', alias=[], ra=far))
        with open(self.file, 'w') as handle:
            json.dump({'format': FORMAT,
                       'entries': {'Alpha': {'same_as': {'name': NAME, 'wait': True}},
                                   'SN2099yy': {'exclude': 'Not a transient'}, NAME: {'notes': ['split']}},
                       'added': {'SN2099xx': {'from': NAME, 'entry': entry(
                           name='SN2099xx', alias=[], ra=[{'value': '13:00:00', 'source': '1'}])}}}, handle)

    def write(self, name, data):
        with open(os.path.join(self.data, name + '.json'), 'w') as handle:
            json.dump({name: data}, handle)

    def test_import_order_exclusion_and_split_entry(self):
        out, err = StringIO(), StringIO()
        call_command('import_osc', self.data, '--review', self.file, '--apply', '--user', self.user.username, '--no-tns',
                     '--database', guard.database_name(), stdout=out, stderr=err)
        self.assertEqual(err.getvalue(), '')
        self.assertIn('SN2099yy: skip: excluded (Not a transient)', out.getvalue())
        self.assertFalse(CatalogEntry.objects.filter(entry_name='SN2099yy').exists())
        self.assertEqual(CatalogEntry.objects.get(entry_name='Alpha').transient.name, '2099zz')
        self.assertTrue(Transient.objects.filter(name='2099xx').exists())
        self.assertEqual(Transient.objects.filter(name__startswith='2099').count(), 2)
        self.assertFalse(CatalogImportAttempt.objects.filter(status='failed').exists())

    def test_failed_entry_stays_failed_when_it_has_a_split_object(self):
        def fail(writer, plan, *args, **kwargs):
            raise RuntimeError('no write for %s' % plan['entry_name'])

        with patch.object(Writer, 'apply_entry', autospec=True, side_effect=fail) as apply:
            call_command('import_osc', os.path.join(self.data, NAME + '.json'), '--review', self.file, '--apply',
                         '--user', self.user.username, '--no-tns', '--database', guard.database_name(),
                         stdout=StringIO(), stderr=StringIO())
        self.assertEqual(apply.call_count, 1)
        self.assertEqual(CatalogImportAttempt.objects.get(entry_key=NAME).status, 'failed')

    def test_dry_run_names_the_transient_it_waits_for(self):
        out = StringIO()
        call_command('import_osc', self.data, '--review', self.file, '--quiet', stdout=out)
        self.assertIn('would add data to 2099zz once it is imported', out.getvalue())
        self.assertFalse(CatalogEntry.objects.exists())

    def test_bad_file_stops_before_any_entry(self):
        with open(self.file, 'w') as handle:
            handle.write('{}')
        with self.assertRaisesMessage(CommandError, '--review'):
            call_command('import_osc', self.data, '--review', self.file, stdout=StringIO())
