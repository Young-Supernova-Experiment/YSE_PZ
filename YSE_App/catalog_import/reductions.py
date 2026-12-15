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


def mark(sets, sources):
    """Prefer a newer primary paper only for repeated, isolated, compatible matches."""
    by_alias = {s['alias']: s for s in sources}
    groups = defaultdict(list)
    points = {}
    for i, group in enumerate(sets):
        origin = _origin(group)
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
        info = points[key]['info']
        info['extra'] = dict(info.get('extra') or {}, yse_reduction={
            'role': role, 'year': year, 'other_year': other_year, 'dt_days': dt, 'matches': len(links)})
    return len(candidates)
