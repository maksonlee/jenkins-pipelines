#!/usr/bin/env python3
"""Verify and install the reviewed Taiwan Weather Linux ARM64 release."""

import argparse
import base64
import gzip
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import select
import shlex
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timedelta, timezone


HOST = "taiwan-weather.maksonlee.com"
SSH_ORIGIN = "ubuntu@app.maksonlee.com"
ACCOUNT = "taiwan-weather"
INSTALL = Path("/opt/taiwan-weather/bin/taiwan-weather-publisher")
FEED = Path("/srv/taiwan-weather")
ENV = Path("/etc/taiwan-weather/publisher.env")
SYSTEMD = Path("/etc/systemd/system")
NGINX = Path("/etc/nginx")
CERTBOT = Path("/etc/letsencrypt")
SNIPPET = NGINX / "snippets/taiwan-weather-feed.conf"
AVAILABLE = NGINX / "sites-available" / HOST
ENABLED = NGINX / "sites-enabled" / HOST
PRIVACY_DOCUMENT = NGINX / "taiwan-weather-privacy.html"
BINARY = INSTALL.name
MAX_SIZE = 32 * 1024 * 1024
MODES = ("verify-only", "stage-only", "commission-origin", "activate-production", "publish-privacy")
PUBLIC_MODES = ("stage-only", "activate-production", "publish-privacy")
WEB = "taiwan-weather-feed.service"
ALERT_COLLECTOR = "taiwan-weather-sync@alerts.service"
OBSERVATION_COLLECTOR = "taiwan-weather-sync@observations.service"
COLLECTORS = ("taiwan-weather-sync@forecasts.service", OBSERVATION_COLLECTOR, ALERT_COLLECTOR)
ALERT_RETRY_WAIT_SECONDS = 60
OBSERVATION_RETRY_WAIT_SECONDS = 60
TIMERS = tuple(f"taiwan-weather-{name}.timer" for name in ("forecasts", "observations", "alerts", "history"))
SERVICES = (WEB, *TIMERS)

# The reviewed configs control service users, filesystem access and public routes.
CONFIG_SHA = {
    "nginx-feed.conf": "d7345b7ee9e006fd46d340ea8cd5dc2351ddb5d94771cd4699c35b097159ef13",
    "systemd/taiwan-weather-alerts.timer": "d4ad8f5d0d23e774605dd7ed1061364c9c01ff48aeb65ff2dabae524575f484a",
    "systemd/taiwan-weather-feed.service": "e4c19c55d531aca894bd8a69c49a19396df00fe3d30458cf124b2cfe2c02fc74",
    "systemd/taiwan-weather-forecasts.timer": "1c0205b1dc35a8e6274c034a04462157d88e406b654486dd5b13208966bc9789",
    "systemd/taiwan-weather-history.service": "288a41d75f7109286aec4d4dc5075f1ee72be2b72f59a4d40749e90c9cda238a",
    "systemd/taiwan-weather-history.timer": "5f8c3714dbacdf174af05e2a72fecc8fc61feedc0492e16346a97b22463ff272",
    "systemd/taiwan-weather-observations.timer": "4240d9acdd329dcc9641a3173b60520d23332f7065cc300fb933d88ff679598f",
    "systemd/taiwan-weather-sync@.service": "33ebce14db43e3dda2087fd746a812e2e37a5690f27d357eccec957ddf139c0b",
}
MEMBERS = {BINARY, "commit.txt", "SHA256SUMS", *CONFIG_SHA}
VHOST_HEADER = f"""server {{
    listen 8443 ssl http2 proxy_protocol;
    server_name {HOST};

    ssl_certificate {CERTBOT}/live/{HOST}/fullchain.pem;
    ssl_certificate_key {CERTBOT}/live/{HOST}/privkey.pem;

"""
VHOST_FOOTER = """    location / { return 404; }
}
"""
VHOST = (VHOST_HEADER + f"    include {SNIPPET};\n" + VHOST_FOOTER).encode()
STAGED_VHOST = (VHOST_HEADER + "    location = /v1/catalog.json { return 503; }\n" + VHOST_FOOTER).encode()
PRIVACY_VHOST = (VHOST_HEADER + f"""    include {SNIPPET};

    location = /privacy {{
        alias {PRIVACY_DOCUMENT};
        default_type text/html;
        charset utf-8;
        limit_except GET {{ deny all; }}
        add_header X-Content-Type-Options nosniff always;
        add_header Content-Security-Policy "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'" always;
    }}
""" + VHOST_FOOTER).encode()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def run(*args, timeout=30, allowed=(0,)):
    completed = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                               env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
    require(completed.returncode in allowed,
            f"{args[0]} {args[1]} failed (exit {completed.returncode}); check the origin service diagnostics")
    return completed.stdout.strip()


