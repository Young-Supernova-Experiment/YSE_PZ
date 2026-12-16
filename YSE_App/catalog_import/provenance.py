"""OSC instrument evidence shared by the alias census and the importer."""
import re

from . import osc, reviewed

NORTH = ('Gemini North', 'GMOS-N')
SOUTH = ('Gemini South', 'GMOS-S')
GEMINI = ('Gemini', 'GMOS')
SEDM = ('P60', 'SED-Machine')
HALE = ('P200', 'Multichannel Spectrometer')
PTF = ('P48', 'CFH12k')
EFOSC = ('ESO-NTT', 'EFOSC2-NTT')
CSP = {
    'dup_wf': ('LCO-duPont', 'WFCCD'),
    'ntt_em': ('ESO-NTT', 'EMMI'),
    'cla_ld': ('Magellan-Clay', 'LDSS'),
}
FILENAME = re.compile(r'(?<![a-z0-9])(' + '|'.join(CSP) + r')(?![a-z0-9])')
FACILITIES = {
    'lco': 'LCOGT 1m', 'coper': '1.82m Copernico', 'mag': 'Magellan-Baade',
    'mdm': 'MDM-2.4', 'lotis': 'Super-LOTIS',
}
OPTICAL = ('Swope', 'SITe3')
INFRARED = ('du Pont', 'WIRC')
OGLE = ('1.3 m OGLE Warsaw Telescope', 'OGLE-IV Cam')

# Inclusive year/month bounds. Include commissioning, even before routine science.
WINDOWS = {
    ('P200', 'DBSP'): (198201, None),
    CSP['ntt_em']: (198901, 200803),
    PTF: (200901, 201712),
    ('P48', 'ZTF-Cam'): (201701, None),
    NORTH: (200107, None), SOUTH: (200212, None), GEMINI: (200107, None),
}
# Never let a legacy alias or a globally unique camera override a contextual pair.
EXACT = {*reviewed.EXACT, SEDM, HALE, EFOSC, OPTICAL, INFRARED, OGLE, *CSP.values(), *WINDOWS}
EXACT.update((t, 'Unknown') for t in [*FACILITIES.values(), *(t for t, i in WINDOWS)])
EXACT = {(t.lower(), i.lower()): (t, i) for t, i in EXACT}


def _month(mjd):
    if mjd is not None and osc.MIN_MJD <= mjd < 100000:
        date = osc.mjd_to_datetime(mjd)
        return date.year * 100 + date.month


def _camera(t, i, dec):
    if not t or not i:
        combined = t or i
        if re.fullmatch(r'p60[ -]+sed-?m(achine)?', combined):
            return SEDM
        if combined == 'p48+cfh12k':
            return PTF
        if combined in ('gmos', 'gmos-n', 'gmos-s', 'dbsp'):
            t, i = '', combined
        elif ' - ' in combined:
            t, i = combined.split(' - ', 1)
    if t == 'p60' and i in ('sedm', 'sed-machine'):
        return SEDM
    if t in ('', 'p200', 'hale') and i == 'dbsp':
        return 'P200', 'DBSP'
    if t in ('ntt', 'eso-ntt') and i == 'emmi':
        return CSP['ntt_em']
    if t in ('p48', 'palomar 48-in', 'palomar 48') and i in ('cfh12k', 'ztf', 'ztf-cam'):
        return PTF if i == 'cfh12k' else ('P48', 'ZTF-Cam')
    if i == 'gmosimaging' and t in ('gemininorth', 'geminisouth'):
        return NORTH if t == 'gemininorth' else SOUTH
    if i in ('gmos', 'gmos-n', 'gmos-s'):
        if t in ('gemini-n', 'gemini north', 'gemini-north', 'gemini n', 'gemininorth') and i != 'gmos-s':
            return NORTH
        if t in ('gemini-s', 'gemini south', 'gemini-south', 'gemini s', 'geminisouth') and i != 'gmos-n':
            return SOUTH
        if t in ('', 'gemini'):
            if i != 'gmos':
                return NORTH if i == 'gmos-n' else SOUTH
            if dec is not None and -90 <= dec <= 90:
                if dec > 40:
                    return NORTH
                if dec < -40:
                    return SOUTH
            return GEMINI


def _photometry(t, i, raw, papers, names, start, end):
    if i or not start or not end:
        return
    band = osc.to_text(raw.get('band'))
    if papers == {'2018arXiv180400025B'} and 201501 <= start <= end <= 201612 and t in FACILITIES:
        return FACILITIES[t], 'Unknown'
    if papers == {'2014MNRAS.444.3258M'} and t == 'p48' and band == 'R' and 200901 <= start <= end <= 201412:
        return PTF
    if t:
        return
    if papers == {'2010AJ....139..519C'} and raw.get('observatory') == 'LCO' and 200409 <= start <= end <= 200505:
        if band in ('u', 'g', 'r', 'i', 'B', 'V'):
            return OPTICAL
        if band in ('Y', 'J', 'H', 'K', 'Ks'):
            return INFRARED
    if 'OGLE-IV Transient Detection System' in names and band == 'I' and 201001 <= start <= end <= 202003:
        return OGLE


