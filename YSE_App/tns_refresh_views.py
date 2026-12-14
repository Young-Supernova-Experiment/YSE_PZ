"""Refresh an existing transient from TNS at an editor's request."""

import logging
import traceback

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from YSE_App.models import Transient
from YSE_App.services import tns_resync
from YSE_App.sharing import tns

logger = logging.getLogger(__name__)


@login_required
@require_POST
@csrf_protect
def refresh_tns(request, transient_id):
    if not (request.user.is_staff or request.user.has_perm("YSE_App.change_transient")):
        raise PermissionDenied
    transient = get_object_or_404(Transient, pk=transient_id)
    try:
        result = tns_resync.refresh_from_detail(transient)
    except tns.TNSRateLimited:
        messages.warning(request, "TNS is rate limiting requests. Please try again later.")
    except tns_resync.ResyncError:
        messages.warning(request, "TNS refresh is unavailable. Please contact the site administrator.")
    except Exception as exc:
        # Upstream exceptions may include request details. Keep them out of messages and logs.
        frames = traceback.walk_tb(exc.__traceback__)
        operations = ["%s.%s:%d" % (frame.f_globals.get("__name__"), frame.f_code.co_name, line)
                      for frame, line in frames]
        logger.error("TNS detail refresh failed (%s) in %s", type(exc).__name__, " > ".join(operations))
        if isinstance(exc, PermissionError):
            messages.warning(request, "The server could not access a resource needed for the TNS refresh. "
                             "Please contact the site administrator.")
        else:
            messages.warning(request, "TNS refresh did not finish. Check the data and try again later.")
    else:
        if result is None:
            messages.info(request, "A TNS refresh is already running for this transient.")
        elif result.action == "not_found":
            messages.info(request, "TNS could not find this object.")
        elif result.action == "error":
            if not result.tns_name:
                messages.warning(request, "This transient has no TNS designation. Check its alternate names.")
            else:
                messages.warning(request, "TNS could not return this object. Please try again later.")
        else:
            if result.changed:
                changes = ["%d new photometry points" % result.new_photometry,
                           "%d new spectra" % result.new_spectra]
                if {"TNS_spec_class", "best_spec_class"}.intersection(result.fields):
                    changes.append("classification updated")
                if "redshift" in result.fields:
                    changes.append("redshift updated")
                messages.success(request, "TNS refresh complete. " + ", ".join(changes) + ".")
            elif not result.spectra_failed:
                messages.info(request, "This transient is up to date with TNS.")
            if result.spectra_failed:
                messages.warning(request, "TNS spectra that could not be imported: %d. Please retry later."
                                 % result.spectra_failed)
    return redirect("transient_detail", slug=transient.slug)