def verified_bundle(archive, destination, commit, sha):
    require(archive.is_file() and archive.stat().st_size <= MAX_SIZE, "Missing or oversized release archive")
    require(digest(archive) == sha, "Archive differs from the approved SHA-256")
    hashes = {}
    offset = 0
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            name = member.name
            mode = 0o755 if name == BINARY else 0o644
            require(name in MEMBERS and name not in hashes and member.type == tarfile.REGTYPE,
                    "Unexpected, duplicate or nonregular release file")
            offset += member.size
            require(member.mode == mode and member.size > 0 and offset <= MAX_SIZE,
                    "Invalid archive mode or expanded size")
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
            path.chmod(mode)
            hashes[name] = digest(path)
    require(hashes.keys() == MEMBERS, "Incomplete release archive")
    require((destination / "commit.txt").read_bytes() == f"{commit}\n".encode(),
            "Release commit does not match the reviewed commit")
    checksums = "".join(f"{hashes[name]}  {name}\n" for name in sorted(MEMBERS - {"SHA256SUMS"}))
    require((destination / "SHA256SUMS").read_bytes() == checksums.encode(), "Bundle file SHA-256 mismatch")
    require(all(hashes[name] == value for name, value in CONFIG_SHA.items()),
            "Bundled configs differ from the reviewed origin configuration")
    binary = destination / BINARY
    header = run("readelf", "-h", binary)
    require("ELF64" in header and "AArch64" in header and re.search(r"Type:\s+(DYN|EXEC)\b", header),
            "Expected an ARM64 ELF executable")
    require(not re.search(r"^\s*INTERP\b", run("readelf", "-lW", binary), re.M) and
            "(NEEDED)" not in run("readelf", "-d", binary), "Expected a statically linked executable")
    return {"host": HOST, "commit": commit, "archiveSha256": sha, "binarySha256": hashes[BINARY]}


def metadata(path, mode):
    found = path.lstat()
    require(stat.S_ISREG(found.st_mode) and found.st_uid == 0 and found.st_gid == 0 and
            stat.S_IMODE(found.st_mode) == mode, f"Unexpected ownership, type or mode for {path}")
    return found


def checked_directory(path):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and info.st_mode & 0o022 == 0,
            f"Expected a root-managed directory at {path}")


def check_secret():
    require(os.path.lexists(ENV),
            "Provision the operator credential in /etc/taiwan-weather/publisher.env before commissioning")
    checked_directory(ENV.parent)
    require(metadata(ENV, 0o600).st_size > 0, "Publisher environment is empty")


