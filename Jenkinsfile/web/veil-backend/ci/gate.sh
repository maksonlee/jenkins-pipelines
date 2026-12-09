#!/bin/bash
# The veil-backend gate on the checkout in $WORKSPACE/source: the server crate's build, Clippy with warnings denied,
# and the tests, which start a real MariaDB and a Vault dev server per test binary. web/veil-backend/ci runs it on
# every push to main, and web/veil-backend/deploy runs it on the commit it stages or activates. Only `cargo fetch`
# has network access; the rest runs with --locked --offline in a container without network. The pinned MariaDB
# tarball and Vault binary are kept on the agent and checked by SHA-256.
set -euo pipefail

test_inputs=/home/administrator/jenkins/veil-test-inputs
mariadb_archive=mariadb-11.8.9-linux-systemd-x86_64.tar.gz
mariadb_sha256=32f8871a2aa38b36aa418b7f4abc6fc0c6ef1ba5a45798cacb2afa52c8a6113b
vault_binary=vault-2.1.0
vault_sha256=256d79454d1e0620d479cb167348bcb689e29a0658816a6fe606e03d5533ea25
cargo_home=/home/administrator/jenkins/rust-cache/veil-backend/cargo

printf '%s  %s\n' "$mariadb_sha256" "$test_inputs/$mariadb_archive" "$vault_sha256" "$test_inputs/$vault_binary" \
  | sha256sum --check --quiet

image=$(docker build --quiet "$(dirname "$0")")
mkdir -p "$cargo_home"
run=(docker run --rm --init --cpus=4 --memory=6g --user "$(id -u):$(id -g)"
     --mount "type=bind,src=$WORKSPACE/source,dst=/app" --workdir /app/server
     --mount "type=bind,src=$cargo_home,dst=/cargo" --env CARGO_HOME=/cargo --env HOME=/tmp
     --mount "type=bind,src=$test_inputs,dst=/inputs,readonly"
     --env "VEIL_TEST_MARIADB_ARCHIVE=/inputs/$mariadb_archive" --env "VEIL_TEST_VAULT_BINARY=/inputs/$vault_binary")

# Dependencies: the only step with network access.
"${run[@]}" "$image" cargo fetch --locked

# The documented gate: no network.
"${run[@]}" --network none "$image" bash -euo pipefail -c '
  cargo build --locked --offline --jobs 4
  cargo clippy --locked --offline --jobs 4 --all-targets -- -D warnings
  cargo test --locked --offline --jobs 4
'
