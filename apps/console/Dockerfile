# syntax=docker/dockerfile:1.7
ARG NODE_IMAGE=node:24.8.0-alpine3.22@sha256:3e843c608bb5232f39ecb2b25e41214b958b0795914707374c8acc28487dea17
ARG NGINX_IMAGE=nginxinc/nginx-unprivileged:1.31.5-alpine-slim@sha256:736aa11ab9f9c320825722e411661c64559881e15e77f37137eef168ebe9515c

# hadolint ignore=DL3006
FROM ${NODE_IMAGE} AS build
WORKDIR /build/apps/console
COPY apps/console/package.json apps/console/package-lock.json ./
RUN npm ci --ignore-scripts
COPY scripts/ci/picomatch-backport.cjs /build/scripts/ci/picomatch-backport.cjs
COPY ci/picomatch-single-branch-helper.txt /build/ci/picomatch-single-branch-helper.txt
RUN node ../../scripts/ci/picomatch-backport.cjs apply .
COPY docs/dusk-hero-banner.svg /build/docs/dusk-hero-banner.svg
COPY docs/dusk-logo.svg /build/docs/dusk-logo.svg
COPY apps/console/ ./
RUN npm run build && npm prune --omit=dev

# hadolint ignore=DL3006
FROM ${NGINX_IMAGE} AS runtime
USER 0
COPY apps/console/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build --chown=101:101 /build/apps/console/dist /usr/share/nginx/html
RUN apk add --no-cache --upgrade 'pcre2=10.49-r0' \
      'musl=1.2.6-r3' 'musl-utils=1.2.6-r3' 'zlib=1.4-r0' \
      'libcrypto3=3.5.10-r0' 'libssl3=3.5.10-r0' \
      'busybox=1.37.0-r32' 'busybox-binsh=1.37.0-r32' 'ssl_client=1.37.0-r32' \
    && chmod -R a-w /usr/share/nginx/html /etc/nginx/conf.d/default.conf
USER 101:101
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz"]