def publish_file(path, contents, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as staged:
        temporary = Path(staged.name)
        try:
            staged.write(contents)
            staged.flush()
            os.fchmod(staged.fileno(), mode)
            os.fsync(staged.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def install_managed(path, contents, created):
    if os.path.lexists(path):
        metadata(path, 0o644)
        require(path.read_bytes() == contents, f"Existing managed config differs at {path}")
    else:
        publish_file(path, contents, 0o644)
        created.append(path)


def systemd_state(unit):
    enabled = run("systemctl", "is-enabled", unit, allowed=(0, 1, 4))
    active = run("systemctl", "is-active", unit, allowed=(0, 3, 4))
    require(enabled in ("enabled", "disabled", "not-found", "") and
            active in ("active", "inactive", "failed", "unknown"), f"Unexpected state for {unit}")
    return enabled == "enabled", active == "active"


def verified_local_account():
    import pwd

    try:
        identity = pwd.getpwnam(ACCOUNT)
    except KeyError:
        run("useradd", "--system", "--user-group", "--home-dir", FEED, "--shell", "/usr/sbin/nologin", ACCOUNT)
        identity = pwd.getpwnam(ACCOUNT)
    require(identity.pw_uid > 0 and identity.pw_gid > 0 and identity.pw_shell == "/usr/sbin/nologin",
            "Existing weather service account differs from the reviewed unprivileged account")
    if not os.path.lexists(FEED):
        run("install", "-d", "-m", "0755", "-o", ACCOUNT, "-g", ACCOUNT, FEED)
    found = FEED.lstat()
    require(stat.S_ISDIR(found.st_mode) and found.st_uid == identity.pw_uid and found.st_gid == identity.pw_gid and
            stat.S_IMODE(found.st_mode) == 0o755, "Existing publication directory has unexpected ownership or mode")
    mode = FEED / ".feed-mode"
    if mode.exists():
        require(json.loads(mode.read_bytes()).get("mode") == "live", "Existing feed is not a live publication")


def prepare_certificate():
    import pwd

    renewal = CERTBOT / "renewal/piano.maksonlee.com.conf"
    require(renewal.is_file() and renewal.resolve() == renewal,
            "The existing DNS-01 renewal must be a regular origin file")
    source = renewal.read_text(encoding="utf-8")

    def setting(key, pattern):
        choices = re.findall(rf"(?m)^\s*{key}\s*=\s*({pattern})\s*$", source)
        require(len(choices) == 1, f"Existing DNS-01 renewal has an unexpected {key} setting")
        return choices[0]

    setting("authenticator", "dns-cloudflare")
    account = setting("account", "[0-9a-f]{32}")
    server = setting("server", r"https://acme-v02\.api\.letsencrypt\.org/directory")
    credentials = Path(setting("dns_cloudflare_credentials", r"/[A-Za-z0-9._/-]+"))
    propagation = setting("dns_cloudflare_propagation_seconds", "[1-9][0-9]{0,2}")
    found = credentials.lstat()
    require(stat.S_ISREG(found.st_mode) and found.st_uid in (0, pwd.getpwnam("ubuntu").pw_uid) and
            stat.S_IMODE(found.st_mode) == 0o600, "DNS-01 credentials must have the operator's protected file mode")
    run("certbot", "certonly", "--non-interactive", "--keep-until-expiring", "--account", account,
        "--server", server, "--cert-name", HOST, "--domains", HOST, "--dns-cloudflare",
        "--dns-cloudflare-credentials", credentials, "--dns-cloudflare-propagation-seconds", propagation,
        timeout=360)


def connect_tls(address, port, *, proxy=False):
    context = ssl.create_default_context()
    with socket.create_connection((address, port), timeout=10) as transport:
        if proxy:
            transport.sendall(b"PROXY TCP4 192.0.2.23 127.0.0.1 12345 8443\r\n")
        return context.wrap_socket(transport, server_hostname=HOST)


def nginx_ready():
    loaded = run("nginx", "-T")
    require(re.search(r"(?m)^\s*listen 8443 ssl http2 proxy_protocol;\s*$", loaded),
            "Expected the existing shared HTTPS PROXY-protocol listener")
    mapped = [hosts for hosts in re.findall(r"(?m)^\s*server_name\s+([^;]+);", loaded)
              if HOST in hosts.split()]
    require(len(mapped) == int(ENABLED.is_symlink()), "Duplicate or unexpected Nginx site for this hostname")


def install_vhost(created, replaced, *, staged):
    desired = STAGED_VHOST if staged else VHOST
    if not staged and os.path.lexists(PRIVACY_DOCUMENT):
        metadata(PRIVACY_DOCUMENT, 0o644)
        desired = PRIVACY_VHOST
    if not staged and os.path.lexists(AVAILABLE):
        metadata(AVAILABLE, 0o644)
        existing = AVAILABLE.read_bytes()
        if existing != desired and existing in (STAGED_VHOST, VHOST):
            replaced[AVAILABLE] = existing
            publish_file(AVAILABLE, desired, 0o644)
    install_managed(AVAILABLE, desired, created)


def configure_nginx(bundle, created, replaced, *, staged=False):
    nginx_ready()
    install_managed(SNIPPET, (bundle / "nginx-feed.conf").read_bytes(), created)
    install_vhost(created, replaced, staged=staged)
    if os.path.lexists(ENABLED):
        require(ENABLED.is_symlink() and ENABLED.lstat().st_uid == 0 and ENABLED.resolve() == AVAILABLE,
                "Existing Nginx site link does not name the reviewed site")
    else:
        ENABLED.symlink_to(AVAILABLE)
        created.append(ENABLED)
    run("nginx", "-t")
    run("systemctl", "reload", "nginx")


def http_request(path, method="GET", headers=None, *, address="127.0.0.1", tls=False, proxy=False):
    connection = http.client.HTTPConnection(HOST if tls else address, 8443 if proxy else 443 if tls else 8765,
                                             timeout=10)
    try:
        if tls:
            connection.sock = connect_tls(address, connection.port, proxy=proxy)
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        payload = response.read(2 * 1024 * 1024 + 1)
        require(len(payload) <= 2 * 1024 * 1024, "Weather HTTP probe returned an oversized response")
        return response.status, response.headers, payload
    finally:
        connection.close()


def live_document(request, path):
    status, headers, payload = request(path)
    require(status == 200 and headers.get_content_type() == "application/json", f"Invalid HTTP response for {path}")
    parsed = json.loads(payload)
    require(isinstance(parsed, dict) and parsed.get("schemaVersion") == 1 and parsed.get("mode") == "live",
            f"Invalid live weather data for {path}")
    return parsed


def document(request, path, validity):
    parsed = live_document(request, path)
    require(parsed.get("status") == "ok", f"Invalid live weather data for {path}")
    try:
        checked = datetime.fromisoformat(parsed.get("lastSuccessAt", ""))
        age = datetime.now(timezone.utc) - checked
        require(-timedelta(minutes=2) <= age <= validity, f"Weather data is outside the freshness window for {path}")
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid or outdated weather timestamp for {path}") from error
    return parsed


def check_alerts(request):
    alerts = document(request, "/v1/alerts.json", timedelta(minutes=15))
    require(isinstance(alerts.get("items"), list), "Expected a validated list of active warnings")
    return alerts


def observation_counties(catalog):
    counties = catalog.get("countyFiles")
    require(isinstance(counties, dict) and len(counties) == 22, "Weather catalog lacks national coverage")
    return tuple(counties)


def check_observations(request, codes):
    stations = 0
    for code in codes:
        report = document(request, f"/v1/observations/{code}.json", timedelta(hours=2))
        rows = report.get("stations")
        require(report.get("countyCode") == code and isinstance(rows, list) and rows,
                f"Missing station coverage for county {code}")
        stations += len(rows)
    return stations


def check_feed(request, *, all_counties):
    catalog = document(request, "/v1/catalog.json", timedelta(hours=8))
    towns = {town["code"] for town in catalog["towns"]}
    counties = observation_counties(catalog)
    require(len(catalog["towns"]) == len(towns) == 368 and catalog["coverage"] == "nationwide",
            "Weather catalog lacks national coverage")
    codes = counties if all_counties else ("63000", "64000", "09020")
    stations = check_observations(request, codes)
    for town in ("63000050", "64000010", "09020010"):
        for horizon in ("short", "week"):
            forecast = document(request, f"/v1/towns/{town}/{horizon}.json", timedelta(hours=8))
            require(forecast["town"]["code"] == town and forecast["periods"], f"Missing forecast data for {town}")
    alerts = check_alerts(request)

    accept = {"Accept-Encoding": "gzip"}
    status, headers, payload = request("/v1/catalog.json", headers=accept)
    expected_tag = f'"{hashlib.sha256(payload).hexdigest()}"'
    require(status == 200 and headers["Content-Encoding"] == "gzip" and headers["ETag"] == expected_tag,
            "Weather gzip response or validator is incorrect")
    require(json.loads(gzip.decompress(payload)).get("coverage") == "nationwide", "Weather gzip payload is incorrect")
    head, head_headers, _ = request("/v1/catalog.json", "HEAD", headers=accept)
    require(head == 200 and head_headers["ETag"] == expected_tag, "Weather HEAD validator differs")
    cached, _, cached_body = request("/v1/catalog.json", headers={**accept, "If-None-Match": expected_tag})
    require(cached == 304 and not cached_body, "Expected conditional weather response 304")
    for path in ("/.feed-mode", "/.history/466920.json", "/v1/resources/O-A0001-001.json"):
        require(request(path)[0] in (403, 404), "Weather proxy exposed a private or unsupported route")
    return {"counties": len(counties), "towns": len(towns), "observedStations": stations,
            "observationCountiesChecked": len(codes), "activeAlerts": len(alerts["items"]),
            "checkedAt": catalog["checkedAt"]}


def check_staged_feed(request):
    require(request("/v1/catalog.json")[0] == 503, "Expected the dedicated staged weather service response (503)")
    for path in ("/v1/alerts.json", "/.history/466920.json", "/v1/resources/O-A0001-001.json"):
        require(request(path)[0] in (403, 404), "Staged weather site exposed a feed or private route")
    return {"weatherReady": False, "catalogStatus": 503}


def retry(check, *, seconds=40):
    deadline = time.monotonic() + seconds
    while True:
        try:
            return check()
        except (OSError, ValueError, http.client.HTTPException):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def cert_fingerprint(address, port, *, proxy=False):
    with connect_tls(address, port, proxy=proxy) as stream:
        return hashlib.sha256(stream.getpeercert(binary_form=True)).hexdigest()


def origin_certificate():
    fullchain = CERTBOT / "live" / HOST / "fullchain.pem"
    certificate = re.match(r"-----BEGIN CERTIFICATE-----[\s\S]+?-----END CERTIFICATE-----",
                           fullchain.read_text(encoding="ascii"))
    require(certificate, "The dedicated weather certificate is unavailable")
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate[0])).hexdigest()
    presented = cert_fingerprint("127.0.0.1", 8443, proxy=True)
    require(presented == digest, "Origin did not present the dedicated weather certificate")
    return presented


