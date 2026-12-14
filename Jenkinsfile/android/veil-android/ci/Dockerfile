FROM harbor.maksonlee.com/library/android-build-env@sha256:b88ae3849ada50e9943fb7cab8b1073063e1be23189c132395f9a853bb6154d7

# The Android image plus the Rust toolchain veil-android's Gradle build requires exactly: 1.98.0 with the four
# Android targets, Clippy for the native crate's lint, and a host C toolchain for build scripts, proc macros and the
# crate's host tests. The NDK comes from the mounted SDK. rustup-init is one release, checked against the SHA-256
# that the Rust project publishes beside it and that its official Docker image pins (veil-android plan phase 6k).
ARG RUSTUP_VERSION=1.29.3
ARG RUSTUP_SHA256=b1c8cb14e30889e7e2999e6b69e62d9e9b9ffc0f4df8180564d306d9680e6c55
# Ubuntu packages come from the archive's snapshot of the day the base image was built, so a rebuild installs the
# same ones; change it with the base image (veil-android plan phase 6m).
ARG UBUNTU_SNAPSHOT=20261029T000000Z
ENV RUSTUP_HOME=/opt/rust/rustup
ENV PATH=/opt/rust/cargo/bin:$PATH
RUN apt-get --snapshot "${UBUNTU_SNAPSHOT}" update \
    && apt-get --snapshot "${UBUNTU_SNAPSHOT}" install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && curl --proto '=https' --tlsv1.2 --fail --silent --show-error -o /tmp/rustup-init \
        "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/x86_64-unknown-linux-gnu/rustup-init" \
    && echo "${RUSTUP_SHA256}  /tmp/rustup-init" | sha256sum -c - \
    && chmod +x /tmp/rustup-init \
    && CARGO_HOME=/opt/rust/cargo /tmp/rustup-init -y --no-modify-path --profile minimal \
        --default-toolchain 1.98.0 --component clippy \
        --target aarch64-linux-android --target armv7-linux-androideabi \
        --target i686-linux-android --target x86_64-linux-android \
    && rm /tmp/rustup-init \
    && chmod -R a+rX /opt/rust
RUN rustc --version | grep -F 'rustc 1.98.0' && cargo clippy --version \
    && test -f "$(rustc --print sysroot)/share/doc/rust/COPYRIGHT-library.html" \
    && test -f "$(rustc --print sysroot)/share/doc/rust/licenses/MIT.txt"
