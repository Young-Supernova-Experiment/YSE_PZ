"""Bounded public WISeREP TSV + ASCII exports. Never update an existing observation."""
import csv
import datetime as dt
import email.utils
import fcntl
import hashlib
import io
import json
import math
import re
import time
import zipfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import requests
from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from YSE_App.common import spectrum_arrays
from YSE_App.common.authz import bulk_ingest_denial
from YSE_App.common.collaboration_groups import PUBLIC_COLLABORATION_GROUP_NAME
from YSE_App.common.quality_mask import apply_wavelength_medium
from YSE_App.jobs import job
from YSE_App.models import AlternateTransientNames, Instrument, ObservationGroup, Transient, TransientSpectrum
from YSE_App.services.tns_resync import service_user
from YSE_App.models.credential_models import EncryptedCredential

KIND = "wiserep.public_spectra"
ENDPOINT = "https://www.wiserep.org/search/spectra"
MAX_BYTES = 32 * 1024 * 1024
INTERVAL = 900


def field_key(name):
    return re.sub("[^a-z0-9]", "", name.lower())


def metadata(archive):
    if len(archive.infolist()) > 600 or sum(f.file_size for f in archive.infolist()) > MAX_BYTES * 4:
        raise CommandError("Export exceeds expanded size limit.")
    tables = [f for f in archive.infolist() if f.filename.lower().endswith(".tsv")]
    if len(tables) != 1 or tables[0].file_size > 2000000:
        raise CommandError("Expected one small WISeREP TSV metadata table.")
    reader = csv.DictReader(io.StringIO(archive.read(tables[0]).decode("utf-8-sig")), delimiter="\t")
    fields = {field_key(k): k for k in (reader.fieldnames or [])}
    aliases = {
        "id": ("specid", "spectrumid", "wiserepspecid", "id"),
        "name": ("names", "name", "objname", "objectname", "iauname"),
        "date": ("obsdateut", "obsdate", "observationdate"),
        "instrument": ("instrument", "telinst", "telescopeinstrument"),
        "file": ("spectrumasciifile", "asciifile", "asciifilename", "asciifile1"),
        "public": ("public", "ispublic", "specpublic", "spectrumpublic"),
        "credit": ("bibcode", "reference", "source", "group"),
        "type": ("spectype", "spectrumtype"),
    }
    columns = {key: next((fields[a] for a in choices if a in fields), None) for key, choices in aliases.items()}
    missing = [k for k in ("id", "name", "date", "instrument", "file") if not columns[k]]
    if missing:
        raise CommandError("Unrecognized WISeREP export. Missing " + ", ".join(missing))
    rows = [{k: (row.get(col) or "").strip() if col else "" for k, col in columns.items()} for row in reader]
    if len(rows) > 250:
        raise CommandError("Use one page of at most 250 spectra.")
    return rows


def pixels(archive, filename):
    files = [f for f in archive.infolist() if Path(f.filename).name == Path(filename).name]
    if len(files) != 1 or files[0].file_size > 8000000:
        return []
    result = []
    for line in archive.read(files[0]).decode("utf-8-sig").splitlines():
        parts = line.partition("#")[0].split()
        if not parts:
            continue
        if len(parts) not in (2, 3) or len(result) >= 150000:
            return []
        point = tuple(map(float, parts))
        if not all(map(math.isfinite, point)) or point[0] <= 0 or (result and point[0] <= result[-1][0]):
            return []
        result.append(point)
    return result if len(result) >= 2 else []


def same_pixels(points, existing):
    wave, flux = existing[:2]
    return (len(wave) == len(points) and np.allclose(wave, [p[0] for p in points], rtol=1e-7, atol=0)
            and np.allclose(flux, [p[1] for p in points], rtol=1e-6, atol=0))