def check_privacy(request, sha):
    status, headers, body = request("/privacy")
    require(status == 200 and headers.get_content_type() == "text/html" and
            hashlib.sha256(body).hexdigest() == sha, "Public privacy policy does not match the reviewed page")
    return {"privacyUrl": f"https://{HOST}/privacy", "privacySha256": sha}


def public_check(expected_cert, *, mode, privacy_sha=None):
    records = socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM)
    addresses = {endpoint[0] for _, _, _, _, endpoint in records}
    require(addresses and all(ipaddress.ip_address(address).is_global for address in addresses),
            "The weather hostname must resolve to the public ingress")
    if mode == "stage-only":
        probe = check_staged_feed
    elif mode == "publish-privacy":
        def probe(request):
            return check_privacy(request, privacy_sha)
    else:
        def probe(request):
            return check_feed(request, all_counties=False)
    for address in sorted(addresses):
        require(cert_fingerprint(address, 443) == expected_cert, "Public ingress did not present the origin certificate")

        def request(*args, **kwargs):
            return http_request(*args, **kwargs, address=address, tls=True)

        evidence = retry(lambda: probe(request), seconds=12)
    return {**evidence, "addressesChecked": len(addresses), "certificateSha256": expected_cert}


def restore_configs(created, replaced, nginx_changes, *, reload_systemd=True):
    for path, contents in replaced.items():
        publish_file(path, contents, 0o644)
    for path in reversed(created):
        path.unlink()
    if reload_systemd:
        run("systemctl", "daemon-reload")
    if nginx_changes:
        run("nginx", "-t")
        run("systemctl", "reload", "nginx")


