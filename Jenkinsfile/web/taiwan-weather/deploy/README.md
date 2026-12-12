# Taiwan Weather deployment

`web/taiwan-weather/deploy` consumes the ARM64 static Rust publisher artifact from a successful
`web/taiwan-weather/ci` build. Supply the selected CI build number, its full source commit and its
archive SHA-256. The runner checks the whole archive, the commit, the individual file hashes and the
ELF architecture. The trusted deploy helper keeps an independently reviewed digest of every service
and proxy configuration. It connects to the approved Ubuntu origin through the Jenkins worker's
SSH identity with a verified host key and preconfigured noninteractive sudo.

1. Run `verify-only` with the reviewed artifact identity. It works before the public route and
   operator credential are ready.
2. The edge owner adds the DNS-only `taiwan-weather` CNAME pointing to `maksonlee.com` and the
   exact `taiwan-weather.maksonlee.com` TLS SNI match to the existing HAProxy origin route. The
   established Certbot timer and deploy hook handle certificate renewal.
3. Use `stage-only` for the first installation when the public route is ready. The job installs the
   reviewed executable and systemd definitions with services and timers stopped and disabled. It
   provisions the dedicated DNS-01 certificate and verifies public HTTPS. The staged virtual host
   returns HTTP 503 for the catalog and keeps data routes closed.
4. Provision the Central Weather Administration authorization in the origin's operator-managed
   `/etc/taiwan-weather/publisher.env` file. The root-owned file has mode `0600` and contains a
   `CWA_API_KEY` assignment. Only the collector systemd template uses this file. Keep the
   authorization out of Jenkins parameters and the release archive.
5. Run `commission-origin` with the same reviewed identity. The job collects live weather, starts
   the feed and checks national coverage. It uses dedicated `taiwan-weather` units, a collector account,
   an independent feed service user and a loopback listener on `127.0.0.1:8765`. It provisions
   the subdomain certificate through the established DNS-01 Certbot setup and validates the
   dedicated Nginx virtual host over the existing `8443` PROXY protocol listener.
6. Run `activate-production`. The worker verifies the normal public DNS answers and verifies the
   TLS certificate and public weather API at each published address before the origin commits the
   activation. Each approval names the service hostname, commit, CI build and archive digest.

The origin check reads the nationwide catalog, checks observations for all 22 counties, sampled
short and weekly forecasts and the official warning response. A successful warning response can
have zero active alerts. The HTTPS check also checks gzip, HEAD, cache revalidation and private
route visibility. The history timer starts bounded CODiS batches to build station coverage over
time. Existing archived months stay in the feed directory across deployments.

On an active origin, the deploy helper checks observations for all 22 counties and checks warning
freshness after pausing the collector timers. For each stale source it waits up to one minute for
the collector's retry deadline. It then installs and verifies the reviewed executable and runs
each needed collector once before the acceptance checks. A longer deadline leaves the running
feed in place, resumes the timers and reports the time to retry. A failed refresh rolls the
deployment back.

## Publish the Android privacy policy

Run `publish-privacy` with the successful CI build, source commit and archive digest for the
currently installed publisher. The approval also shows the SHA-256 of `privacy.html` from the
pipeline checkout. The job installs the policy at [the public privacy URL](https://taiwan-weather.maksonlee.com/privacy),
validates and reloads Nginx, and checks the document digest over origin and public HTTPS. The
publisher and collector timers continue running. A failed verification restores the prior virtual
host and privacy document. Keep the public URL in the Android settings and Play Console App content.

Keep the deployment receipt for the approved build. If a deployment check fails, the helper restores
the prior publisher binary, restores service and timer state and removes the configuration files
created during the failed run. Origin state, weather data, historical observations and a successfully
issued certificate are retained for a retry.

Review changes to the app repository's systemd and proxy files together with their digests in
`release_ops.py`. Existing origin templates with different contents require maintenance using the
reviewed templates and affected service units. Shared Nginx configuration and edge routing remain
under the edge owner's administration.
