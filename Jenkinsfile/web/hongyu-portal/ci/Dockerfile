FROM docker.io/library/composer:2.9@sha256:b09bccd91a78fe8a9ab4b33d707b862e8fe54fec17782e32683ad2a69c46867d AS composer
FROM mcr.microsoft.com/playwright:v1.65.1-resolute@sha256:dcf385f7a31aa1cbb0a7a0c97a539142bf70480b661f89f26a774ec1fe2edd1d

# Ubuntu 26.04 (resolute) ships PHP 8.5, the PHP of the production host (app, on Ubuntu 26.04 since 2026-12-06)
# and the platform version in the project's composer.json. The Playwright base adds Node and Chromium for the
# responsive browser tests.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        php8.5-cli php8.5-sqlite3 php8.5-xml php8.5-mbstring php8.5-curl php8.5-zip php8.5-intl php8.5-bcmath unzip \
    && rm -rf /var/lib/apt/lists/*
COPY --from=composer /usr/bin/composer /usr/local/bin/composer
RUN php --version | grep -F 'PHP 8.5.' && composer --version && node --version
