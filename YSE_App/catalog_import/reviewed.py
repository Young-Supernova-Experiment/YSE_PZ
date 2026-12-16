"""Reviewed OSC exceptions. Keep submitted labels in the observation metadata."""
import datetime
import functools
import json
from pathlib import Path
import re

from . import osc

# Table 1 of the supplied observing log. Both detectors were used at 0.9 m.
GALBANY = {
    'ctio-0..9m': 'CTIO-0.9m', 'ctio-0.9': 'CTIO-0.9m', 'ctio-0.9m': 'CTIO-0.9m',
    'ctio-1.0m': 'CTIO-1.0m', 'ctio-1.5m': 'CTIO-1.5m', 'ctio1.5': 'CTIO-1.5m',
    'ctio-4m': 'Blanco', 'swope': 'Swope', 'lco-1m': 'Swope', 'lco-2.5m': 'du Pont',
    'lco-baade': 'Magellan-Baade', 'lco-clay': 'Magellan-Clay', 'eso-1.54m': 'ESO-1.54m',
    'eso-ntt': 'ESO-NTT', 'so-2.3m': 'Steward 2.3m', 'so-1.6m': 'Steward 1.6m',
}
PAPER_PAIRS = {k: (t, 'Unknown' if t == 'CTIO-0.9m' else 'CCD Camera') for k, t in GALBANY.items()}
CLAY = ('Magellan-Clay', 'MagE')
CUMBRES = ('LCOGT', 'Unknown')
NETWORK = {'lcogt': CUMBRES, 'las cumbres': CUMBRES, 'las cumbres observatory': CUMBRES, 'lcogt/ftn': ('Faulkes Telescope North', 'Unknown'),
           'lco-2m': ('LCOGT 2m', 'Unknown'), 'lco 2 m': ('LCOGT 2m', 'Unknown')}
ONE_METER = {('LCOGT 1m', camera) for camera in ('Unknown', 'CCD Camera', 'Sinistro')}
EXACT = {*PAPER_PAIRS.values(), CLAY, ('Swope', 'C40IRC'), ('du Pont', 'C100IRC'), ('du Pont', 'Unknown'), *NETWORK.values(), *ONE_METER}


def setup(t, i, papers, start, end, kind):
    if kind == 'spectra':
        if (t, i) == ('clay_mag_2', 'mage') and start and end and 200701 <= start <= end <= 201312:
            return CLAY
        return None
    if t in PAPER_PAIRS and papers == {'2016AJ....151...33G'} and i in ('', 'unknown'):
        return PAPER_PAIRS[t]
    if t == 'lco' and not i and papers == {'2017MNRAS.472.3437G'}:
        return CUMBRES
    # Li et al. section 2.1, https://arxiv.org/pdf/1805.05810
    if t == 'lco' and not i and papers == {'2018arXiv180505810L'} and start and end and 201410 <= start <= end <= 201411:
        return 'LCOGT 1m', 'CCD Camera'
    if t == 'lco-1m' and i == 'sinistro':
        return 'LCOGT 1m', 'Sinistro'
    if not i and papers == {'2002AJ....124.2905S'}:
        if t == 'lco 1 m/c40irc':
            return 'Swope', 'C40IRC'
        if t == 'lco 2.5 m/c100irc':
            return 'du Pont', 'C100IRC'
    if t in ('lco 2.5 m', 'lco 2.5m') and not i and papers in (
            {'2004AJ....127.1664K'}, {'2004AJ....128.3034K'}):
        return 'du Pont', 'Unknown'
    if t == 'faulkes telescope south/1-m lcogt' and not i:
        return CUMBRES
    if t in NETWORK and i in ('', 'unknown'):
        return NETWORK[t]
    if re.fullmatch(r'(?:1-m lcogt|lcogt[: -]+1\s*m(?: at .+)?)', t) and i in ('', 'unknown', 'ccd', 'sinistro'):
        return 'LCOGT 1m', {'sinistro': 'Sinistro', 'ccd': 'CCD Camera'}.get(i, 'Unknown')
    if ((t or i) in ('p48', 'ptf48', 'ptf', 'iptf', 'palomar 48', 'palomar 48-in')
            and (not t or i in ('', 'ptf', 'iptf')) and start and end and 200901 <= start <= end <= 201712):
        return 'P48', 'CFH12k'


_MONTHS = 'jan feb mar apr may jun jul aug sep oct nov dec'.split()


def filename_mjd(filename):
    """Accept one complete calendar date in the basename, never a phase or a partial date."""
    text = str(filename or '').split('/')[-1].lower()
    dates = re.findall(r'(?<!\d)((?:19|20)\d\d)[_-]?(\d\d)[_-]?(\d\d)(?!\d)', text)
    for day, month, year in re.findall(r'(?<!\d)(\d{1,2})([a-z]{3})(\d{2}(?:\d{2})?)(?!\d)', text):
        if month in _MONTHS:
            if len(year) == 2:
                year = ('19' if int(year) >= 50 else '20') + year
            dates.append((year, _MONTHS.index(month) + 1, day))
    if len(dates) != 1:
        return None
    try:
        date = datetime.date(*map(int, dates[0]))
    except ValueError:
        return None
    return float((date - osc.MJD_EPOCH.date()).days)


def discovery_band(point, record, discovery_dates):
    if not record or point['band'] != 'Unknown' or point['mag'] is None:
        return
    band = record.get('filter')
    mag = osc.to_float(record.get('discoverymag'))
    try:
        date = datetime.date.fromisoformat(record['discoverydate'][:10])
    except (KeyError, TypeError, ValueError):
        return
    if (not band or band.lower() in ('other', 'unknown', 'none', 'clear?', '-') or len(band) > 64 or mag is None
            or abs(mag - point['mag']) > 0.050001):
        return
    # Latest Supernovae supplies a rounded maximum, often noon before the
    # discovery day. Require an independent, same-source OSC discovery date.
    offset = (date - osc.MJD_EPOCH.date()).days - point['mjd']
    if not -1 < offset <= 0 and not (offset == 0.5 and discovery_dates == [date.strftime('%Y/%m/%d')]):
        return
    info = point['info']
    if info['upperlimit'] or info['lowerlimit']:
        return
    point['band'] = band
    info['extra'] = dict(info.get('extra') or {}, yse_tns_filter={
        'name': record['objname'], 'date': record['discoverydate'], 'mag': mag, 'band': band, 'offset_days': offset})


def normalize(point, t, i, sources, record, dates):
    t, i = (t or '').lower(), (i or '').lower()
    if 'swift' in (t, i) or 'uvot' in (t, i) or t == 'swift/uvot':
        if point['band'].lower() in ('u', 'b', 'v', 'w1', 'w2', 'm2', 'uvw1', 'uvw2', 'uvm2', 'white'):
            point['band'] = point['band'].upper()
    if 'kait4' in (t, i) and point['band'].lower() == 'clear':
        point['band'] = 'clear'
    if 'Transient Name Server' in sources:
        discovery_band(point, record, dates if sources == {'Transient Name Server', 'Latest Supernovae'} else [])


@functools.lru_cache(maxsize=1)
def _snls_log():
    with Path(__file__).with_name('snls_exposures.json').open() as f:
        return json.load(f)


def snls_epoch(name, filename, papers):
    """Balland et al. Table 1, cross-checked against ESO raw FORS sequences."""
    if papers != {'2009A&A...507...85B'}:
        return
    row = _snls_log().get(filename)
    if not row or row['entry'] != name:
        return
    start = row['first_start_mjd']
    end = row['last_start_mjd'] + row['last_seconds'] / 86400.0
    return (start + end) / 2, row
