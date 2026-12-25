"""Apply a reviewed corrections file to OSC entries (#1173). Pure Python, no database.

The file is JSON: ``{"format": "yse.osc.review.v1", "entries": {OSC NAME: record},
"added": {NEW NAME: {"from": OSC NAME, "entry": OSC-format entry}}}``. An added entry is an object that
OSC merged into another one, imported right after the entry in ``from``. It may also be marked
``separate``. A record may hold:

* ``exclude``: why the entry is left out. No other key is allowed with it.
* ``rename``: the entry's reviewed name, when the OSC name belongs to another object.
* ``same_as``: ``{"name", "wait"}``. The data go to that transient. With ``wait`` it is another OSC
  entry, which must be imported first.
* ``separate``: true when a transient at the same position is known to be another object. The entry then
  joins a transient only by that transient's own name, not by position or an alternate name.
* ``position``: ``{"old", "ra", "dec", "reference", "note", "approximate", "keep"}`` in degrees. ``keep``
  stops the TNS check from replacing it.
* ``counts``: the number of raw ``photometry`` and ``spectra`` rows reviewed.
* ``photometry`` and ``spectra``: changes to one raw row, by ``index``. ``old`` holds the reviewed
  values. ``drop`` removes the row, ``set`` replaces OSC fields, ``cite`` replaces its sources, ``setup``
  is the reviewed ``[telescope, instrument]`` and ``role`` marks a preferred or alternate reduction.
* ``add_photometry`` and ``add_spectra``: ``{"row", "cite", "note"}``, a published observation the
  entry lacks, or one filed under another entry.
* ``quantities``: ``{"key", "old", "new", "cite", "note"}``. ``old`` null adds, ``new`` null removes.
* ``sources``: ``{"alias", "old", "new"}``, a corrected citation. ``old`` is the bibcode reviewed.
* ``notes``: text kept with the entry.

Every change states the OSC value it was reviewed against. A difference raises ``ReviewMismatch``,
which fails that entry before anything is written. Submitted values stay in ``yse_review``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter

FORMAT = 'yse.osc.review.v1'
RECORD_KEYS = {'exclude', 'rename', 'same_as', 'separate', 'position', 'counts', 'photometry', 'spectra',
               'add_photometry', 'add_spectra', 'quantities', 'sources', 'notes'}
ROW_KEYS = {'index', 'old', 'drop', 'set', 'cite', 'setup', 'role', 'note', 'reference'}
SETTABLE = {
    'photometry': {'time', 'u_time', 'magnitude', 'e_magnitude', 'band', 'system', 'zeropoint', 'upperlimit',
                   'includeshost', 'telescope', 'instrument', 'survey'},
    'spectra': {'time', 'u_time', 'telescope', 'instrument', 'includeshost'},
}
ROLES = ('preferred', 'alternate')


class ReviewMismatch(ValueError):
    """The entry is not the one that was reviewed."""


def _require(ok, text, *args):
    if not ok:
        raise ValueError('review file: ' + text % args)


def _known(item, allowed, where):
    _require(isinstance(item, dict), '%s is not an object', where)
    extra = set(item) - set(allowed)
    _require(not extra, '%s has unknown keys %s', where, ', '.join(sorted(extra)))


def _check_cite(cite, where):
    _require(isinstance(cite, list) and cite, '%s has an empty citation', where)
    for source in cite:
        _known(source, ('name', 'bibcode', 'url', 'reference', 'arxivid', 'doi'), where + ' citation')
        _require(source.get('name') or source.get('bibcode'), '%s cites a source without a name', where)


def _check_record(name, rec):
    _known(rec, RECORD_KEYS, name)
    if 'exclude' in rec:
        _require(rec['exclude'] and set(rec) == {'exclude'}, '%s: exclude needs a reason and stands alone', name)
        return
    if 'same_as' in rec:
        _known(rec['same_as'], ('name', 'wait'), name + ' same_as')
        _require(rec['same_as'].get('name') not in (None, '', name), '%s: same_as needs another name', name)
    if 'position' in rec:
        p = rec['position']
        _known(p, ('old', 'ra', 'dec', 'reference', 'note', 'approximate', 'keep'), name + ' position')
        _require('old' in p and p.get('reference'), '%s: a position needs its old value and a reference', name)
        _require(all(isinstance(p.get(k), (int, float)) and math.isfinite(p[k]) for k in ('ra', 'dec'))
                 and 0 <= p['ra'] < 360 and -90 <= p['dec'] <= 90, '%s: invalid position', name)
        _require(not p.get('approximate') or p.get('note'), '%s: an approximate position needs a note', name)
    for kind in ('photometry', 'spectra'):
        seen = set()
        for op in rec.get(kind, ()):
            where = '%s %s' % (name, kind)
            _known(op, ROW_KEYS, where)
            _require(type(op.get('index')) is int and op['index'] >= 0 and op['index'] not in seen,
                     '%s: bad or repeated index %s', where, op.get('index'))
            seen.add(op['index'])
            _require(op.get('old') and op.get('note'), '%s %d needs old values and a note', where, op['index'])
            _require(op.get('drop') in (None, True), '%s %d: drop must be true', where, op['index'])
            _require(not op.get('drop') or not {'set', 'cite', 'setup', 'role'} & set(op),
                     '%s %d drops and changes a row', where, op['index'])
            _require(set(op.get('set', ())) <= SETTABLE[kind], '%s %d sets an unsupported field', where, op['index'])
            _require('setup' not in op or (isinstance(op['setup'], list) and len(op['setup']) == 2 and all(op['setup'])),
                     '%s %d: setup needs a telescope and an instrument', where, op['index'])
            _require('role' not in op or (kind == 'photometry' and op['role'] in ROLES), '%s %d: bad role',
                     where, op['index'])
            if 'cite' in op:
                _check_cite(op['cite'], where)
        _require(not seen or kind in rec.get('counts', {}), '%s: %s changes need the reviewed row count', name, kind)
        for op in rec.get('add_' + kind, ()):
            _known(op, ('row', 'cite', 'note'), '%s add_%s' % (name, kind))
            _require(op.get('row') and op.get('note') and 'source' not in op['row'], '%s: bad added %s', name, kind)
            _check_cite(op.get('cite'), name)
    for op in rec.get('quantities', ()):
        _known(op, ('key', 'old', 'new', 'cite', 'note'), name + ' quantities')
        _require(op.get('key') and op.get('note') and (op.get('old') or op.get('new')), '%s: bad value change', name)
        if op.get('cite'):
            _check_cite(op['cite'], name)
        _require(op.get('old') or op.get('cite'), '%s: an added value needs a citation', name)
    for op in rec.get('sources', ()):
        _known(op, ('alias', 'old', 'new'), name + ' sources')
        _check_cite([op.get('new') or {}], name)


class Review:
    """The records by entry name, and the file's digest for tracing."""

    def __init__(self, data, digest=None):
        _require(isinstance(data, dict) and data.get('format') == FORMAT, 'format is not %s', FORMAT)
        _known(data, ('format', 'entries', 'added'), 'the file')
        self.entries = data.get('entries') or {}
        self.split = {}
        for name, item in (data.get('added') or {}).items():
            _known(item, ('from', 'entry', 'separate'), name)
            _require('exclude' not in self.entries.get(item.get('from'), {'exclude': 1})
                     and isinstance(item.get('entry'), dict),
                     '%s: an added entry needs its data and a reviewed entry it comes from', name)
            self.split.setdefault(item['from'], []).append((name, item['entry'], bool(item.get('separate'))))
        self.digest = digest
        for name, record in self.entries.items():
            _check_record(name, record)
        for name, record in self.entries.items():
            target = (record.get('same_as') or {}).get('name')
            other = self.entries.get(target, {})
            _require(not {'same_as', 'exclude'} & set(other), '%s: same_as %s is itself left out or merged', name, target)

    @classmethod
    def load(cls, path):
        with open(path, 'rb') as handle:
            raw = handle.read()
        return cls(json.loads(raw.decode('utf-8')), hashlib.sha256(raw).hexdigest())

    def record(self, name):
        record = self.entries.get(name)
        return dict(record, digest=self.digest) if record else None

    def added(self, name):
        """``[(name, entry, record)]`` of the objects split from this entry."""
        return [(new, entry, dict({'digest': self.digest, 'notes': ['Split from the OSC entry %s.' % name]},
                                  **({'separate': True} if separate else {})))
                for new, entry, separate in self.split.get(name, ())]

    def excluded(self, name):
        return (self.entries.get(name) or {}).get('exclude')

    def waits(self, name):
        """True when the entry goes to another OSC entry's transient, so it is imported after it."""
        return bool(((self.entries.get(name) or {}).get('same_as') or {}).get('wait'))


