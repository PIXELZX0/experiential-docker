# syntax=docker/dockerfile:1
# Web portal (customer console + admin) for the Experiential gateway.
# Built on the gateway image so it shares the exact same `experiential` version: the portal
# manages identities, keys, grants and budgets through the gateway's own Python API and CLI.
ARG BASE_IMAGE=ghcr.io/pixelzx0/experiential:latest
FROM ${BASE_IMAGE}

USER root
COPY requirements.txt /opt/portal/requirements.txt
RUN pip install -r /opt/portal/requirements.txt
COPY app /opt/portal/app

USER exp
WORKDIR /opt/portal
ENV EXP_ROOT=/data/.exp \
    PORTAL_DATA_DIR=/data/portal \
    GATEWAY_URL=http://experiential:8000

EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3000/healthz', timeout=4)" || exit 1

ENTRYPOINT ["tini", "--"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "3000", "--proxy-headers", "--forwarded-allow-ips", "*"]
