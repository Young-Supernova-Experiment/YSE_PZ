"""Offline OSC position supplements. Keep external lookups outside the writer transaction."""
import json
import math
import re

from . import tns_public


def key(name):
    return re.sub(r'\s+', '', name or '').casefold()


def candidate(name, ned, objects):
    """Require a unique transient identity. A galaxy returned by NED is never a position."""
    matches = objects.internal(name)
    if re.fullmatch(r'(SN|AT) ?\d{4}[A-Za-z]{1,3}', name, re.I):
        obj = objects.name(name)
        if obj:
            matches = [obj] + [m for m in matches if m != obj]
    if len(matches) > 1:
        return None
    ned_match = (ned.get('types') == 'SN' and
                 key(name) in {key(n) for n in (ned.get('names') or '').split(';')} and
                 ned.get('unc') is not None and 0 <= float(ned['unc']) <= 2)
    if ned_match and ned.get('ra') and ned.get('dec'):
        ra, dec = float(ned['ra']), float(ned['dec'])
        if not matches:
            return dict(ra=ra, dec=dec, source='NED', reference=ned.get('ref'), uncertainty=float(ned['unc']))
        obj = matches[0]
        if None in (obj['radeg'], obj['decdeg']) or tns_public._separation_arcsec(
                ra, dec, obj['radeg'], obj['decdeg']) > 2:
            return None
    if matches and None not in (matches[0]['radeg'], matches[0]['decdeg']):
        obj = matches[0]
        return dict(ra=obj['radeg'], dec=obj['decdeg'], source='TNS', reference=obj['objname'])
    return None


def read(path):
    with open(path, encoding='utf-8') as handle:
        rows = json.load(handle)
    for row in rows.values():
        if row['source'] in ('SDSS fiber', 'survey') and not row.get('reference'):
            raise ValueError('Missing OSC coordinate reference')
        if row['source'] == 'SDSS fiber' and (row.get('approximate') is not True or not row.get('note')
                                               or not all(type(row.get(k)) is int and row[k] > 0
                                                          for k in ('plate', 'mjd', 'fiber'))):
            raise ValueError('SDSS fiber positions require an aperture note and plate, MJD and fiber ID')
        if (row['source'] not in ('NED', 'TNS', 'SIMBAD', 'SDSS fiber', 'survey') or not 0 <= row['ra'] < 360
                or not -90 <= row['dec'] <= 90 or not math.isfinite(row['ra'])):
            raise ValueError('Invalid OSC coordinate supplement')
    return rows


def supplement(plan, positions):
    t = plan['transient']
    row = positions.get(plan['entry_name'])
    if row and t['ra'] is None and t['dec'] is None:
        if row['source'] == 'SDSS fiber':
            code = (row['plate'], row['mjd'], row['fiber'])
            if not any(fiber_key(s['info'].get('filename')) == code for s in plan.get('spectra', [])):
                raise ValueError('SDSS fiber does not match any source spectrum')
        t.update(ra=row['ra'], dec=row['dec'])
        plan['extra'] = dict(plan.get('extra') or {}, yse_position=row)


def collect(names, cache_path, client, objects):
    """Query NED once per public OSC name and reuse the cache for later rehearsals."""
    import os

    cache = {}
    if os.path.isfile(cache_path):
        with open(cache_path, encoding='utf-8') as handle:
            cache = {record['entry']: record for record in map(json.loads, handle)}
    selected = {}
    with open(cache_path, 'a', encoding='utf-8') as handle:
        for name in names:
            if name not in cache or cache[name].get('status') == 'error':
                rows = client.overview(name)
                row = rows[0] if len(rows) == 1 else {}
                record = dict(entry=name, types=row.get('ptype'), names=row.get('CrossID_list'),
                              ra=row.get('equ_j2000_lon'), dec=row.get('equ_j2000_lat'),
                              unc=row.get('unc_sma'), ref=row.get('pos_refcode'))
                print(json.dumps(record), file=handle, flush=True)
                cache[name] = record
            hit = candidate(name, cache[name], objects)
            if hit:
                selected[name] = hit
    return selected


def fiber_key(filename):
    match = re.fullmatch(r'(?:GM13|G15)_(\d+)_(\d{5})_(\d+)\.dat', filename or '', re.I)
    return tuple(map(int, match.groups())) if match else None


def fiber_position(filename, header, reference):
    """Use SDSS PLUG_RA and PLUG_DEC only. RA and DEC describe the plate pointing."""
    code = fiber_key(filename)
    if not code or not reference:
        return None
    try:
        if tuple(int(header[k]) for k in ('PLATEID', 'MJD', 'FIBERID')) != code:
            return None
        ra, dec = float(header['PLUG_RA']), float(header['PLUG_DEC'])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not (0 <= ra < 360 and -90 <= dec <= 90):
        return None
    return dict(source='SDSS fiber', reference=reference, plate=code[0], mjd=code[1], fiber=code[2],
                ra=ra, dec=dec, approximate=True,
                note='Approximate position from the SDSS fiber center. The transient was detected in a galaxy spectrum.')


def approximate(record):
    return bool(((record or {}).get('yse_position') or {}).get('approximate'))


def position_note(transient):
    for extra in transient.catalog_entries.filter(catalog='OSC', created_transient=True).values_list('extra', flat=True):
        if approximate(extra):
            row = extra['yse_position']
            if (row['ra'], row['dec']) == (transient.ra, transient.dec):
                return row.get('note')
    return None
