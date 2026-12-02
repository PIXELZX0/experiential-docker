# syntax=docker/dockerfile:1
# Container image for Experiential (https://github.com/experientiallabs/experiential).
# The package is installed from PyPI at the exact version passed in EXPERIENTIAL_VERSION.

ARG PYTHON_VERSION=3.13
FROM python:${PYTHON_VERSION}-slim-bookworm

ARG EXPERIENTIAL_VERSION
RUN test -n "${EXPERIENTIAL_VERSION}" || (echo "EXPERIENTIAL_VERSION build-arg is required" >&2; exit 1)

# socat: the gateway only binds 127.0.0.1, so socat publishes it on 0.0.0.0 inside the container.
# tini: PID 1 that forwards signals so Ctrl+C / docker stop drain the gateway gracefully.
# /etc/machine-id is removed so EXP generates its own machine id inside the persistent /data volume.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates socat tini \
 && rm -rf /var/lib/apt/lists/* \
 && rm -f /etc/machine-id /var/lib/dbus/machine-id

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN pip install "experiential==${EXPERIENTIAL_VERSION}" \
 && exp --help > /dev/null

# The account home is /data: EXP keeps its generated machine id, credentials and the .exp root there.
RUN useradd --uid 1000 --home-dir /data --create-home --shell /bin/sh exp

COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

ENV HOME=/data \
    XDG_DATA_HOME=/data/.local/share \
    EXP_PORT=8000 \
    EXP_INTERNAL_PORT=18000

USER exp
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health/ready' % os.environ.get('EXP_INTERNAL_PORT','18000'), timeout=4)" || exit 1

LABEL org.opencontainers.image.title="experiential" \
      org.opencontainers.image.description="Experiential open source model gateway, packaged as a container image" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${EXPERIENTIAL_VERSION}"

ENTRYPOINT ["tini", "--", "docker-entrypoint.sh"]
CMD ["serve"]
