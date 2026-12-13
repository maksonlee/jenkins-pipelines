#!/usr/bin/env bash
set -euo pipefail
umask 077

readonly mode="${1:?}"
readonly tools="$(realpath "$(dirname "$0")")"
readonly inputs="$HOME/.cache/jenkins-thingsboard/inputs"
readonly artifact=release/thingsboard-4.4.2-makson-a.deb

verify_digest() {
    local digest="$1"
    local file="$2"
    [[ "$digest" =~ ^[a-f0-9]{64}$ ]]
    printf '%s  %s\n' "$digest" "$file" | sha256sum --check --status
}

mkdir -p deploy-evidence
verify_digest "${DEB_SHA256:?}" "$artifact"
(cd release && sha256sum --check thingsboard-4.4.2-makson-a.deb.sha256)
python3 -B - "$artifact" <<'PY'
import json
import os
import re
import sys
from pathlib import Path

artifact = Path(sys.argv[1])
release = json.loads(Path('release/release.json').read_text())
patch_sha256 = os.environ['SOURCE_PATCH_SHA256']
expected = {
    'build_complete': True,
    'git_dirty': True,
    'source_commit': '1a752bb67f83690630ce92ef67310bb35d6badd9',
    'source_patch_sha256': patch_sha256,
    'application_version': '4.4.2+m-a',
    'package_version': f'4.4.2-1+makson.a+p{patch_sha256[:12]}',
    'artifact': str(artifact),
    'bytes': artifact.stat().st_size,
    'sha256': os.environ['DEB_SHA256'],
}
if not re.fullmatch('[a-f0-9]{64}', patch_sha256) or any(release.get(key) != value for key, value in expected.items()):
    raise SystemExit('The artifact does not match the reviewed release identity.')
if not re.fullmatch('[a-f0-9]{40}', release.get('source_tree', '')):
    raise SystemExit('The release does not contain a patched Git tree.')
evidence = Path('deploy-evidence')
expected['source_tree'] = release['source_tree']
expected['release_build'] = os.environ['RELEASE_BUILD']
(evidence / 'candidate.json').write_text(json.dumps(expected, indent=2) + '\n')
(evidence / 'package-version.txt').write_text(expected['package_version'] + '\n')
PY

if [[ "${MODE:?}" == verify-only && "$mode" == verify ]]; then
    exit 0
fi
if [[ "$MODE" != activate-production || ! "$mode" =~ ^(verify|activate)$ ]]; then
    echo 'Unexpected deployment mode.' >&2
    exit 1
fi

readonly cfg="${SITE_CONFIG_SHA256:?}"
readonly old="${ROLLBACK_DEB_SHA256:?}"
mkdir -p deploy-inputs
verify_digest "$cfg" "$inputs/$cfg.json"
verify_digest "$old" "$inputs/$old.deb"
install -m 0600 -- "$inputs/$cfg.json" deploy-inputs/site-config.json
install -m 0600 -- "$inputs/$old.deb" deploy-inputs/rollback.deb
verify_digest "$cfg" deploy-inputs/site-config.json
verify_digest "$old" deploy-inputs/rollback.deb
python3 -B "$tools/prepare_config.py" --release release/release.json --rollback deploy-inputs/rollback.deb \
    --site deploy-inputs/site-config.json --output deploy-inputs/release-config.json
target="$(python3 -B - <<'PY'
import json
from pathlib import Path

config = json.loads(Path('deploy-inputs/release-config.json').read_text())
print(f"{config['ssh_user']}@{config['hostname']}")
PY
)"
readonly target
if [[ ! "$target" =~ ^[A-Za-z_][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9.-]*$ ]]; then
    echo 'Invalid production SSH destination.' >&2
    exit 1
fi
printf '%s\n' "$target" > deploy-inputs/target.txt
if [[ "$mode" == verify ]]; then
    exit 0
fi
[[ "$target" == "${TB_DEPLOY_TARGET:?}" ]]

readonly ssh_options=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3)
remote() {
    ssh "${ssh_options[@]}" "$target" "$@"
}

upload="$(remote 'umask 077; mktemp -d /var/tmp/thingsboard-upload.XXXXXXXXXX')"
[[ "$upload" =~ ^/var/tmp/thingsboard-upload\.[A-Za-z0-9]{10}$ ]]
cleanup_upload() {
    if ! remote "rm -rf -- $upload" >/dev/null 2>&1; then
        echo 'Could not remove the temporary ThingsBoard upload directory.' >&2
    fi
}
trap cleanup_upload EXIT
stage="$(remote 'sudo -n mktemp -d /var/tmp/thingsboard-deploy.XXXXXXXXXX')"
[[ "$stage" =~ ^/var/tmp/thingsboard-deploy\.[A-Za-z0-9]{10}$ ]]

scp -q "${ssh_options[@]}" -- "$tools/deploy.py" "$tools/verify_extensions.py" deploy-inputs/release-config.json "$artifact" \
    deploy-inputs/rollback.deb "$target:$upload/"
readonly names=(deploy.py verify_extensions.py release-config.json thingsboard-4.4.2-makson-a.deb rollback.deb)
for name in "${names[@]}"; do
    remote "sudo -n install -m 0600 -- $upload/$name $stage/$name"
done

sha256sum -- "$tools/deploy.py" "$tools/verify_extensions.py" deploy-inputs/release-config.json "$artifact" deploy-inputs/rollback.deb |
    while read -r checksum local_file; do
        printf '%s  %s/%s\n' "$checksum" "$stage" "${local_file##*/}"
    done | remote 'sudo -n sha256sum --check --status'

remote "sudo -n python3 -B $stage/deploy.py run --config $stage/release-config.json" |
    tee deploy-evidence/production.jsonl