def restore_services(original, created, replaced, previous, nginx_changes):
    if previous is None:
        INSTALL.unlink(missing_ok=True)
    else:
        previous.replace(INSTALL)
    for unit in reversed(SERVICES):
        run("systemctl", "stop", unit, allowed=(0, 5), timeout=35)
        if not original[unit][0]:
            run("systemctl", "disable", unit, allowed=(0, 1, 5))
    restore_configs(created, replaced, nginx_changes)
    for unit, (enabled, active) in original.items():
        if enabled:
            run("systemctl", "enable", unit)
        if active:
            run("systemctl", "start", unit)


def prepare_collectors(original, jobs):
    paused = []
    try:
        for timer in TIMERS:
            if original[timer][1]:
                run("systemctl", "stop", timer)
                paused.append(timer)
        require(not any(run("systemctl", "is-active", unit, allowed=(0, 3, 4)) in ("active", "activating", "deactivating")
                        for unit in jobs), "A weather collector is running; retry after it finishes")
        if not original[WEB][1]:
            return COLLECTORS
        refresh = []
        for unit, stale, wait in ((OBSERVATION_COLLECTOR, observations_are_stale, wait_for_observation_retry),
                                  (ALERT_COLLECTOR, alerts_are_stale, wait_for_alert_retry)):
            if stale():
                wait()
                refresh.append(unit)
        return refresh
    except (ValueError, OSError, KeyError, TypeError, http.client.HTTPException, subprocess.SubprocessError):
        for timer in paused:
            run("systemctl", "start", timer)
        raise


def wait_for_collector_retry(datasets, label, limit):
    # The state files belong to the collector. Read them with its permissions and
    # return only the latest retry time to the origin helper.
    deadline = run("runuser", "-u", ACCOUNT, "--", "/usr/bin/python3", "-I", "-c", """
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

deadline = datetime.now(timezone.utc)
for dataset in sys.argv[1:]:
    path = Path("/var/lib/taiwan-weather/resources") / (dataset + ".json")
    try:
        with path.open("rb") as source:
            size_limit = 32 * 1024 * 1024
            raw = source.read(size_limit + 1)
    except FileNotFoundError:
        continue
    if len(raw) > size_limit:
        raise ValueError("Weather collector state exceeded the size limit")
    retry_at = json.loads(raw).get("attemptAfter")
    if retry_at is not None:
        deadline = max(deadline, datetime.fromisoformat(retry_at))
print(deadline.isoformat())
""", *datasets, timeout=10)
    seconds = (datetime.fromisoformat(deadline) - datetime.now(timezone.utc)).total_seconds()
    require(seconds <= limit, f"{label} collector is backed off until {deadline}")
    if seconds > 0:
        time.sleep(seconds)


