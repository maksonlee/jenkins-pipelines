# The veil-backend CI toolchain plus the aarch64 cross-compiler and Rust target the origin needs. Clippy is not run
# here, but server/rust-toolchain.toml lists it, and rustup would try to install a listed component that is missing.
FROM docker.io/library/rust:1.98.0-bookworm@sha256:82150a52ec202c1b14d7817e14516c392bb7f5cfebd88f1ed531cb37ebd39922

# Debian packages come from the archive snapshot that the base image was built from and that its sources name, so they
# are fixed with its digest and a rebuild installs the same ones; change both together (veil-android plan phase 6m).
ARG DEBIAN_SNAPSHOT=20260824T000000Z
RUN grep -qF "snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}" /etc/apt/sources.list.d/debian.sources \
    && printf 'Types: deb\nURIs: http://snapshot.debian.org/archive/%s/%s\nSuites: %s\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\nCheck-Valid-Until: no\n\n' \
        debian "${DEBIAN_SNAPSHOT}" 'bookworm bookworm-updates' \
        debian-security "${DEBIAN_SNAPSHOT}" bookworm-security \
        > /etc/apt/sources.list.d/debian.sources

RUN rustup target add aarch64-unknown-linux-gnu \
    && rustup component add clippy \
    && apt-get update \
    && apt-get install -y --no-install-recommends gcc-aarch64-linux-gnu libc6-dev-arm64-cross binutils-aarch64-linux-gnu \
    && rm -rf /var/lib/apt/lists/*
RUN rustc --version | grep -F 'rustc 1.98.0' && cargo clippy --version && aarch64-linux-gnu-gcc --version | head -1
