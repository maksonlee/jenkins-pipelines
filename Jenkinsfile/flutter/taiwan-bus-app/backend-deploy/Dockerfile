FROM docker.io/library/ubuntu@sha256:d66b366dac61b575bee2aef07e9c26e8070096fbe84a3d4d3eb0da069b5d76db

# Ubuntu 26.04's Python, the one the backend runs with on its home host. The backend's PyPI packages are installed
# and its tests run in this container, never on the agent; git is for the tests that build fixture repositories.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        python3 python3-venv git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
