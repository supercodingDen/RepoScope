FROM python:3.12.14-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e AS source-tools
ARG GIT_DEBIAN_VERSION=1:2.39.5-0+deb12u3
ARG CA_CERTIFICATES_DEBIAN_VERSION=20250419~deb12u1
ARG PCRE2_DEBIAN_VERSION=10.42-1+deb12u2
ARG APT_DEBIAN_VERSION=2.6.2
ARG OPENSSL_DEBIAN_VERSION=3.0.22-1~deb12u2
ARG GLIBC_VERSION=2.36-9+deb12u15
ARG UTIL_LINUX_VERSION=2.38.1-5+deb12u4
ARG PAM_VERSION=1.5.2-6+deb12u3
ARG ZSTD_VERSION=1.5.4+dfsg2-5+deb12u1
RUN apt-get -o Acquire::Retries=0 update \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=0 install -y --no-install-recommends \
        libc6=${GLIBC_VERSION} libc-bin=${GLIBC_VERSION} \
        bsdutils=1:${UTIL_LINUX_VERSION} util-linux=${UTIL_LINUX_VERSION} \
        util-linux-extra=${UTIL_LINUX_VERSION} mount=${UTIL_LINUX_VERSION} \
        libblkid1=${UTIL_LINUX_VERSION} libmount1=${UTIL_LINUX_VERSION} \
        libsmartcols1=${UTIL_LINUX_VERSION} libuuid1=${UTIL_LINUX_VERSION} \
        libpam0g=${PAM_VERSION} libpam-modules=${PAM_VERSION} \
        libpam-modules-bin=${PAM_VERSION} libpam-runtime=${PAM_VERSION} \
        libzstd1=${ZSTD_VERSION} zlib1g=1:1.2.13.dfsg-1+deb12u1 \
        git=${GIT_DEBIAN_VERSION} ca-certificates=${CA_CERTIFICATES_DEBIAN_VERSION} \
        libpcre2-8-0=${PCRE2_DEBIAN_VERSION} \
        apt=${APT_DEBIAN_VERSION} libapt-pkg6.0=${APT_DEBIAN_VERSION} \
        openssl=${OPENSSL_DEBIAN_VERSION} libssl3=${OPENSSL_DEBIAN_VERSION} \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /var/lib/reposcope/sources \
    && chown 10001:10001 /var/lib/reposcope/sources

FROM source-tools AS dependencies
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never TIKTOKEN_CACHE_DIR=/app/tiktoken-cache
WORKDIR /app
RUN pip install --no-cache-dir uv==0.12.11
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --python /usr/local/bin/python
RUN mkdir -p /app/tiktoken-cache \
    && /app/.venv/bin/python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

FROM dependencies AS test
RUN uv sync --frozen --all-groups --python /usr/local/bin/python
COPY contracts ./contracts
COPY packages ./packages
COPY src ./src
COPY scripts ./scripts
COPY tests ./tests
COPY web/demo/public/recordings ./web/demo/public/recordings
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH="/app/src:/app" PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

FROM source-tools AS runtime
WORKDIR /app
COPY --from=dependencies /app/.venv /app/.venv
COPY --from=dependencies /app/tiktoken-cache /app/tiktoken-cache
COPY scripts/import_local_source.py ./scripts/import_local_source.py
COPY scripts/launch_from_secrets.py ./scripts/launch_from_secrets.py
COPY contracts ./contracts
COPY src ./src
COPY LICENSE NOTICE ./
COPY docs/third-party-notices.md ./docs/third-party-notices.md
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH="/app/src:/app" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp TIKTOKEN_CACHE_DIR=/app/tiktoken-cache
USER 10001:10001
EXPOSE 8000 9000
CMD ["python", "-m", "reposcope", "api"]
