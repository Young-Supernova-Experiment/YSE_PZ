"""Mark candidate reductions without deleting measurements or changing their quality flags."""
from collections import defaultdict
from itertools import combinations
import re

from . import matching


def _year(aliases, sources):
    years = {s['bibcode'][:4] for a in aliases for s in [sources.get(a, {})]
             if s.get('refereed') and not s.get('secondary') and (s.get('bibcode') or '')[:4].isdigit()}
    return int(years.pop()) if len(years) == 1 else None


def _origin(group):
    telescope, camera = ((group[k] or '').lower() for k in ('telescope', 'instrument'))
    if re.fullmatch(r'kait[0-9]?', telescope or camera) and (not camera or re.fullmatch(r'kait[0-9]?', camera)):
        return ('kait', max(telescope, camera, key=len))
    if not telescope or not camera or 'unknown' in (telescope, camera):
        return None
    return (telescope, camera)


def mark(sets, sources, name=None):
    """Prefer a newer primary paper only for repeated, isolated, compatible matches."""
    sets = list(sets)
    by_alias = {s['alias']: s for s in sources}

    def labels(group, field):
        return {by_alias.get(a, {}).get(field) for a in group['source_aliases']}

    groups = defaultdict(list)
    points = {}
    for i, group in enumerate(sets):
        origin = _origin(group)
        if origin and ('swift' in origin or 'uvot' in origin):
            continue
        if not origin or not group['source_aliases']:
            continue
        rows = []
        for j, point in enumerate(group['points']):
            info = point['info']
            if point['mag'] is None or info['upperlimit'] or info['lowerlimit'] or point['band'] == 'Unknown':
                continue
            points[i, j] = point
            rows.append(matching.Obs((i, j), point['mjd'], 1, point['band'], point['mag']))
        groups[origin[0]].append((origin[1], group['source_aliases'], rows))

    candidates = defaultdict(list)
    for telescope, series in groups.items():
        for (ca, sa, a), (cb, sb, b) in combinations(series, 2):
            if ca != cb and (telescope != 'kait' or 'kait' not in (ca, cb)):
                continue
            if set(sa) & set(sb):
                continue
            ya, yb = _year(sa, by_alias), _year(sb, by_alias)
            pairs = matching.match_photometry(a, b)
            for pair in pairs:
                x, y = pair.new, pair.existing
                one, two = points[x.key], points[y.key]
                if x.band != y.band or abs(x.mag - y.mag) > 0.5:
                    continue
                isolated = all(sum(o.band == u.band and abs(o.mjd - u.mjd) <= matching.PHOT_TIME_TOLERANCE
                                   for o in rows) == 1 for u, rows in ((x, a), (y, b)))
                prefer = (ya and yb and ya != yb and isolated and len(pairs) >= 3 and
                          one['mag_sys'] == two['mag_sys'] and abs(x.mag - y.mag) <= 0.2 and
                          all(one['info'][k] == two['info'][k] for k in
                              ('includeshost', 'kcorrected', 'scorrected', 'mcorrected', 'synthetic', 'simulated')))
                for u, v, year, other in ((x, y, ya, yb), (y, x, yb, ya)):
                    candidates[u.key].append((v.key, year, other, prefer, pair.time_difference))
    for key, links in candidates.items():
        other, year, other_year, prefer, dt = links[0]
        role = 'review'
        if prefer and len(links) == len(candidates[other]) == 1:
            role = 'preferred' if year > other_year else 'alternate'
        preferred = None
        if len(links) == len(candidates[other]) == 1:
            first, second = sets[key[0]], sets[other[0]]
            if _origin(first)[0] == 'gaia':
                alert = 'Gaia Photometric Science Alerts'
                if {frozenset(labels(g, 'name')) for g in (first, second)} == {
                        frozenset([alert]), frozenset(['Transient Name Server'])}:
                    preferred = alert
                    role = 'preferred' if alert in labels(first, 'name') else 'alternate'
        info = points[key]['info']
        info['extra'] = dict(info.get('extra') or {}, yse_reduction={
            'role': role, 'year': year, 'other_year': other_year, 'dt_days': dt, 'matches': len(links)})
        if preferred:
            info['extra']['yse_reduction']['preferred_reference'] = preferred
    marked = len(candidates)
    if name == 'SN2013dy':
        primary = '2012MNRAS.425.1789S'
        repeated = '2015MNRAS.452.4307P'
        series = [(g, labels(g, 'bibcode')) for g in sets if (_origin(g) or ('',))[0] == 'kait']
        if any(refs == {primary, '2019MNRAS.490.3882S'} for g, refs in series):
            for group, refs in series:
                if refs == {primary, '2019MNRAS.490.3882S'}:
                    group['preferred_reference'] = primary
                elif refs != {repeated}:
                    continue
                alternate = refs == {repeated}
                for p in group['points']:
                    info = p['info']
                    if info['upperlimit'] or info['lowerlimit'] or p['mag'] is None:
                        continue
                    extra = info.get('extra') or {}
                    meta = extra.get('yse_reduction')
                    if not meta and not alternate:
                        continue
                    # A series preference need not imply a matching epoch.
                    if not meta:
                        marked += 1
                        meta = {'matches': 0}
                    info['extra'] = dict(extra, yse_reduction=dict(
                        meta, role='alternate' if alternate else 'preferred', preferred_reference=primary,
                        year=2015 if alternate else 2012, other_year=2012 if alternate else 2015))
    return marked + _sdss(sets, sources)


SAKO = '2014arXiv1401.3317S'
SDSS_EARLIER = {'2008AJ....136.2306H', '2010ApJ...708..661D'}


def _sdss(sets, sources):
    """The final release supersedes earlier reductions, even across a limit change."""
    papers = defaultdict(set)
    for source in sources:
        papers[source['alias']].add(source['bibcode'])
    epochs = defaultdict(list)
    for group in sets:
        if (group['telescope'] or '').upper() != 'SDSS' or group['instrument']:
            continue
        refs = {ref for a in group['source_aliases'] for ref in papers.get(a, {None})}
        if len(refs) != 1:
            continue
        ref = refs.pop()
        if ref != SAKO and ref not in SDSS_EARLIER:
            continue
        for point in group['points']:
            if point['mag'] is not None and point['band'] != 'Unknown':
                epochs[point['mjd'], point['band'], point['mag_sys'], point['info']['bandset']].append((ref, point))

    marked = 0
    for rows in epochs.values():
        if len(rows) != 2 or sum(ref == SAKO for ref, _ in rows) != 1:
            continue
        for index, (ref, point) in enumerate(rows):
            other, partner = rows[1 - index]
            info = point['info']
            info['extra'] = dict(info.get('extra') or {}, yse_reduction={
                'role': 'preferred' if ref == SAKO else 'alternate',
                'year': int(ref[:4]), 'other_year': int(other[:4]), 'matches': 1, 'dt_days': 0,
                'reference': ref, 'other_reference': other, 'preferred_reference': SAKO,
                'limit_changed': any(bool(info[k]) != bool(partner['info'][k]) for k in ('upperlimit', 'lowerlimit'))})
            marked += 1
    return marked