def wait_for_observation_retry():
    wait_for_collector_retry(("O-A0001-001",), "Observation", OBSERVATION_RETRY_WAIT_SECONDS)


def wait_for_alert_retry():
    wait_for_collector_retry(("W-C0033-001", "W-C0033-002"), "Warning", ALERT_RETRY_WAIT_SECONDS)


def observations_are_stale():
    try:
        catalog = live_document(http_request, "/v1/catalog.json")
        check_observations(http_request, observation_counties(catalog))
        return False
    except ValueError:
        return True


def alerts_are_stale():
    try:
        check_alerts(http_request)
        return False
    except ValueError:
        return True


def install_units(bundle, created):
    for name in CONFIG_SHA:
        if name.startswith("systemd/"):
            install_managed(SYSTEMD / Path(name).name, (bundle / name).read_bytes(), created)


def verify_units():
    run("systemd-analyze", "verify", WEB, *COLLECTORS, "taiwan-weather-history.service", *TIMERS)
    run("systemctl", "daemon-reload")
    units = ((WEB, WEB), *((unit, "taiwan-weather-sync@.service") for unit in COLLECTORS),
             ("taiwan-weather-history.service", "taiwan-weather-history.service"))
    for unit, definition in units:
        require(not run("systemctl", "show", "--property=DropInPaths", "--value", unit),
                f"Unexpected systemd overrides for {unit}")
        require(run("systemctl", "show", "--property=FragmentPath", "--value", unit) == str(SYSTEMD / definition),
                f"Incorrect systemd definition for {unit}")
        if unit != WEB:
            require(run("systemctl", "show", "--property=User", "--value", unit) == ACCOUNT,
                    f"Incorrect collector account for {unit}")


def wait_for_public(certificate, stream):
    print(json.dumps({"awaitingPublicCheck": True, "certificateSha256": certificate}), flush=True)
    ready, _, _ = select.select([stream], [], [], 120)
    require(ready and stream.readline(16) == b"verified\n",
            "Public HTTPS verification did not confirm the release; restoring the prior state")


def origin_request(*args, **kwargs):
    return http_request(*args, **kwargs, tls=True, proxy=True)


def publish_privacy(candidate, body, sha, stream):
    require(0 < len(body) <= 16 * 1024 and hashlib.sha256(body).hexdigest() == sha,
            "Privacy policy differs from the approved SHA-256")
    require(AVAILABLE.read_bytes() in (VHOST, PRIVACY_VHOST), "Expected the reviewed live weather virtual host")
    metadata(AVAILABLE, 0o644)
    metadata(INSTALL, 0o755)
    require(digest(INSTALL) == candidate["binarySha256"], "Installed executable differs from the reviewed release")
    nginx_ready()
    require(ENABLED.is_symlink() and ENABLED.lstat().st_uid == 0 and ENABLED.resolve() == AVAILABLE,
            "Expected the reviewed dedicated live weather site link")
    created = []
    replaced = {}
    try:
        if os.path.lexists(PRIVACY_DOCUMENT):
            metadata(PRIVACY_DOCUMENT, 0o644)
            prior = PRIVACY_DOCUMENT.read_bytes()
            if prior != body:
                replaced[PRIVACY_DOCUMENT] = prior
                publish_file(PRIVACY_DOCUMENT, body, 0o644)
        else:
            publish_file(PRIVACY_DOCUMENT, body, 0o644)
            created.append(PRIVACY_DOCUMENT)
        install_vhost(created, replaced, staged=False)
        run("nginx", "-t")
        run("systemctl", "reload", "nginx")
        certificate = retry(origin_certificate)
        policy = retry(lambda: check_privacy(origin_request, sha))
        wait_for_public(certificate, stream)
    except (ValueError, OSError, KeyError, TypeError, http.client.HTTPException, subprocess.SubprocessError):
        if created or replaced:
            restore_configs(created, replaced, True, reload_systemd=False)
        raise
    return {**candidate, **policy, "operation": "publish-privacy", "originTlsVerified": True,
            "certificateSha256": certificate}