def _match(row, old):
    return isinstance(row, dict) and all(row.get(k) == v for k, v in old.items())


def _aliases(cite, sources):
    """Source aliases for reviewed citations, reusing the entry's own source where it has one."""
    from . import osc

    out = []
    for new in cite:
        if new.get('bibcode'):
            found = [s for s in sources if s['bibcode'] == new['bibcode']]
        else:
            found = [s for s in sources if s['name'] == new['name'] and not s['bibcode']
                     and (not new.get('url') or s['url'] == new['url'])]
        if not found:
            numbers = [int(s['alias']) for s in sources if (s['alias'] or '').isdigit()]
            source = osc._parse_source(dict(new, name=new.get('name') or new['bibcode'],
                                            alias=str(max(numbers or [0]) + 1)))
            source['extra'] = {'yse_review': True}
            sources.append(source)
            found = [source]
        if found[0]['alias'] not in out:
            out.append(found[0]['alias'])
    return ','.join(out)


def _change_row(row, op, sources):
    from . import osc

    names = {s['alias']: s['bibcode'] or s['name'] for s in sources}
    submitted = {k: row.get(k) for k in op.get('set', ())}
    changed = dict(row)
    for key, value in op.get('set', {}).items():
        if value is None:
            changed.pop(key, None)
        else:
            changed[key] = value
    note = {k: op[k] for k in ('note', 'reference', 'setup', 'role') if op.get(k)}
    if 'cite' in op:
        submitted['source'] = [names.get(a, a) for a in osc.source_aliases(row.get('source'))]
        changed['source'] = _aliases(op['cite'], sources)
    if submitted:
        note['submitted'] = submitted
    changed['yse_review'] = note
    return changed


