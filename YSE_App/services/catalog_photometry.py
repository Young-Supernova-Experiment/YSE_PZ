"""Display and export OSC quantities from already-authorized observations."""
import math
from . import phot_points


def reduction(extra):
    metadata = extra.get('yse_reduction') if isinstance(extra, dict) else None
    return metadata.get('role') if isinstance(metadata, dict) else None


def alternate(p):
    return reduction(getattr(getattr(p, 'catalog_info', None), 'extra', None)) == 'alternate'


def direction(info):
    if info and info.upperlimit:
        return 'upper'
    if info and info.lowerlimit:
        return 'lower'
    return ''


def detected(p):
    info = getattr(p, 'catalog_info', None)
    if info:
        return not direction(info) and phot_points.finite(p.mag) is not None
    return phot_points.is_detection(p.mag, p.mag_err, p.flux, p.flux_err)


def limit(p):
    info = getattr(p, 'catalog_info', None)
    if info:
        return p.mag if info.upperlimit else None
    return phot_points.limiting_mag(p.flux, p.flux_err, p.flux_zero_point)


def threshold(magnitude, zero_point):
    if phot_points.finite(magnitude) is None or phot_points.finite(zero_point) is None:
        return None
    try:
        flux = 10 ** (0.4 * (zero_point - magnitude))
    except OverflowError:
        return None
    return flux if math.isfinite(flux) and flux > 0 else None


def limit_flux(p):
    from YSE_App.catalog_import.osc import magnitude_zero_point

    info = p.catalog_info
    return threshold(p.mag, magnitude_zero_point(p.mag, info.zeropoint, info.fluxdensity))


def fluxcal(mag, mag_err):
    """OSC supplies magnitudes even when the native reference is in linear units."""
    value = threshold(mag, 27.5)
    if value is None:
        return None
    return value, 0.4 * math.log(10) * value * (mag_err or 0)


def native_values(info):
    if info:
        for key in ('fluxdensity', 'flux', 'unabsorbedflux', 'countrate', 'luminosity'):
            value = getattr(info, key)
            if value is not None:
                yield key, value, getattr(info, 'u_' + key) or 'unit unknown', getattr(info, 'e_' + key)


def export_values(p):
    info = getattr(p, 'catalog_info', None)
    if not info:
        return None
    values = {field.name: getattr(info, field.name) for field in info._meta.fields
              if not field.is_relation and getattr(info, field.name) is not None}
    if p.photometry.reference:
        values['reference'] = p.photometry.reference
    if direction(info):
        values['limit'] = direction(info)
        flux = limit_flux(p)
        if flux is not None:
            values['flux_limit'] = flux
            values['fluxcal_limit'] = threshold(p.mag, 27.5)
    return values
