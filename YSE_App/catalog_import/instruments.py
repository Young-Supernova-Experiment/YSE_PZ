"""
Catalogue telescope / instrument strings -> YSE instruments (#894, #1003).

Every string pair found in the catalogue gets a ``CatalogInstrumentAlias`` row naming the YSE
instrument it means, decided in this order (:func:`plan`):

1. the first rule of ``osc_instruments.json`` that matches (:class:`Rules`; Ryan's mappings);
2. an existing YSE instrument of that name;
3. automatically, Telescope/Instrument from the strings (:func:`auto_target`): both given ->
   Telescope/Instrument, one given -> X/X, ``Telescope - Instrument`` in one field -> split.

Empty or meaningless strings (``unknown`` in the file) stay on the ``Unknown`` instrument.
``manage.py catalog_instruments --census <OSC_DIR> --load --apply`` creates the missing telescopes and
instruments and the alias rows; :class:`InstrumentResolver` then resolves strings through the alias
rows, then by instrument name, and falls back to ``Unknown``.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

UNKNOWN = 'Unknown'
MAPPING_PATH = os.path.join(os.path.dirname(__file__), 'osc_instruments.json')


class NoUnknownInstrument(Exception):
    pass


def _norm(value: Optional[str]) -> str:
    return (value or '').strip().lower()


def string_variants(telescope: Optional[str], instrument: Optional[str]) -> List[Tuple[str, str]]:
    """The (telescope, instrument) keys to try: as given, then a ``"Telescope - Instrument"`` field split."""
    out = [(_norm(telescope), _norm(instrument))]
    for field in (instrument, telescope):
        if field and ' - ' in field:
            tel, inst = field.split(' - ', 1)
            out.append((_norm(tel), _norm(inst)))
    return out


class InstrumentResolver:
    """Catalogue strings -> Instrument, cached. Order: alias rows, a unique instrument of that name, Unknown."""

    def __init__(self, catalog: str = 'OSC'):
        self.catalog = catalog
        self._aliases: Optional[Dict[Tuple[str, str], list]] = None
        self._cache: Dict[tuple, object] = {}
        self._unknown = None

    def unknown(self):
        from YSE_App.models import Instrument

        if self._unknown is None:
            self._unknown = Instrument.objects.filter(name=UNKNOWN).order_by('id').first()
            if self._unknown is None:
                raise NoUnknownInstrument("no instrument named 'Unknown'; it is needed for data from unknown instruments")
        return self._unknown

    def _alias_table(self):
        from YSE_App.models import CatalogInstrumentAlias

        if self._aliases is None:
            self._aliases = {}
            for row in CatalogInstrumentAlias.objects.filter(catalog=self.catalog).select_related('yse_instrument'):
                self._aliases.setdefault((_norm(row.telescope), _norm(row.instrument)), []).append(
                    (row.mjd_min, row.mjd_max, row.yse_instrument))
        return self._aliases

    def has_intervals(self, telescope, instrument):
        table = self._alias_table()
        return any(lo is not None or hi is not None for variant in string_variants(telescope, instrument)
                   for lo, hi, _ in table.get(variant, ()))

    def resolve(self, telescope: Optional[str], instrument: Optional[str], mjd: Optional[float] = None):
        key = (telescope or '', instrument or '', mjd if self.has_intervals(telescope, instrument) else None)
        if key not in self._cache:
            self._cache[key] = self._lookup(telescope, instrument, mjd) or self.unknown()
        return self._cache[key]

    def is_unknown(self, instrument) -> bool:
        return instrument.id == self.unknown().id

    def _lookup(self, telescope, instrument, mjd):
        from YSE_App.models import Instrument

        from .provenance import EXACT
        table = self._alias_table()
        variants = string_variants(telescope, instrument)
        # #1096: An accent-insensitive MySQL alias load can retain just one spelling.
        tel, inst = variants[0]
        if self.catalog == 'OSC' and not inst and tel in ('sanchez', 'sánchez'):
            variants.append(('sánchez' if tel == 'sanchez' else 'sanchez', ''))
        exact = self.catalog == 'OSC' and (tel, inst) in EXACT
        for variant in variants:
            if variant == ('', ''):
                continue
            for lo, hi, inst in sorted(table.get(variant, ()), key=lambda item: item[:2] == (None, None)):
                if (lo is None or (mjd is not None and mjd >= lo)) and (hi is None or (mjd is not None and mjd < hi)):
                    if not exact or (_norm(inst.telescope.name), _norm(inst.name)) == variants[0]:
                        return inst
        if exact:
            matches = _target_matches(telescope, instrument)
            return matches[0] if len(matches) == 1 else None
        for _, inst_name in string_variants(telescope, instrument):
            if inst_name:
                qs = Instrument.objects.filter(name__iexact=inst_name)
                if telescope:
                    on_telescope = qs.filter(telescope__name__iexact=telescope)
                    if on_telescope.exists():
                        qs = on_telescope
                if qs.count() == 1:
                    return qs.first()
        return None


NAME_LENGTH = 64          # Telescope.name, Instrument.name
ALIAS_LENGTH = 128        # CatalogInstrumentAlias.telescope / instrument


def _clean(value: Optional[str]) -> str:
    return ' '.join((value or '').split())


class Target(NamedTuple):
    telescope: str
    instrument: str
    existing: Optional[str] = None   # a YSE instrument name to use if there is exactly one
    how: str = 'rule'


class Rules:
    """The rules of ``osc_instruments.json``: patterns -> target telescope / instrument."""

    def __init__(self, data: dict):
        self.unknown = {_norm(v) for v in data.get('unknown', [])}
        self.rules = []
        for rule in data.get('rules', []):
            compiled = {k: re.compile(rule[k], re.IGNORECASE) for k in ('telescope', 'instrument', 'any') if k in rule}
            self.rules.append((compiled, rule))

    @classmethod
    def load(cls, path: str = MAPPING_PATH) -> 'Rules':
        with open(path) as handle:
            return cls(json.load(handle))

    def is_unknown(self, value: str) -> bool:
        return _norm(value) in self.unknown

    def rule_target(self, telescope: Optional[str], instrument: Optional[str]) -> Optional[Target]:
        tel, inst = _clean(telescope), _clean(instrument)
        from .provenance import EXACT
        pair = EXACT.get((_norm(tel), _norm(inst)))
        if pair:
            return Target(*pair, None, 'rule')
        for compiled, rule in self.rules:
            groups = []
            matched = True
            for key, pattern in compiled.items():
                if key == 'any':
                    m = pattern.search(tel) or pattern.search(inst)
                else:
                    m = pattern.fullmatch(tel if key == 'telescope' else inst)
                if m is None:
                    matched = False
                    break
                groups.extend(g for g in m.groups() if g)
            if not matched:
                continue

            def fill(template):
                return re.sub(r'\\(\d)', lambda m: groups[int(m.group(1)) - 1] if len(groups) >= int(m.group(1)) else '',
                              template)[:NAME_LENGTH]

            return Target(fill(rule['target_telescope']), fill(rule['target_instrument']), rule.get('existing'), 'rule')
        return None

    def auto_target(self, telescope: Optional[str], instrument: Optional[str]) -> Optional[Target]:
        """Telescope/Instrument from the strings themselves; None when both are empty or meaningless."""
        tel, inst = _clean(telescope), _clean(instrument)
        if self.is_unknown(tel):
            tel = ''
        if self.is_unknown(inst):
            inst = ''
        if not tel and ' - ' in inst:
            tel, inst = (part.strip() for part in inst.split(' - ', 1))
        elif not inst and ' - ' in tel:
            tel, inst = (part.strip() for part in tel.split(' - ', 1))
        if self.is_unknown(tel):
            tel = ''
        if self.is_unknown(inst):
            inst = ''
        if not tel and not inst:
            return None
        return Target((tel or inst)[:NAME_LENGTH], (inst or tel)[:NAME_LENGTH], None, 'auto')


class PlanRow(NamedTuple):
    telescope: str            # as written in the catalogue
    instrument: str
    rows: int
    kinds: Tuple[str, ...]
    action: str               # use | create | review | unknown
    target: Optional[Target]
    yse_instrument: object    # the Instrument to use (action ``use``), else None


def _target_matches(telescope_name: str, instrument_name: str):
    from YSE_App.models import Instrument

    qs = Instrument.objects.filter(name__iexact=instrument_name, telescope__name__iexact=telescope_name)
    return list(qs.select_related("telescope")[:2])


def _header_camera(target):
    """Legacy P48 bands can be split across two cameras with the same name (#1126)."""
    if (_norm(target.telescope), _norm(target.instrument)) != ('p48', 'cfh12k'):
        return None
    from YSE_App.models import Instrument, TransientPhotometry

    cameras = Instrument.objects.filter(telescope__name__iexact=target.telescope, name__iexact=target.instrument)
    used = list(cameras.filter(pk__in=TransientPhotometry.objects.values('instrument_id'))[:2])
    return used[0] if len(used) == 1 else None


def _unique_instrument(name: str):
    from YSE_App.models import Instrument

    qs = Instrument.objects.filter(name__iexact=name)
    return qs.first() if qs.count() == 1 else None


def plan(counts: Counter, rules: Rules) -> List[PlanRow]:
    """Resolve each pair to an existing or new instrument, Unknown, or duplicate review.

    ``counts`` is :func:`census` output. Reads the database only.
    """
    pairs: Dict[Tuple[str, str], list] = {}
    for (kind, tel, inst), n in counts.items():
        entry = pairs.setdefault((tel[:ALIAS_LENGTH], inst[:ALIAS_LENGTH]), [0, set()])
        entry[0] += n
        entry[1].add(kind)
    resolver = InstrumentResolver()
    out = []
    for (tel, inst), (n, kinds) in sorted(pairs.items(), key=lambda item: -item[1][0]):
        target = rules.rule_target(tel, inst)
        if target is not None:
            found = _unique_instrument(target.existing) if target.existing else None
        else:
            target = rules.auto_target(tel, inst)
            found = resolver._lookup(tel, inst, None) if target else None
        action = 'unknown'
        if target is not None:
            matches = [] if found else _target_matches(target.telescope, target.instrument)
            if len(matches) > 1:
                # Preserve a reviewed alias. Otherwise only P48 has a documented tie-break.
                prior = resolver._lookup(tel, inst, None)
                if prior and (_norm(prior.telescope.name), _norm(prior.name)) == (
                        _norm(target.telescope), _norm(target.instrument)):
                    found = prior
                if found is None:
                    found = _header_camera(target)
                action = 'use' if found else 'review'
            else:
                found = found or (matches[0] if matches else None)
                action = 'use' if found else 'create'
        out.append(PlanRow(tel, inst, n, tuple(sorted(kinds)), action, target, found))
    return out


def describe(row: PlanRow) -> str:
    if row.action == 'use':
        what = 'use %s / %s' % (row.yse_instrument.telescope.name, row.yse_instrument.name)
    elif row.action == 'review':
        what = 'review duplicate %s / %s' % (row.target.telescope, row.target.instrument)
    elif row.action == 'create':
        what = 'create %s / %s (%s)' % (row.target.telescope, row.target.instrument, row.target.how)
    else:
        what = 'Unknown'
    return '%9d  %-18s %-30r %-30r -> %s' % (row.rows, '+'.join(row.kinds), row.telescope, row.instrument, what)


def apply_plan(rows: Iterable[PlanRow], user, *, catalog: str = 'OSC') -> Dict[str, int]:
    """Create the new telescopes and instruments (latitude, longitude, elevation 0, as the TNS import
    does) and one alias row per string pair. Idempotent."""
    from YSE_App.models import CatalogInstrumentAlias, Instrument, Observatory, Telescope

    audit = {'created_by': user, 'modified_by': user}
    created: Dict[Tuple[str, str], object] = {}
    counts = Counter()
    for row in rows:
        if row.action == 'review':
            counts['held for review'] += 1
            continue
        if row.action == 'unknown':
            continue
        inst = row.yse_instrument
        if inst is None:
            key = (row.target.telescope.lower(), row.target.instrument.lower())
            inst = created.get(key)
            if inst is None:
                matches = _target_matches(row.target.telescope, row.target.instrument)
                if len(matches) > 1:
                    counts['held for review'] += 1
                    continue
                inst = matches[0] if matches else None
            if inst is None:
                telescope = Telescope.objects.filter(name__iexact=row.target.telescope).order_by('id').first()
                if telescope is None:
                    observatory, _ = Observatory.objects.get_or_create(
                        name=row.target.telescope, defaults={'utc_offset': 0, 'tz_name': 'UTC', **audit})
                    telescope = Telescope.objects.create(observatory=observatory, name=row.target.telescope,
                                                         latitude=0.0, longitude=0.0, elevation=0.0, **audit)
                    counts['telescopes created'] += 1
                inst = Instrument.objects.create(telescope=telescope, name=row.target.instrument, **audit)
                counts['instruments created'] += 1
            created[key] = inst
        CatalogInstrumentAlias.objects.update_or_create(
            catalog=catalog, telescope=row.telescope, instrument=row.instrument, mjd_min=None, mjd_max=None,
            defaults={'yse_instrument': inst, **audit})
        counts['aliases'] += 1
    return dict(counts)


def census(entries: Iterable[Tuple[str, dict]], reviewed=None) -> Counter:
    """``Counter{(kind, telescope, instrument): rows}`` over OSC entries (observations only, not model rows).

    ``reviewed`` is a ``review.Review``, so that the plan covers the cameras an import with it will use.
    """
    from . import osc, review

    counts: Counter = Counter()
    for name, entry in entries:
        added = 'yse_review_note' in entry
        if reviewed and not added and reviewed.excluded(name):
            continue
        from .provenance import Origins
        sources = [osc._parse_source(s) for s in entry.get('sources') or [] if isinstance(s, dict)]
        record = reviewed.record(name) if reviewed and not added else None
        if record:
            entry = review.apply(name, entry, sources, record)
        dec = osc._best([osc._parse_quantity('dec', q) for q in entry.get('dec') or []
                         if isinstance(q, dict) and q.get('model') in (None, '')])
        origins = Origins(sources, osc.sexagesimal_to_degrees(dec['value'], dec['u_value'], False) if dec else None)
        for kind in ('photometry', 'spectra'):
            for row in entry.get(kind) or []:
                if isinstance(row, dict) and row.get('model') in (None, ''):
                    tel, inst = (row.get('yse_review') or {}).get('setup') or origins.resolve(row, kind)
                    counts[(kind, tel or '', inst or '')] += 1
    return counts
