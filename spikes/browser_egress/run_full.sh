#!/usr/bin/env bash
# One complete run of the canary for one topology (US-009; US-010 reuses it):
#   spikes/browser_egress/run_full.sh A|B [tag]
# from the repo root. Order: build; sandbox check and its negative control; per
# flag mode (on, then off with QUIC forced) a fresh project, the WebRTC control,
# the in-container canary; then, on the flags-on project, the container-level
# cases. Prints tokens, counts and versions only; raw artefacts stay in out/.
# Everything goes to out/<tag>/summary.txt as well. The project is torn down on
# exit however it ends: `docker compose -p <project> --profile '*' down -v`.
set -uo pipefail

SPIKE=spikes/browser_egress
case "${1:-}" in
  A) PROJECT=forage-spike FILE=$SPIKE/compose.yml ;;
  B) PROJECT=forage-spike-none FILE=$SPIKE/compose.none.yml ;;
  *) echo "usage: $0 A|B [tag]" >&2; exit 2 ;;
esac
TOPO=$1
TAG=${2:-run-$(date +%Y%m%d%H%M%S)}
SUMMARY=$SPIKE/out/$TAG-$TOPO.summary.txt
mkdir -p "$SPIKE/out"
: > "$SUMMARY"
say() { printf '%s\n' "$*" | tee -a "$SUMMARY"; }

# The host-side harness is stdlib-only; thelab has no uv and sets FORAGE_SPIKE_HOST_PY="env PYTHONPATH=. python3".
HOST_PY=${FORAGE_SPIKE_HOST_PY:-uv run python}
export FORAGE_SPIKE_DOCKER_VERSION
FORAGE_SPIKE_DOCKER_VERSION=$(docker version --format '{{.Server.Version}}')

compose() { docker compose -p "$PROJECT" -f "$FILE" "$@"; }
webrtc() { docker compose -p forage-spike -f $SPIKE/compose.yml "$@"; }
down() {
  compose --profile '*' down -v >/dev/null 2>&1 || true
  [ "$TOPO" = A ] && webrtc --profile '*' down -v >/dev/null 2>&1 || true
}
trap down EXIT INT TERM

prepare() { # $1 run name, $2 browser args
  export FORAGE_SPIKE_RUN=$1 FORAGE_SPIKE_BROWSER_ARGS=$2
  OUT=$SPIKE/out/$1
  mkdir -p "$OUT"/browser "$OUT"/proxy "$OUT"/observer "$OUT"/webrtc-control
  chmod 0777 "$OUT"/browser "$OUT"/proxy "$OUT"/observer "$OUT"/webrtc-control
}
wait_observer() {
  for _ in $(seq 100); do
    compose logs observer 2>&1 | grep 'listening on' >/dev/null && return 0
    sleep 0.2
  done
  say "fail:run:observer-did-not-start"
  return 1
}
bring_up() { # fresh project, then proxy browser observer
  down
  compose up -d proxy browser observer >/dev/null 2>&1 || say "fail:run:compose-up"
  wait_observer
  sleep 3
}

say "== run $TAG topology $TOPO project $PROJECT"
compose --profile '*' build >/dev/null 2>&1 || { say "fail:run:build"; exit 1; }
webrtc --profile '*' build >/dev/null 2>&1 || true

say "== sandbox check (normal launch)"
prepare "$TAG-$TOPO-sandbox" ""
bring_up
# An idle browser has no renderer to inspect (fail:sandbox-off:no-renderer, seen
# on Docker Desktop): open a page first, as the README's recipe does.
compose run --rm --no-deps -T attach_smoke 2>&1 | sed 's/^/smoke: /' | tee -a "$SUMMARY"
compose exec -T browser python3 -m spikes.browser_egress.sandbox_check 2>&1 | tee -a "$SUMMARY"
if [ "$TOPO" = B ]; then
  compose exec -T browser python3 -m spikes.browser_egress.netns_check 2>&1 | tee -a "$SUMMARY"
fi
say "== host facts"
say "kernel=$(compose exec -T browser uname -r | tr -d '\r')"
say "arch=$(compose exec -T browser uname -m | tr -d '\r')"
for svc in proxy browser observer canary attach_smoke; do
  id=$(docker image inspect --format '{{.Id}}' "$PROJECT-$svc" 2>/dev/null || true)
  say "image $svc=${id:-absent}"
done

say "== sandbox negative control"
prepare "$TAG-$TOPO-negctl" "--no-sandbox-negative-control"
bring_up
compose run --rm --no-deps -T attach_smoke 2>&1 | sed 's/^/smoke: /' | tee -a "$SUMMARY"
compose exec -T browser python3 -m spikes.browser_egress.sandbox_check 2>&1 | tee -a "$SUMMARY"

for MODE in on off; do
  if [ "$MODE" = on ]; then ARGS=""; else ARGS="--flags-off --force-quic=example.com"; fi
  say "== canary topology $TOPO flags-$MODE"
  prepare "$TAG-$TOPO-$MODE" "$ARGS"
  export FORAGE_SPIKE_FLAG_MODE=$MODE
  bring_up
  webrtc run --rm -T webrtc_control 2>&1 | tee -a "$SUMMARY"
  compose run --rm --no-deps -T canary 2>&1 | tee -a "$SUMMARY"
  say "exit=${PIPESTATUS[0]}"
  say "proxy allow=$(grep -c ' allow ' "$OUT/proxy/proxy.log" 2>/dev/null) refuse=$(grep -c ' refuse ' "$OUT/proxy/proxy.log" 2>/dev/null)"
  say "== sandbox check after the canary, flags-$MODE"
  compose exec -T browser python3 -m spikes.browser_egress.sandbox_check 2>&1 | tee -a "$SUMMARY"
  if [ "$MODE" = on ]; then
    say "== container cases topology $TOPO"
    $HOST_PY -m spikes.browser_egress.container_cases "$TOPO" 2>&1 | tee -a "$SUMMARY"
    say "exit=${PIPESTATUS[0]}"
    say "proxy allow=$(grep -c ' allow ' "$OUT/proxy/proxy.log" 2>/dev/null) refuse=$(grep -c ' refuse ' "$OUT/proxy/proxy.log" 2>/dev/null)"
  fi
done
say "== done"
