#!/usr/bin/env bash
set -euo pipefail

ci_dir=$(dirname "$0")
target=aarch64-unknown-linux-musl
image=$(docker build --quiet "$ci_dir")
mkdir -p "$WORKSPACE/build-cache" "$WORKSPACE/artifacts"
run=(docker run --rm --init --cpus=4 --memory=6g --user "$(id -u):$(id -g)"
     --workdir /source/publisher
     --mount "type=bind,src=$WORKSPACE/source,dst=/source,readonly"
     --mount "type=bind,src=$WORKSPACE/build-cache,dst=/build-cache"
     --env HOME=/build-cache --env CARGO_HOME=/build-cache/cargo
     --env CARGO_TARGET_DIR=/build-cache/target)

"${run[@]}" "$image" cargo fetch --locked --target x86_64-unknown-linux-gnu --target "$target"
"${run[@]}" --network none "$image" bash -euo pipefail -c '
    cargo fmt --all -- --check
    cargo clippy --locked --offline --jobs 4 --all-targets -- -D warnings
    # Replay tests spawn the CLI. Serialize the test harness so fork cannot
    # momentarily inherit the lock descriptor while another test drops it.
    RUST_TEST_THREADS=1 cargo test --locked --offline --jobs 4

    export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER=aarch64-linux-gnu-gcc
    export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_RUNNER=qemu-aarch64
    export CC_aarch64_unknown_linux_musl=aarch64-linux-gnu-gcc
    export AR_aarch64_unknown_linux_musl=aarch64-linux-gnu-ar
    export RUSTFLAGS="-C link-self-contained=yes"
    target=aarch64-unknown-linux-musl
    cargo build --locked --offline --jobs 4 --release --target "$target"
    cargo test --locked --offline --jobs 4 --release --target "$target" --lib
    binary="$CARGO_TARGET_DIR/$target/release/taiwan-weather-publisher"
    aarch64-linux-gnu-strip --strip-unneeded "$binary"
    readelf -h "$binary" | grep -Eq "Machine:[[:space:]]+AArch64"
    if readelf -lW "$binary" | grep -E "[[:space:]]INTERP[[:space:]]"; then
        echo "The ARM64 executable needs a dynamic interpreter." >&2
        exit 1
    fi
    qemu-aarch64 "$binary" demo --output /tmp/weather-smoke --two-towns
    test -s /tmp/weather-smoke/v1/towns/63000050/short.json
    test -s /tmp/weather-smoke/v1/towns/63000110/week.json
'

bundle="taiwan-weather-${TW_COMMIT}-arm64.tar.gz"
package=$(mktemp -d "$WORKSPACE/build-cache/package.XXXXXX")
trap 'rm -rf -- "$package"' EXIT
configuration=(
    nginx-feed.conf
    systemd/taiwan-weather-alerts.timer
    systemd/taiwan-weather-feed.service
    systemd/taiwan-weather-forecasts.timer
    systemd/taiwan-weather-history.service
    systemd/taiwan-weather-history.timer
    systemd/taiwan-weather-observations.timer
    systemd/taiwan-weather-sync@.service
)
install -d "$package/systemd"
printf '%s\n' "$TW_COMMIT" > "$package/commit.txt"
install -m 0755 "$WORKSPACE/build-cache/target/$target/release/taiwan-weather-publisher" "$package/"
for file in "${configuration[@]}"; do
    install -m 0644 "$WORKSPACE/source/publisher/$file" "$package/$file"
done
(
    cd "$package"
    files=(commit.txt "${configuration[@]}" taiwan-weather-publisher)
    sha256sum "${files[@]}" > SHA256SUMS
    chmod 0644 commit.txt SHA256SUMS
    tar --format=ustar --owner=0 --group=0 --numeric-owner --mtime='@0' -czf "$WORKSPACE/artifacts/$bundle" \
        SHA256SUMS "${files[@]}"
)
cd "$WORKSPACE/artifacts"
sha256sum "$bundle" > "$bundle.sha256"
