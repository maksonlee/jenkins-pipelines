"""Collect the Google Play release notes of an app for one track.

Usage: release_notes.py RELEASE_NOTES_DIR TRACK > notes.json

RELEASE_NOTES_DIR is <module>/src/main/play/release-notes with one directory per Play language. Each language uses
its <TRACK>.txt, or default.txt when that is missing or empty, of at most 500 characters. The output maps language to
text, as play_upload.py reads it; the file each language uses is logged on stderr. The native and Flutter releases
check their notes with it before the build and the native upload sends what it writes. It imports nothing, so it
also runs with python3 -I.
"""

import json
import pathlib
import re
import sys

LIMIT = 500
# A Google Play language code, such as en-US, es-419 or fil; the store listing uses the same codes.
LANGUAGE = re.compile(r'[a-z]{2,3}(?:-(?:[A-Z]{2}|[0-9]{3}))?')


def collect(notes_dir, track, log=None):
    if re.fullmatch(r'[a-z][a-z0-9:_-]{0,40}', track) is None:
        raise SystemExit('Unexpected track name')
    languages = sorted(path for path in pathlib.Path(notes_dir).iterdir() if path.is_dir()) \
        if pathlib.Path(notes_dir).is_dir() else []
    if not languages:
        raise SystemExit(f'Missing Google Play release notes under {notes_dir}')
    notes = {}
    for language in languages:
        if not LANGUAGE.fullmatch(language.name):
            raise SystemExit(f'Not a Google Play language: {language.name}')
        for name in (f'{track}.txt', 'default.txt'):
            path = language / name
            text = path.read_text(encoding='utf-8').strip() if path.is_file() else ''
            if text:
                break
        else:
            raise SystemExit(f'Missing non-empty {track}.txt or default.txt in {language}')
        if len(text) > LIMIT:
            raise SystemExit(f'{path} exceeds {LIMIT} characters: {len(text)}')
        if log:
            print(f'{language.name}: {name}', file=log)
        notes[language.name] = text
    return notes


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    json.dump(collect(sys.argv[1], sys.argv[2], log=sys.stderr), sys.stdout, ensure_ascii=False)
