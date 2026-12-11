FROM docker.io/library/ubuntu@sha256:d66b366dac61b575bee2aef07e9c26e8070096fbe84a3d4d3eb0da069b5d76db

# homelab-ansible's control node runs Ubuntu 26.04 with ansible-core from the Ubuntu archive; these are its packages
# that the repository's tests and syntax checks use, so that no test is skipped for a missing tool.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ansible-core python3-yaml python3-jinja2 python3-configobj sudo sudo-rs openssh-client openssl \
        php8.5-cli git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
