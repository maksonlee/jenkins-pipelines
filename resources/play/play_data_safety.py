"""Verify and save the signed-off Google Play Data safety CSV for one app."""

import csv
import hashlib
import io
import json
import pathlib
import sys
import urllib.request

import play_api


FIELDS = ('Question ID (machine readable)', 'Response ID (machine readable)', 'Response value',
          'Answer requirement', 'Human-friendly question label')


def read_declaration(path: str) -> tuple[str, str]:
    data = pathlib.Path(path).read_bytes()
    text = data.decode('utf-8-sig')
    table = csv.DictReader(io.StringIO(text, newline=''))
    rows = list(table)
    if tuple(table.fieldnames or []) != FIELDS or not rows or any(
            None in row or any(row[field] is None for field in FIELDS)
            or row['Response value'] not in ('', 'TRUE', 'FALSE') for row in rows):
        raise SystemExit('Expected the Google Play Data safety template with valid response values')
    if not any(row['Response value'] for row in rows):
        raise SystemExit('The Google Play Data safety declaration has no answers')
    return text, hashlib.sha256(data).hexdigest()


def verify_policy(url: str) -> None:
    with urllib.request.urlopen(url, timeout=12) as response:
        if response.status != 200 or response.url != url or response.headers.get_content_type() != 'text/html':
            raise SystemExit('The reviewed public privacy-policy URL did not serve HTML directly')


def save(path: str, url: str, package: str, approved_sha256: str, service: dict) -> None:
    text, sha256 = read_declaration(path)
    if sha256 != approved_sha256:
        raise SystemExit('Data safety CSV differs from the approved SHA-256')
    verify_policy(url)
    token = play_api.access_token(service)
    play_api.request_json('POST', play_api.app_url(package) + '/dataSafety', token=token,
                          data={'safetyLabels': text})
    print(f'Google Play accepted the Data safety declaration for {package}. CSV SHA-256 {sha256}.')


if __name__ == '__main__':
    action, path, policy, *args = sys.argv[1:]
    if action == 'check' and not args:
        _, sha = read_declaration(path)
        verify_policy(policy)
        print(sha)
    elif action == 'save' and len(args) == 2:
        save(path, policy, *args, json.load(sys.stdin))
    else:
        raise SystemExit('Use check CSV POLICY_URL or save CSV POLICY_URL PACKAGE APPROVED_SHA256')
