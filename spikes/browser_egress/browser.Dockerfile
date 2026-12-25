# Browser image for the browser-egress spike (throwaway). Build context: the repo root.
#   docker build -f spikes/browser_egress/browser.Dockerfile -t forage-spike-browser .
# No ARG, ever (CLAUDE.md invariant 2). The tag matches pyproject's `spike` pin.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble@sha256:1d5f6a9023d01cfbde83df74ac04bd7993bdde2ca3533ae78d1d06db8a2bc9f2

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app
WORKDIR /app

COPY spikes/browser_egress/browser.requirements.txt /app/browser.requirements.txt
RUN pip install --no-cache-dir --no-deps --require-hashes --break-system-packages \
        -r /app/browser.requirements.txt

COPY spikes/__init__.py /app/spikes/__init__.py
COPY spikes/browser_egress/__init__.py spikes/browser_egress/browser_launch.py \
     spikes/browser_egress/cdp_forwarder.py spikes/browser_egress/sandbox_check.py \
     spikes/browser_egress/attach_smoke.py spikes/browser_egress/relay.py \
     spikes/browser_egress/netns_check.py spikes/browser_egress/canary.py \
     spikes/browser_egress/canary_core.py spikes/browser_egress/observer.py \
     spikes/browser_egress/cdp_pipe.py spikes/browser_egress/measure_processes.py \
     spikes/browser_egress/launcher_client.py \
     /app/spikes/browser_egress/

# Topology B socket volumes. A fresh named volume copies its mountpoint's owner
# and mode from the first image that mounts it, so these setgid directories make
# every socket inside take the volume's group (proxy-sock 3001, cdp-sock 3002).
RUN install -d -o pwuser -g 3002 -m 2770 /run/forage/cdp-sock \
 && install -d -o 10001 -g 3001 -m 2770 /run/forage/proxy-sock

USER pwuser
ENTRYPOINT ["python3", "-m", "spikes.browser_egress.browser_launch"]
