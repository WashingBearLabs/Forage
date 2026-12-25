# The observer for the browser-egress spike (throwaway). Build context: the repo root.
#   docker build -f spikes/browser_egress/observer.Dockerfile -t forage-spike-observer .
# No ARG, ever (CLAUDE.md invariant 2). alpine 3.22 by digest, looked up 2026-12-23.
# The one spike container that runs as uid 0: tcpdump fails as uid 1000. It stays
# uid 0 with NET_RAW only. No `-Z root`: that flag calls initgroups, which needs
# SETGID (measured); this package has no drop-privileges user, so without -Z it
# never changes user.
FROM alpine:3.22@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f

RUN apk add --no-cache tcpdump=4.99.5-r1

ENV SPIKE_OBSERVER_IFACE=any

# -s 96: headers only. The redirect truncates, so a capture that fails to start
# (a wrong interface) leaves an empty file, never an earlier run's.
ENTRYPOINT ["sh", "-c", "exec tcpdump -i \"$SPIKE_OBSERVER_IFACE\" -p -nn -tt -l --immediate-mode -s 96 > /out/capture.txt"]
