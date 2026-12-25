# Controller image for the browser-control spike (spec 2 US-001, throwaway).
#   docker build -f spikes/browser_egress/controller.Dockerfile -t forage-spike-controller .
# Same pinned Playwright image as the browser. No ARG, ever (CLAUDE.md invariant 2).
# The base image bundles the browsers but not the Python package, so the client
# comes from the same hash-pinned requirements as the browser image; the build
# then asserts its version equals pyproject's `spike` pin, and the canary asserts
# it again at start. The controller binds no listening socket; in topology B the
# relay client mode gives it a loopback port in front of cdp.sock.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble@sha256:1d5f6a9023d01cfbde83df74ac04bd7993bdde2ca3533ae78d1d06db8a2bc9f2

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app
WORKDIR /app

COPY spikes/browser_egress/browser.requirements.txt /app/browser.requirements.txt
RUN pip install --no-cache-dir --no-deps --require-hashes --break-system-packages \
        -r /app/browser.requirements.txt \
 && python3 -c "from importlib.metadata import version; assert version('playwright') == '1.66.1'"

COPY spikes/__init__.py /app/spikes/__init__.py
COPY spikes/browser_egress/__init__.py spikes/browser_egress/controller.py \
     spikes/browser_egress/relay.py spikes/browser_egress/sessions.py \
     /app/spikes/browser_egress/

# The registration socket's directory (spec 2 US-002): same owner/group/mode as
# the proxy image bakes, so whichever service first mounts the volume seeds it.
RUN install -d -o 10001 -g 3003 -m 2770 /run/forage/registry-sock

USER pwuser
ENTRYPOINT ["python3", "-m", "spikes.browser_egress.controller"]
