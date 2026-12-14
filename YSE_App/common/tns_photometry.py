"""Build TNS photometry uploads without initializing any cron services."""

import numpy as np
from astropy.time import Time

from YSE_App.common.collaboration_groups import TNS_IMPORT_COLLABORATION_GROUPS
from YSE_App.common.data_references import TNS_PHOTOMETRY_REPORT_KEYS, tns_reference_with_reports, tns_report_id
from YSE_App.common.tns_photometry_map import TNS_OBS_GROUP_NAME, resolve_tns_photometry


def parse_photometry(jd, PhotUploadAll=None, *, clobber=False):
    if not PhotUploadAll:
        PhotUploadAll = {"mjdmatchmin":0.01,
                         "clobber":clobber}

    tmag,tmagerr,tfilt,tinst,tobsdate,obsgroups,mjd =\
        np.array([]),np.array([]),np.array([]),np.array([]),np.array([]),np.array([]),np.array([])

    nondetectmaglim,nondetectdate,nondetectfilt,nondetectins = "","","",""
    report_ids = np.array([], dtype=object)

    for p in jd['photometry']:
        resolved = resolve_tns_photometry(
            p['instrument']['name'],
            p['filters']['name'],
        )
        yse_instrument = resolved.instrument
        yse_band = resolved.band
        yse_obs_hint = resolved.obs_group_hint

        if 'mag' in p['flux_unit']['name'].lower():
            tmag = np.append(tmag,p['flux'])
            tmagerr = np.append(tmagerr,p['fluxerr'])
            if not p['flux']:
                nondetectmaglim = p['limflux']
                nondetectdate = p['obsdate']
                nondetectfilt = yse_band
                nondetectins = yse_instrument
        else:
            tmag = np.append(tmag,-99)
            tmagerr = np.append(tmagerr,-99)

        tobsdate = np.append(tobsdate,p['obsdate'])
        mjd = np.append(mjd,Time(p['obsdate'], scale='utc').mjd)
        observer = p.get('observer') or yse_obs_hint
        obsgroups = np.append(obsgroups, observer)
        tinst = np.append(tinst, yse_instrument)
        tfilt = np.append(tfilt, yse_band)
        report_ids = np.append(report_ids, tns_report_id(p, TNS_PHOTOMETRY_REPORT_KEYS))

    disc_flag = np.zeros(len(tmag))
    iMag = np.where((tmag != -99) & (tmag != None))[0]
    indx = np.where((mjd[iMag] == np.min(mjd[iMag])))[0]
    disc_flag[iMag[indx]] = 1

    photometrycount = 0
    for ins in np.unique(tinst):

        # #645: TNS-reported points get their own header (a dedicated TNS obs_group), so they are
        # never mixed with the same survey's forced photometry; the reference says where they came from.
        photometrydict = {'instrument':ins,
                          'obs_group':TNS_OBS_GROUP_NAME,
                          'groups': list(TNS_IMPORT_COLLABORATION_GROUPS),
                          'reference': tns_reference_with_reports(jd, report_ids[tinst == ins]),
                          'photdata':{}}

        for f,k in zip(np.unique(tfilt),range(len(np.unique(tfilt)))):
            # put in the photometry
            for m,me,od,df in zip(tmag[(f == tfilt) & (ins == tinst)],
                                         tmagerr[(f == tfilt) & (ins == tinst)],
                                         tobsdate[(f == tfilt) & (ins == tinst)],
                                         disc_flag[(f == tfilt) & (ins == tinst)]):
                if not m and not me: continue #and not flx and not fe: continue
                PhotUploadDict = {'obs_date':od.replace(' ','T'),
                                  'band':f,
                                  'groups': list(TNS_IMPORT_COLLABORATION_GROUPS)}
                if m: PhotUploadDict['mag'] = m
                else: PhotUploadDict['mag'] = None
                if me: PhotUploadDict['mag_err'] = me
                else: PhotUploadDict['mag_err'] = None
                PhotUploadDict['flux'] = None
                PhotUploadDict['flux_err'] = None
                if df: PhotUploadDict['discovery_point'] = 1
                else: PhotUploadDict['discovery_point'] = 0
                PhotUploadDict['data_quality'] = 0
                PhotUploadDict['forced'] = None
                PhotUploadDict['flux_zero_point'] = None
                PhotUploadDict['diffim'] = None

                photometrydict['photdata']['%s_%i'%(od.replace(' ','T'),k)] = PhotUploadDict
        PhotUploadAll[photometrycount] = photometrydict
        photometrycount += 1

    if nondetectdate: nondetectdate = nondetectdate.replace(' ','T')
    return PhotUploadAll,nondetectdate,nondetectmaglim,nondetectfilt,nondetectins