def apply(name, entry, sources, record):
    """The reviewed entry. ``sources`` (parsed) is extended with newly cited papers."""
    entry = entry.copy()
    summary = Counter()
    for op in record.get('sources', ()):
        from . import osc

        found = [s for s in sources if s['alias'] == op['alias']]
        if len(found) != 1 or (found[0]['bibcode'] or found[0]['name']) != op['old']:
            raise ReviewMismatch('%s: source %s is not %s' % (name, op['alias'], op['old']))
        extra = dict(found[0]['extra'] or {}, yse_review={'submitted': op['old']})
        found[0].update(osc._parse_source(dict(op['new'], alias=op['alias'], name=op['new'].get('name') or op['new']['bibcode'])),
                        extra=extra)
        summary['sources'] += 1
    for kind in ('photometry', 'spectra'):
        rows = list(entry.get(kind) or [])
        ops = record.get(kind, ())
        expected = record.get('counts', {}).get(kind)
        if expected is not None and len(rows) != expected:
            raise ReviewMismatch('%s: %d %s rows, reviewed %d' % (name, len(rows), kind, expected))
        for op in ops:
            i = op['index']
            if i >= len(rows) or not _match(rows[i], op['old']):
                raise ReviewMismatch('%s: %s row %d differs from the reviewed value' % (name, kind, i))
            summary[kind + (' dropped' if op.get('drop') else ' changed')] += 1
            rows[i] = None if op.get('drop') else _change_row(rows[i], op, sources)
        if ops:
            entry[kind] = [row for row in rows if row is not None]
        for op in record.get('add_' + kind, ()):
            row = dict(op['row'], source=_aliases(op['cite'], sources), yse_review={'note': op['note'], 'added': True})
            entry[kind] = list(entry.get(kind) or []) + [row]
            summary[kind + ' added'] += 1
    removed = []
    for op in record.get('quantities', ()):
        rows = list(entry.get(op['key']) or [])
        if op.get('old'):
            hits = [i for i, row in enumerate(rows) if _match(row, op['old'])]
            if not hits:
                raise ReviewMismatch('%s: no %s with the reviewed value' % (name, op['key']))
            for i in reversed(hits):
                removed.append(dict(key=op['key'], note=op['note'], submitted=rows[i]))
                if not op.get('new'):
                    del rows[i]
                    continue
                rows[i] = dict(rows[i], **op['new'])
                rows[i]['yse_review'] = {'note': op['note'], 'submitted': op['old']}
                if op.get('cite'):
                    rows[i]['source'] = _aliases(op['cite'], sources)
        else:
            rows.append(dict(op['new'], source=_aliases(op['cite'], sources), yse_review={'note': op['note'], 'added': True}))
        entry[op['key']] = rows
        summary['values'] += 1
    record['summary'] = dict(summary)
    record['removed'] = removed
    return entry


