# Pan-STARRS forced photometry and stamps

Skycell lookup, job submission and status checks use the HTTPS service at
`https://pstamp.ipp.ifa.hawaii.edu` by default. If the operator supplies a
replacement HTTPS base including a path prefix, set `PSTAMP_HTTPS_BASE`
under `[site_settings]` or use the `YSE_PSTAMP_HTTPS_BASE` environment
override. Leave off the script name. Redirects are refused.

The result store is independent of the submission service. When no results
base is configured the cron continues anonymous HTTP downloads. These lack
transport integrity. The old download port does not accept TLS. Check the
four resources in the Ziggy runbook before enabling HTTPS.

Use the provider-confirmed HTTPS results base for the result store,
including any path prefix before the two result collections. The optional
override is `PSTAMP_RESULTS_BASE` under `[site_settings]` or the environment
variable `YSE_PSTAMP_RESULTS_BASE`. Listings, manifests and FITS files use
this base. The client verifies TLS certificates, downloads anonymously,
and refuses redirects. Use the final URL supplied by the service operator.
A blank or invalid override stops retrieval. There is no automatic fallback
to HTTP if certificate verification fails or the service is unavailable.
