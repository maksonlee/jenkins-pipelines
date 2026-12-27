"""Minimal Google Play Developer API client shared by the Play tools in this directory.

It signs the service-account JWT with openssl and uses only the Python standard library, so it runs with the
Jenkins agent's python3. The service-account JSON never leaves the file the job decodes for this call. It also holds
the edit lifecycle the tools share: open an edit, discard a temporary one, and commit one so that it stops when
changes are already in review, reporting a refusal without echoing Google's response. A request that can be repeated
without changing its result is sent again when Google Play answers HTTP 503.
"""

import base64
import binascii
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = 'https://androidpublisher.googleapis.com/androidpublisher/v3/applications/'
UPLOAD_API_BASE = 'https://androidpublisher.googleapis.com/upload/androidpublisher/v3/applications/'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
SCOPE = 'https://www.googleapis.com/auth/androidpublisher'
# Every commit of these tools stops instead of replacing changes that are already in review.
REVIEW_PARAMETER = 'changesInReviewBehavior=ERROR_IF_IN_REVIEW'
SUBMIT_QUERY = '?' + REVIEW_PARAMETER
DECLARATIONS = r'legal consent|terms of service|privacy policy|data safety|data privacy|content rating|app content'
MISSING_DECLARATION = r'complete|accept|provide|submit|missing|required'
# Google Play answers single requests with HTTP 503 now and then. Only these methods are sent again, after these
# seconds: a repeated POST could commit twice or add an image twice.
REPEATABLE_METHODS = ('GET', 'PUT', 'PATCH', 'DELETE')
RETRY_DELAYS = (5, 15, 45)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def sha256_hex(value: str) -> str:
    if len(value) == 64 and all(char in '0123456789abcdefABCDEF' for char in value):
        return value.lower()
    try:
        decoded = base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
    except (ValueError, binascii.Error):
        decoded = b''
    if len(decoded) != 32:
        raise SystemExit('Google Play returned a malformed SHA-256')
    return decoded.hex()


def openssl_sign(signing_input: str, private_key: str) -> bytes:
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', delete=False) as key_file:
        key_file.write(private_key)
        key_path = key_file.name
    try:
        return subprocess.check_output(
            ['openssl', 'dgst', '-sha256', '-sign', key_path],
            input=signing_input.encode('ascii'),
        )
    finally:
        try:
            os.remove(key_path)
        except OSError:
            pass


def jwt_assertion(service: dict, now=None, sign=None) -> str:
    now = int(time.time()) if now is None else now
    sign = sign or openssl_sign
    header = {'alg': 'RS256', 'typ': 'JWT'}
    payload = {
        'iss': service['client_email'],
        'scope': SCOPE,
        'aud': TOKEN_URL,
        'iat': now,
        'exp': now + 3600,
    }
    signing_input = (
        b64url(json.dumps(header, separators=(',', ':')).encode('utf-8'))
        + '.'
        + b64url(json.dumps(payload, separators=(',', ':')).encode('utf-8'))
    )
    return signing_input + '.' + b64url(sign(signing_input, service['private_key']))


def request_json(method, url, token=None, data=None, content_type='application/json', timeout=300):
    body = None
    headers = {}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    if data is not None:
        body = json.dumps(data).encode('utf-8') if isinstance(data, (dict, list)) else data
        headers['Content-Type'] = content_type
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    delays = list(RETRY_DELAYS) if method in REPEATABLE_METHODS else []
    repeated = False
    while True:
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode('utf-8')
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            detail = error.read().decode('utf-8', errors='replace')
            if repeated and method == 'DELETE' and error.code == 404:
                return {}  # The delete that was answered with 503 had been carried out.
            if error.code != 503 or not delays:
                raise SystemExit(f'Google Play API {method} {url} failed: HTTP {error.code}\n{detail}')
        delay = delays.pop(0)
        print(f'Google Play API {method} {url} answered HTTP 503; sending it again in {delay} s.', file=sys.stderr)
        time.sleep(delay)
        repeated = True


def access_token(service: dict) -> str:
    response = request_json(
        'POST',
        TOKEN_URL,
        data=urllib.parse.urlencode({
            'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
            'assertion': jwt_assertion(service),
        }).encode('utf-8'),
        content_type='application/x-www-form-urlencoded',
    )
    return response['access_token']


def app_url(package_name: str) -> str:
    return API_BASE + urllib.parse.quote(package_name, safe='')


def upload_url(package_name: str) -> str:
    return UPLOAD_API_BASE + urllib.parse.quote(package_name, safe='')


def quote(value: str) -> str:
    return urllib.parse.quote(value, safe='')


def load_service(path: str) -> dict:
    with open(path, 'r', encoding='utf-8') as file:
        return json.load(file)


def open_edit(token: str, base: str) -> str:
    """Open an edit of the app at base and return its path, /edits/<id>."""
    edit = request_json('POST', base + '/edits', token=token)
    return '/edits/' + quote(edit['id'])


def discard_edit(token: str, edit_url: str, label: str) -> bool:
    """Delete a temporary edit and return whether Play confirmed it. While another error is on its way out, a failed
    delete is only reported."""
    failed = sys.exc_info()[0] is not None
    try:
        request_json('DELETE', edit_url, token=token)
    except (Exception, SystemExit):
        if not failed:
            raise
        print(f'{label} temporary edit cleanup was not confirmed.', file=sys.stderr)
        return False
    return True


def safe_api_error(error: BaseException) -> str:
    """The HTTP status and a known reason of a Play API failure, without Google's response text."""
    header, _, response = str(error).partition('\n')
    match = re.search(r'failed: HTTP ([0-9]{3})$', header)
    status = f'HTTP {match[1]}' if match else 'HTTP status unavailable'
    detail = response.lower()
    if 'changes_already_in_review' in detail or 'changes are already in review' in detail:
        reason = 'changes_already_in_review'
    elif ('cannot be sent for review automatically' in detail
            or re.search(r'changesnotsentforreview.{0,40}\bto true\b', detail)):
        reason = 'review_must_be_sent_from_console'
    elif ('sent for review automatically' in detail
            or ('changesnotsentforreview' in detail
                and any(phrase in detail for phrase in ('must not', 'cannot', 'can only be set')))):
        reason = 'save_without_review_not_allowed'
    elif re.search(rf'\b(?:{MISSING_DECLARATION})\b.{{0,100}}\b(?:{DECLARATIONS})\b'
                   rf'|\b(?:{DECLARATIONS})\b.{{0,100}}\b(?:{MISSING_DECLARATION})\b', detail):
        reason = 'legal_declaration_required'
    else:
        reason = 'unknown'
    return f'{status}, reason={reason}.'


def commit_edit(token: str, edit_url: str, query: str, label: str) -> None:
    """Commit an edit with query, which must hold REVIEW_PARAMETER; a refusal names only the status and reason."""
    if REVIEW_PARAMETER not in query:
        raise SystemExit(f'{label}: a commit must stop when changes are already in review')
    try:
        request_json('POST', edit_url + ':commit' + query, token=token)
    except (OSError, ValueError, SystemExit) as error:
        raise SystemExit(f'{label} unconfirmed: {safe_api_error(error)}') from None
