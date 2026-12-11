#!/bin/bash
# homelab-ansible's offline checks, run from its root in the CI container: the unit tests, of which none may be
# skipped (a skip means the image lacks a tool a test runs), and a syntax check of every playbook. Nothing here
# reads a secret or connects to a host.
set -euo pipefail
log=$(mktemp)
trap 'rm -f "$log"' EXIT
ansible --version | head -n 1
python3 --version

echo '== Unit tests'
if ! python3 -m unittest discover -s tests -v > "$log" 2>&1; then
  cat "$log"
  exit 1
fi
grep -E '^(Ran [0-9]+ tests|OK)' "$log"
if grep -E "\.\.\. skipped " "$log"; then
  echo 'Tests were skipped: the image lacks a tool they run.' >&2
  exit 1
fi

echo '== Playbook syntax'
for playbook in playbooks/*.yml; do
  extra=()
  # patch.yml takes its hosts from the run.
  if [ "$playbook" = playbooks/patch.yml ]; then
    extra=(-e patch_hosts=all)
  fi
  ansible-playbook --syntax-check "${extra[@]}" "$playbook" > /dev/null
  echo "ok $playbook"
done