def stage_release(bundle, candidate, stream):
    require(all(systemd_state(unit) == (False, False) for unit in SERVICES),
            "Staging requires the weather service and timers to be stopped and disabled")
    if os.path.lexists(AVAILABLE):
        metadata(AVAILABLE, 0o644)
        require(AVAILABLE.read_bytes() == STAGED_VHOST, "A live or unreviewed weather vhost is already installed")
    verified_local_account()
    nginx_ready()
    prepare_certificate()
    INSTALL.parent.mkdir(exist_ok=True)
    checked_directory(INSTALL.parent)
    existed = os.path.lexists(INSTALL)
    if existed:
        metadata(INSTALL, 0o755)
        require(digest(INSTALL) == candidate["binarySha256"], "A different weather publisher is already installed")
    created = []
    nginx_changes = False
    try:
        if not existed:
            publish_file(INSTALL, (bundle / BINARY).read_bytes(), 0o755)
        require(digest(INSTALL) == candidate["binarySha256"], "Staged binary differs from the reviewed release")
        install_units(bundle, created)
        verify_units()
        nginx_changes = True
        configure_nginx(bundle, created, {}, staged=True)
        certificate = retry(origin_certificate)
        staged = retry(lambda: check_staged_feed(origin_request))
        wait_for_public(certificate, stream)
    except (ValueError, OSError, KeyError, TypeError, http.client.HTTPException, subprocess.SubprocessError):
        if not existed:
            INSTALL.unlink(missing_ok=True)
        restore_configs(created, {}, nginx_changes)
        raise
    return {**candidate, **staged, "operation": "stage-only", "originTlsVerified": True,
            "certificateSha256": certificate, "servicesRunning": False}


def install_release(bundle, candidate, mode, stream):
    verified_local_account()
    nginx_ready()
    if mode == "commission-origin":
        prepare_certificate()
    require((CERTBOT / "live" / HOST / "fullchain.pem").is_file(), "Commission the origin certificate before activation")
    original = {unit: systemd_state(unit) for unit in SERVICES}
    verified_release = os.path.lexists(INSTALL)
    if verified_release:
        metadata(INSTALL, 0o755)
    INSTALL.parent.mkdir(exist_ok=True)
    checked_directory(INSTALL.parent)
    jobs = (*COLLECTORS, "taiwan-weather-history.service")
    created = []
    replaced = {}
    nginx_changes = False
    with tempfile.TemporaryDirectory(prefix=".previous-", dir=INSTALL.parent) as recovery:
        previous = Path(recovery) / "binary" if verified_release else None
        if previous is not None:
            os.link(INSTALL, previous)
        refresh = prepare_collectors(original, jobs)
        try:
            install_units(bundle, created)
            publish_file(INSTALL, (bundle / BINARY).read_bytes(), 0o755)
            require(digest(INSTALL) == candidate["binarySha256"], "Installed executable differs from the reviewed binary")
            verify_units()
            for unit in refresh:
                run("systemctl", "start", unit, timeout=920)
            run("systemctl", "restart", WEB)
            weather = retry(lambda: check_feed(http_request, all_counties=True))
            nginx_changes = True
            configure_nginx(bundle, created, replaced)
            certificate = retry(origin_certificate)
            retry(lambda: check_feed(origin_request, all_counties=False))
            if mode == "activate-production":
                wait_for_public(certificate, stream)
            run("systemctl", "enable", "--now", WEB, *TIMERS)
            require(all(systemd_state(unit) == (True, True) for unit in SERVICES), "Weather services or timers failed to start")
        except (ValueError, OSError, KeyError, TypeError, http.client.HTTPException, subprocess.SubprocessError):
            restore_services(original, created, replaced, previous, nginx_changes)
            raise
    return {**candidate, "operation": mode, "originTlsVerified": True, "certificateSha256": certificate,
            "timers": list(TIMERS), "weather": weather}


