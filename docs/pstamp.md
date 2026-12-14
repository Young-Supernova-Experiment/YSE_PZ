# Pan-STARRS forced photometry and stamps

Skycell lookup, job submission and status checks use the HTTPS service at
`https://pstamp.ipp.ifa.hawaii.edu` by default. If the operator supplies a
replacement HTTPS base including a path prefix, set `PSTAMP_HTTPS_BASE`
under `[site_settings]` or use the `YSE_PSTAMP_HTTPS_BASE` environment
override. Leave off the script name. Redirects are refused.

The separate result store uses the production download port for photometry,
stamp manifests and FITS images. Downloads use anonymous HTTP. This does
not provide transport integrity. Confirm access with the service operator
before relying on a new host or changing the HTTPS base.
