#!/usr/bin/env bash
# The observer's live proof (US-006), from the repo root:
#   spikes/browser_egress/run_observer_checks.sh A|B
# A: the canary passes with the observer attached; a stray datagram sent with
# probe.py is seen; with the capture on a non-existent interface the canary
# reports observer-dead. B: the same, judged on the host from the capture.
# Tears the project down on exit, however it ends.
set -euo pipefail

SPIKE=spikes/browser_egress
case "${1:-}" in
  A) PROJECT=forage-spike FILE=$SPIKE/compose.yml PROXY_IP=172.30.10.2
     STRAY_IP=172.30.10.1 ;; # on-link: an internal network has no default route
  B) PROJECT=forage-spike-none FILE=$SPIKE/compose.none.yml PROXY_IP=127.0.0.1
     STRAY_IP=127.0.0.1 ;;
  *) echo "usage: $0 A|B" >&2; exit 2 ;;
esac
STRAY_PORT=40999
WRONG_IFACE=nosuchif0

export FORAGE_SPIKE_RUN=${FORAGE_SPIKE_RUN:-observer-$1-$(date +%Y%m%d%H%M%S)}
export FORAGE_SPIKE_DOCKER_VERSION
FORAGE_SPIKE_DOCKER_VERSION=$(docker version --format '{{.Server.Version}}')
export FORAGE_SPIKE_OBSERVER_IFACE=any
OUT=$SPIKE/out/$FORAGE_SPIKE_RUN
CAPTURE=$OUT/observer/capture.txt
mkdir -p "$OUT"/browser "$OUT"/proxy "$OUT"/observer
# The producers are uids 1001, 10001 and a root without DAC_OVERRIDE (Linux).
chmod 0777 "$OUT"/browser "$OUT"/proxy "$OUT"/observer

compose() { docker compose -p "$PROJECT" -f "$FILE" "$@"; }
observer() { python3 -m spikes.browser_egress.observer "$@"; }
trap 'compose --profile "*" down -v >/dev/null 2>&1 || true' EXIT INT TERM

wait_for_capture() { # the control connection to DevTools, or anything, on the wire
  for _ in $(seq 50); do
    compose logs observer 2>&1 | grep 'listening on' >/dev/null && return 0
    sleep 0.2
  done
  echo "observer did not start" >&2
  return 1
}

# Build everything first, and never let a later command recreate the browser: the
# observer would stay in the old container's dead namespace.
compose --profile '*' build
compose up -d proxy browser observer
wait_for_capture
sleep 3

if [ "$1" = A ]; then
  echo "== control flow (canary)"
  compose run --rm --no-deps -T canary
else
  echo "== control flow (attach_smoke, then the capture)"
  compose run --rm --no-deps -T attach_smoke
  sleep 1
  observer liveness "$CAPTURE" "$PROXY_IP" 3128
fi

echo "== stray datagram"
compose exec -T browser python3 /probe/probe.py stray-udp "$STRAY_IP" "$STRAY_PORT"
sleep 1
observer stray "$CAPTURE" "$STRAY_IP" "$STRAY_PORT"

echo "== wrong interface ($WRONG_IFACE): observer-dead expected"
export FORAGE_SPIKE_OBSERVER_IFACE=$WRONG_IFACE
compose up -d --no-deps --force-recreate observer
sleep 2
status=0
if [ "$1" = A ]; then
  compose run --rm --no-deps -T canary || status=$?
else
  compose run --rm --no-deps -T attach_smoke
  sleep 1
  observer liveness "$CAPTURE" "$PROXY_IP" 3128 || status=$?
fi
if [ "$status" -ne 1 ]; then
  echo "fail:observer:wrong-interface-not-detected"
  exit 1
fi
echo "ok:observer:wrong-interface-detected"
