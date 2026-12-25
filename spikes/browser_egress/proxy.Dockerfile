# Egress proxy for the browser-egress spike (throwaway). Build context: the repo root.
#   docker build -f spikes/browser_egress/proxy.Dockerfile -t forage-spike-proxy .
# No ARG, ever: nothing is configured at build time (see CLAUDE.md invariant 2).
FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY spikes/browser_egress/proxy.requirements.txt /app/proxy.requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /app/proxy.requirements.txt

COPY url_validator.py /app/url_validator.py
COPY spikes/browser_egress/proxy.py /app/proxy.py
COPY spikes/__init__.py /app/spikes/__init__.py
COPY spikes/browser_egress/__init__.py spikes/browser_egress/sessions.py \
     /app/spikes/browser_egress/

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin egress \
 && install -d -o 10001 -g 3001 -m 2770 /run/forage/proxy-sock \
 && install -d -o 10001 -g 3003 -m 2770 /run/forage/registry-sock
USER egress

ENTRYPOINT ["python", "/app/proxy.py"]