def origin(args):
    import fcntl

    require(os.geteuid() == 0 and args.operation != "verify-only", "Use the reviewed deployment runner")
    require(platform.machine() == "aarch64", "The intended origin must be ARM64")
    lock_path = "/run/lock/taiwan-weather-deploy.lock"
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb+") as lock:
        metadata(Path(lock_path), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix="taiwan-weather-deploy-") as scratch:
            work = Path(scratch)
            stream = sys.stdin.buffer
            size = int(stream.readline(12))
            require(0 < size <= MAX_SIZE, "Missing or oversized release archive")
            archive = work / "release.tar.gz"
            with archive.open("xb") as target:
                while size:
                    data = stream.read(min(size, 64 * 1024))
                    require(data, "Incomplete release upload")
                    target.write(data)
                    size -= len(data)
            bundle = work / "files"
            candidate = verified_bundle(archive, bundle, args.commit, args.sha)
            if args.operation == "publish-privacy":
                return publish_privacy(candidate, base64.b64decode(args.privacy_body, validate=True),
                                       args.privacy_sha, stream)
            if args.operation != "stage-only":
                check_secret()
            install_root = INSTALL.parent.parent
            install_root.mkdir(mode=0o755, exist_ok=True)
            checked_directory(install_root)
            if args.operation == "stage-only":
                return stage_release(bundle, candidate, stream)
            return install_release(bundle, candidate, args.operation, stream)


def worker(args):
    archive = args.archive
    require(archive is not None, "The reviewed release archive is required")
    with tempfile.TemporaryDirectory(prefix="taiwan-weather-verify-") as scratch:
        candidate = verified_bundle(archive, Path(scratch), args.commit, args.sha)
    if args.operation == "verify-only":
        return candidate

    program = Path(__file__).read_text(encoding="utf-8")
    command = ["sudo", "-n", "/usr/bin/python3", "-I", "-c", program, "origin", args.operation, args.commit, args.sha]
    if args.operation == "publish-privacy":
        privacy = Path(__file__).with_name("privacy.html").read_bytes()
        require(0 < len(privacy) <= 16 * 1024 and hashlib.sha256(privacy).hexdigest() == args.privacy_sha,
                "Privacy policy differs from the approved SHA-256")
        command.extend(("--privacy-sha", args.privacy_sha, "--privacy-body", base64.b64encode(privacy).decode("ascii")))
    remote = shlex.join(command)
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=12",
           SSH_ORIGIN, remote]
    with subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            with archive.open("rb") as source:
                process.stdin.write(f"{archive.stat().st_size}\n".encode())
                shutil.copyfileobj(source, process.stdin)
                process.stdin.flush()
            ready, _, _ = select.select([process.stdout], [], [], 3200)
            require(ready, "Origin did not return a deployment response within its time limit")
            line = process.stdout.readline(65536)
            require(line, "Origin did not return a deployment receipt; review the origin diagnostics")
            receipt = json.loads(line)
            if args.operation in PUBLIC_MODES:
                certificate = receipt.get("certificateSha256", "")
                require(receipt.get("awaitingPublicCheck") is True and re.fullmatch(r"[a-f0-9]{64}", certificate),
                        "Origin did not return its certificate fingerprint for public verification")
                try:
                    public = public_check(certificate, mode=args.operation, privacy_sha=args.privacy_sha)
                except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                    process.stdin.write(b"rejected\n")
                    process.stdin.flush()
                    process.wait(timeout=90)
                    raise
                process.stdin.write(b"verified\n")
                process.stdin.flush()
                line = process.stdout.readline(65536)
                require(line, "Origin did not return the final deploy receipt")
                receipt = {**json.loads(line), "publicVerification": public}
            require(process.wait(timeout=60) == 0, "Origin could not finish the reviewed deployment")
            return receipt
        finally:
            process.stdin.close()
            if process.poll() is None:
                process.terminate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("side", choices=("worker", "origin"))
    parser.add_argument("operation", choices=MODES)
    parser.add_argument("commit")
    parser.add_argument("sha")
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--privacy-sha", default="")
    parser.add_argument("--privacy-body", default="")
    args = parser.parse_args()
    try:
        require(re.fullmatch(r"[a-f0-9]{40}", args.commit) and re.fullmatch(r"[a-f0-9]{64}", args.sha),
                "Provide the reviewed full commit and archive SHA-256")
        if args.operation == "publish-privacy":
            require(re.fullmatch(r"[a-f0-9]{64}", args.privacy_sha), "Provide the reviewed privacy policy SHA-256")
        if args.side == "origin":
            def interrupted(_number, _frame):
                raise InterruptedError("Origin deployment was interrupted")

            signal.signal(signal.SIGTERM, interrupted)
            signal.signal(signal.SIGHUP, interrupted)
        receipt = origin(args) if args.side == "origin" else worker(args)
        print(json.dumps(receipt, sort_keys=True))
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    except (OSError, TypeError, KeyError, tarfile.TarError, subprocess.SubprocessError, http.client.HTTPException):
        parser.exit(1, "Weather deployment check failed; review the origin logs and retained receipt.\n")


if __name__ == "__main__":
    main()
