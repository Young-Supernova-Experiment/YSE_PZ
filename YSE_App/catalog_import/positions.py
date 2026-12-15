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
        if (row['source'] not in ('NED', 'TNS', 'SIMBAD') or not 0 <= row['ra'] < 360
                or not -90 <= row['dec'] <= 90 or not math.isfinite(row['ra'])):
            raise ValueError('Invalid OSC coordinate supplement')
    return rows


def supplement(plan, positions):
    t = plan['transient']
    row = positions.get(plan['entry_name'])
    if row and t['ra'] is None and t['dec'] is None:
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