class Origins:
    def __init__(self, sources, dec):
        self.references = {s['alias']: s['bibcode'] for s in sources}
        self.names = {s['alias']: s['name'] for s in sources}
        self.dec = dec

    def resolve(self, raw, kind, info=None, warnings=None):
        mjd, lo, hi, _ = osc._time_fields(raw)
        if kind == 'photometry':
            original = osc.photometry_origin(raw, self.references, mjd)
        else:
            original = tuple(osc.to_text(raw.get(k), 128) for k in ('telescope', 'instrument'))
        t, i = ((x or '').strip().lower() for x in original)
        if t == 'by eye' or i == 'by eye':
            return original
        aliases = osc.source_aliases(raw.get('source'))
        papers = {self.references.get(a) for a in aliases}
        start = _month(lo if lo is not None else mjd)
        end = _month(hi if hi is not None else mjd)

        def record(pair, reason, review=False):
            if info is not None:
                info['extra'] = dict(info.get('extra') or {}, yse_origin={'reason': reason, 'review': review,
                                                                         'target': list(pair)})
            if review and warnings is not None:
                warnings.append('%s / %s: %s' % (t, i, reason))
            return pair

        pair = _camera(t, i, self.dec)
        reason = 'instrument spelling or Gemini site'
        if i in ('gmos-n', 'gmos-s') and t.startswith('gemini') and not pair:
            return record((None, None), 'conflicting Gemini sites', True)
        if kind == 'photometry':
            # Narayan et al. Table 1 identifies Gemini-S at both epochs.
            if ((t, i) == ('gemini-s', 'gpc1') and papers == {'2011ApJ...731L..11N'}
                    and lo is None and (mjd, osc.to_text(raw.get('band'))) in {
                        (55116.18, 'r'), (55142.31, 'g'), (55142.31, 'r'), (55142.31, 'i')}):
                pair, reason = SOUTH, 'Gemini South photometry log'
            candidate = _photometry(t, i, raw, papers, {self.names.get(a) for a in aliases}, start, end)
            if candidate and not raw.get('instrument') and (t or not raw.get('telescope')):
                pair, reason = candidate, 'publication photometry'
        else:
            filename = (osc.to_text(raw.get('filename')) or '').lower().split('/')[-1]
            code = t + '_' + i
            if papers == {'2013ApJ...773...53F'} and code in CSP:
                pair, reason = CSP[code], 'published CSP code'
            codes = set(FILENAME.findall(filename))
            if codes and papers == {'2017ApJ...850...89G'}:
                if len(codes) > 1:
                    return record(original, 'multiple CSP filename codes', True)
                code = codes.pop()
                if code == 'cla_ld' and (t, i) == ('clay_mag_2', 'ldss3-two'):
                    # The short code gives the instrument family only.
                    return original
                tel, inst = CSP[code]
                short_t, short_i = code.split('_')
                telescopes = {'', short_t, tel.lower()}
                if short_t == 'dup':
                    telescopes.update(('du pont', 'dupont'))
                compatible = t in telescopes and i in ('', short_i, inst.lower())
                if not compatible:
                    return record(original, 'conflicting CSP filename code', True)
                pair, reason = CSP[code], 'CSP filename ' + code
            # Inserra et al. spectroscopy log. Retain submitted epochs, including
            # the first row whose tabulated date needs independent verification.
            if (pair == CSP['ntt_em'] and '2013A&A...555A.142I' in papers
                    and papers <= {'2013A&A...555A.142I', '2012PASP..124..668Y'}
                    and lo is None and ((mjd == 55302 and filename.endswith('_20100414.ascii'))
                                        or (mjd == 55604 and filename.endswith('_20110211.ascii')))):
                if mjd == 55302:
                    return record(EFOSC, 'EFOSC2 log date differs from submitted MJD', True)
                return record(EFOSC, 'published EFOSC2 spectroscopy log')
            if (pair == ('P200', 'DBSP') and '1975ApJ...200..574K' in papers
                    and papers <= {'1975ApJ...200..574K', '2012PASP..124..668Y'}
                    and filename.endswith('-hale.flm') and start and end and 197201 <= start <= end <= 197312):
                return record(HALE, 'reviewed pre-DBSP Hale multichannel spectrum')

        override = reviewed.setup(t, i, papers, start, end, kind)
        if override:
            pair, reason = override, 'reviewed observing setup'
        if pair in WINDOWS:
            first, last = WINDOWS[pair]
            if not start or not end:
                return record(pair, 'instrument date unavailable', True)
            if start < first or (last and end > last):
                return record((pair[0], 'Unknown'), 'outside operating dates for ' + pair[1], True)
        if pair and pair != original:
            return record(pair, reason)
        return original