def setup(point_or_spectrum, pair):
    """The reviewed telescope and instrument of a row, else the pair already found."""
    info = point_or_spectrum['info']
    reviewed = ((info.get('extra') or {}).get('yse_review') or {}).get('setup')
    if not reviewed:
        return pair
    info['extra'] = {k: v for k, v in info['extra'].items() if k != 'yse_origin'}
    return tuple(reviewed)


def roles(phot_sets):
    """A reviewed preferred or alternate reduction replaces the automatic label."""
    for phot_set in phot_sets:
        for point in phot_set['points']:
            extra = point['info'].get('extra') or {}
            role = (extra.get('yse_review') or {}).get('role')
            if role:
                extra['yse_reduction'] = dict(extra.get('yse_reduction') or {}, role=role, reviewed=True)


def finish(plan, original_name, record):
    """Identity and position, once the entry is parsed. Keeps the trace in the entry's extra."""
    from . import osc

    t = plan['transient']
    p = record.get('position')
    trace = {k: v for k, v in (('file_sha256', record.get('digest')), ('changes', record.get('summary')),
                               ('removed', record.get('removed')), ('notes', record.get('notes'))) if v}
    if plan['entry_name'] != original_name:
        trace['original_name'] = original_name
    extra = dict(plan['extra'] or {})
    if p:
        old = p['old']
        now = [t['ra'], t['dec']]
        if (old is None) != (None in now) or (old and max(
                abs((now[0] - old[0] + 180) % 360 - 180), abs(now[1] - old[1])) > 1e-5):
            raise ReviewMismatch('%s: position differs from the reviewed value' % original_name)
        t.update(ra=p['ra'], dec=p['dec'])
        plan['warnings'] = [w for w in plan['warnings'] if w != 'no usable position']
        extra['yse_position'] = {k: v for k, v in dict(p, source='review').items() if v is not None}
    if record.get('separate'):
        plan['separate'] = trace['separate'] = True
    same = record.get('same_as')
    if same:
        target = same['name']
        t['name'] = osc.yse_name(target)
        if target not in t['aliases']:
            t['aliases'].insert(0, target)
        if osc._IAU_NAME_RE.match(target):
            t['iau_names'] = [t['name']] + [n for n in t['iau_names'] if n != t['name']]
        plan['same_as'] = trace['same_as'] = dict(same)
    extra['yse_review'] = trace
    plan['extra'] = extra
    changes = ', '.join('%d %s' % (n, k) for k, n in sorted((record.get('summary') or {}).items()))
    plan['warnings'].append('review applied%s' % (': ' + changes if changes else ''))