@transaction.atomic
def ingest(row, archive, actor):
    if row["public"].lower() not in ("", "yes", "true", "1", "public") or "synthe" in row["type"].lower():
        return "excluded"
    if not re.fullmatch("[0-9]{1,18}", row["id"]):
        return "review"
    ref = "WISeREP spectrum %s" % row["id"]
    known = TransientSpectrum.objects.filter(reference=ref).first()
    if known is not None:
        # Changed files need scientific review, never overwrite released spectra.
        try:
            sample = pixels(archive, row["file"])
        except (ValueError, UnicodeError, OverflowError):
            return "review"
        arrays = spectrum_arrays.arrays_for([known.pk], with_errors=False).get(known.pk)
        return "known" if sample and arrays and same_pixels(sample, arrays) else "review"
    names = [re.sub(r"^(?:SN|AT)\s*(?=20\d\d|19\d\d)", "", s.strip())
             for s in re.split("[,;/]", row["name"]) if s.strip()]
    ids = set(Transient.objects.filter(name__in=names).values_list("pk", flat=True))
    ids.update(AlternateTransientNames.objects.filter(name__in=names).values_list("transient_id", flat=True))
    if len(ids) != 1:
        return "ambiguous" if ids else "unmatched"
    telescope, _, instrument = row["instrument"].rpartition("/")
    matches = Instrument.objects.filter(name__iexact=instrument.strip())
    if telescope:
        matches = matches.filter(telescope__name__iexact=telescope.strip())
    instruments = list(matches[:2])
    if len(instruments) != 1:
        return "review"
    try:
        observed = parse_datetime(row["date"])
        points = pixels(archive, row["file"])
    except (ValueError, UnicodeError, OverflowError):
        return "review"
    if not observed or not points:
        return "review"
    if timezone.is_naive(observed):
        observed = timezone.make_aware(observed, dt.timezone.utc)
    transient = Transient.objects.select_for_update().get(pk=ids.pop())
    window = dt.timedelta(days=1)
    nearby = dict(TransientSpectrum.objects.filter(
        transient=transient, obs_date__range=(observed - window, observed + window)).values_list("pk", "obs_date"))
    for old in spectrum_arrays.arrays_for(nearby, with_errors=False).values():
        if same_pixels(points, old):
            return "duplicate"
    if any(abs((date - observed).total_seconds()) <= 60 for date in nearby.values()):
        return "review"
    if actor is None:
        return "would_add"
    audit = {"created_by": actor, "modified_by": actor}
    group, _ = ObservationGroup.objects.get_or_create(name="WISeREP", defaults=audit)
    spec = TransientSpectrum(transient=transient, obs_group=group, instrument=instruments[0],
                             ra=transient.ra, dec=transient.dec, obs_date=observed, reference=ref,
                             spectrum_notes=row["credit"][:512], quality_mask=apply_wavelength_medium(0, None), **audit)
    # Historical imports must not signal a new follow-up or send notices.
    spec.created_date = spec.modified_date = timezone.now()
    spec.save_base(raw=True)
    spec.groups.add(Group.objects.get_or_create(name=PUBLIC_COLLABORATION_GROUP_NAME)[0])
    if spectrum_arrays.write_pixels(spec, points, user=actor) != len(points):
        raise CommandError("Incomplete spectrum. This record was rolled back.")
    return "added"


def process(data, actor=None, progress=None, require_release=False):
    if len(data) > MAX_BYTES or not zipfile.is_zipfile(io.BytesIO(data)):
        raise CommandError("Expected a public WISeREP ZIP of at most 32 MiB.")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        rows = metadata(archive)
        if require_release and any(not row["public"] for row in rows):
            raise CommandError("Missing explicit public status. No authenticated records imported.")
        counts = Counter(ingest(row, archive, actor) for row in rows)
        if progress is not None:
            progress.extend(hashlib.sha256(r["id"].encode()).hexdigest() for r in rows)
        return dict(counts, rows=len(rows))


