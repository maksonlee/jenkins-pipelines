"""Bind a verified ThingsBoard package and an explicit site to a deployment."""

import argparse
import hashlib
import json
import os
import pathlib
import re
import urllib.parse


APPLICATION_VERSION = '4.4.2+m-a'
SCHEMA_VERSION = 4004002000
UPSTREAM_SOURCE = '1a752bb67f83690630ce92ef67310bb35d6badd9'
SHA256 = re.compile(r'[a-f0-9]{64}')
GIT_HASH = re.compile(r'[a-f0-9]{40}')
SITE_REQUIRED = {
    'ssh_user', 'hostname', 'machine_hostname', 'url', 'database', 'queue_container', 'required_listeners',
    'old_package_version', 'old_application_version', 'old_source_commit', 'old_sha256',
    'baseline_schema_version', 'extension_hashes', 'license_eligible_for_release',
}
TIMINGS = {'readiness_timeout_seconds': (600, 60, 1800), 'stable_observation_seconds': (120, 120, 600)}


def require(condition, error):
    if not condition:
        raise ValueError(error)


def checksum(path):
    with pathlib.Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def validate_site(site):
    require(SITE_REQUIRED <= site.keys() <= SITE_REQUIRED | TIMINGS.keys(), 'invalid_site_fields')
    require(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', site['ssh_user']), 'invalid_ssh_user')
    for key in ('hostname', 'machine_hostname'):
        require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*', site[key]), 'invalid_hostname')
    url = urllib.parse.urlsplit(site['url'])
    require(url.scheme == 'https' and url.hostname == site['hostname'].lower() and not url.username and not url.password
            and not url.path and not url.query and not url.fragment, 'invalid_https_origin')
    for key in ('database', 'queue_container'):
        require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', site[key]), 'invalid_site_identifier')
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.+:~-]*', site['old_package_version'])
            and site['old_application_version'].split('+', 1)[0] == '4.4.1'
            and site['baseline_schema_version'] == 4004001000, 'invalid_rollback_version')
    require(GIT_HASH.fullmatch(site['old_source_commit']) and SHA256.fullmatch(site['old_sha256']),
            'invalid_rollback_identity')
    listeners = site['required_listeners']
    require(isinstance(listeners, list) and listeners and len(set(listeners)) == len(listeners), 'invalid_required_listeners')
    for listener in listeners:
        match = re.fullmatch(r'(?:tcp|udp):([1-9][0-9]{0,4})', listener)
        require(match and int(match[1]) <= 65535, 'invalid_listener')
    require(isinstance(site['extension_hashes'], dict), 'invalid_extension_identities')
    for filename, sha256 in site['extension_hashes'].items():
        require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.jar', filename)
                and SHA256.fullmatch(sha256), 'invalid_extension_identity')
    require(site['license_eligible_for_release'] is True, 'license_update_entitlement_unconfirmed')
    config = dict(site)
    for key, (default, minimum, maximum) in TIMINGS.items():
        seconds = config.setdefault(key, default)
        require(type(seconds) is int and minimum <= seconds <= maximum, 'invalid_deployment_timing')
    return config


def prepare(release, site, artifact, rollback):
    config = validate_site(site)
    require(release.get('build_complete') is True and release.get('git_dirty') is True,
            'release_verification_incomplete')
    require(release['source_commit'] == UPSTREAM_SOURCE and GIT_HASH.fullmatch(release['source_tree']),
            'unexpected_release_source')
    patch_sha = release['source_patch_sha256']
    require(SHA256.fullmatch(patch_sha) and release['package_version'] == f'4.4.2-1+makson.a+p{patch_sha[:12]}'
            and release['application_version'] == APPLICATION_VERSION
            and release['expected_schema_version'] == SCHEMA_VERSION, 'unexpected_release_version')
    require(artifact.is_file() and not artifact.is_symlink() and artifact.suffix == '.deb'
            and rollback.is_file() and not rollback.is_symlink() and rollback.suffix == '.deb'
            and artifact.name != rollback.name, 'invalid_artifact_inputs')
    incoming_sha = checksum(artifact)
    require(incoming_sha == release['sha256'], 'new_artifact_checksum_mismatch')
    require(checksum(rollback) == site['old_sha256'], 'rollback_artifact_checksum_mismatch')
    return {**config, 'incoming_filename': artifact.name, 'old_filename': rollback.name,
            'incoming_sha256': incoming_sha, 'source_commit': UPSTREAM_SOURCE, 'source_tree': release['source_tree'],
            'source_patch_sha256': patch_sha, 'package_version': release['package_version'],
            'application_version': APPLICATION_VERSION, 'target_schema_version': SCHEMA_VERSION, 'git_dirty': True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--release', required=True, type=pathlib.Path)
    parser.add_argument('--rollback', required=True, type=pathlib.Path)
    parser.add_argument('--site', required=True, type=pathlib.Path)
    parser.add_argument('--output', required=True, type=pathlib.Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        release = json.loads(args.release.read_text())
        config = prepare(release, json.loads(args.site.read_text()), pathlib.Path(release['artifact']), args.rollback)
        with args.output.open('x') as stream:
            json.dump(config, stream, indent=2)
            stream.write('\n')
    except (ValueError, KeyError, TypeError, OSError) as error:
        reason = str(error)
        if not re.fullmatch(r'[a-z_]+', reason):
            reason = type(error).__name__
        raise SystemExit(f'Cannot prepare deployment configuration ({reason}).') from None
    print(json.dumps({'package_version': config['package_version'], 'source_commit': config['source_commit'],
                      'source_patch_sha256': config['source_patch_sha256'], 'sha256': config['incoming_sha256']}))


if __name__ == '__main__':
    main()