@contextmanager
def locked_state():
    directory = Path(settings.WISEREP_STATE_DIR)
    if not directory.is_absolute() or not directory.is_dir():
        raise CommandError("Configure a private absolute WISeREP state directory first.")
    with (directory / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CommandError("Another WISeREP check is active.")
        path = directory / "state.json"
        state = json.loads(path.read_text()) if path.exists() else {}

        def save():
            tmp = directory / "state.tmp"
            tmp.write_text(json.dumps(state))
            tmp.replace(path)

        yield directory, state, save


def retry_delay(value):
    try:
        return max(INTERVAL, int(value))
    except (ValueError, TypeError):
        try:
            return max(INTERVAL, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return 3600


def request_parameters(page):
    params = {"format": "tsv", "files_type": "ascii", "page": page, "num_page": 25}
    if settings.WISEREP_CREDENTIAL_NAME:
        credential = EncryptedCredential.objects.filter(
            name=settings.WISEREP_CREDENTIAL_NAME, service="wiserep",
            kind=EncryptedCredential.KIND_GENERIC, is_active=True).first()
        if not credential or not credential.usable_by(service_user()):
            raise CommandError("No authorized WISeREP download credential.")
        key = credential.get_secret().get("personal_api_key")
        if not isinstance(key, str) or not key.strip():
            raise CommandError("Missing WISeREP download key.")
        params["personal_api_key"] = key.strip()
    return params


def download(page, state, save):
    if state.get("denied"):
        raise CommandError("Access denied previously. Obtain provider clearance before resetting the pause.")
    if time.time() < state.get("next_request", 0):
        raise CommandError("WISeREP cooldown active. Retry later.")
    params = request_parameters(page)
    state["next_request"] = time.time() + INTERVAL
    save()
    try:
        with requests.get(ENDPOINT, params=params,
                          stream=True, timeout=(10, 45), allow_redirects=False) as response:
            if response.status_code != 200:
                if response.status_code in (401, 403):
                    state["denied"] = True
                state["next_request"] = time.time() + retry_delay(response.headers.get("Retry-After"))
                save()
                raise CommandError("WISeREP returned HTTP %d. Check access before resuming." % response.status_code)
            data = bytearray()
            for block in response.iter_content(65536):
                data.extend(block)
                if len(data) > MAX_BYTES:
                    raise CommandError("Export exceeds size limit.")
            return bytes(data)
    except requests.RequestException:
        raise CommandError("WISeREP unavailable. Retry after cooldown.") from None


def run(*, apply=False, page=0, local=None, scheduled=False):
    actor = service_user() if apply else None
    if apply and bulk_ingest_denial(actor):
        raise CommandError("WISeREP requires an authorized ingest account.")
    with locked_state() as (directory, state, save):
        if scheduled:
            page = state.get("cursor", 0)
        cached = directory / ("page-%d.zip" % page)
        authenticated = bool(settings.WISEREP_CREDENTIAL_NAME and not local)
        if local:
            with open(local, "rb") as stream:
                data = stream.read(MAX_BYTES + 1)
        elif not authenticated and not scheduled and cached.exists() and time.time() - cached.stat().st_mtime < 3600:
            data = cached.read_bytes()
        else:
            data = download(page, state, save)
        ids = []
        summary = process(data, actor, ids, require_release=authenticated)
        if not authenticated and not local and not scheduled and not apply:
            cached.write_bytes(data)
        if scheduled:
            # Newest first. Follow a burst across pages until we pass the previous head.
            if page == 0 and ids:
                state["head"] = ids[0]
            if "overlap" not in state and (state.get("previous") in ids or not state.get("previous")):
                state["overlap"] = page + 1
            if len(ids) < 25 or page >= state.get("overlap", 20):
                state["cursor"] = 0
                state["previous"] = state.get("head")
                state.pop("overlap", None)
            else:
                state["cursor"] = page + 1
            state["last_success"] = time.time()
            save()
        return dict(summary, page=page, next_page=page + 1)


@job(KIND, max_attempts=1)
def check_latest(payload):
    if not settings.WISEREP_CRON_ENABLED:
        return {"disabled": True}
    return run(apply=True, scheduled=True)
