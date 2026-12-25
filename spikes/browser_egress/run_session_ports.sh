#!/usr/bin/env bash
# One run of spec 2 US-003 (a proxy port per session) for one topology:
#   spikes/browser_egress/run_session_ports.sh A|B [tag]
# from the repo root. The same cases as run_sessions.sh where they apply
# (fixture scenarios with zero challenges expected, every connection type,
# WebSocket first, revoke closing a tunnel and the listener), plus the
# cross-port / range-sweep case and listener count and memory at 0, 10 and 64
# live sessions. Prints tokens and counts only; raw artefacts stay in
# out/<tag>-<topo>/. The registry key is deleted on exit, however it ends.
set -uo pipefail

SPIKE=spikes/browser_egress
case "${1:-}" in
  A) PROJECT=forage-spike FILE=$SPIKE/compose.yml OVER=$SPIKE/compose.ports.yml
     BROWSER_ARGS="--cdp-pipe" ;;
  B) PROJECT=forage-spike-none FILE=$SPIKE/compose.none.yml OVER=$SPIKE/compose.ports.none.yml
     BROWSER_ARGS="--cdp-pipe --background-relay --session-pool" ;;
  *) echo "usage: $0 A|B [tag]" >&2; exit 2 ;;
esac
TOPO=$1
TAG=${2:-ports-$(date +%Y%m%d%H%M%S)}-$TOPO
OUT=$SPIKE/out/$TAG
SUMMARY=$SPIKE/out/$TAG.summary.txt
HOST_PY=${FORAGE_SPIKE_HOST_PY:-uv run python}
KEY=$SPIKE/out/registry.key
mkdir -p "$OUT"/browser "$OUT"/proxy "$OUT"/observer "$OUT"/controller
chmod 0777 "$OUT"/browser "$OUT"/proxy "$OUT"/observer "$OUT"/controller
: > "$SUMMARY"
say() { printf '%s\n' "$*" | tee -a "$SUMMARY"; }

export FORAGE_SPIKE_RUN=$TAG FORAGE_SPIKE_BROWSER_ARGS=$BROWSER_ARGS
export FORAGE_SPIKE_ALLOWLIST="example.com,example.org,iana.org,www.iana.org"
compose() { docker compose -p "$PROJECT" -f "$FILE" -f "$OVER" "$@"; }
cleanup() {
  compose --profile '*' down -v >/dev/null 2>&1 || true
  rm -f "$KEY" "$OUT"/needles.txt
}
trap cleanup EXIT INT TERM

rm -rf "$KEY"
( umask 077; $HOST_PY -c "import secrets,sys; sys.stdout.write(secrets.token_hex(32))" > "$KEY" )
chmod 0400 "$KEY"
$HOST_PY -c "import json,sys,yaml; print(json.dumps(yaml.safe_load(open('tests/spike_browser_egress/fixtures/sessions.yaml'))))" > "$OUT/sessions.json"

say "== session-port run $TAG topology $TOPO"
compose --profile '*' build proxy browser controller >/dev/null 2>&1 || { say "fail:run:build"; exit 1; }
compose up -d proxy browser >/dev/null 2>&1 || { say "fail:run:compose-up"; exit 1; }
sleep 6
plog() { cat "$OUT/proxy/proxy.log" 2>/dev/null; }
ctl() { # $1 label, rest controller args
  local label=$1; shift
  compose run --rm --no-deps -T controller "$@" > "$OUT/$label.out" 2>"$OUT/$label.err" < "${CTL_STDIN:-/dev/null}"
  echo $? > "$OUT/$label.rc"
}
slice() { plog | tail -n +"$(( $1 + 1 ))"; }
# LISTEN sockets (state 0A) in a container's network namespace
listens() { compose exec -T "$1" sh -c "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null" | awk '$4 == "0A"' | wc -l | tr -d ' '; }
sess_socks() { compose exec -T proxy sh -c 'ls /run/forage/proxy-sock 2>/dev/null' | grep -c '^sess-'; }
mem() { docker stats --no-stream --format '{{.Name}}={{.MemUsage}}' $(compose ps -q proxy browser) | sed 's/ \/ .*//' | tr '\n' ' '; }
# resident memory of every process in the proxy container (PID 1 alone is the init shim)
rss() { compose exec -T proxy sh -c 'cat /proc/[0-9]*/status 2>/dev/null' | awk '/^VmRSS/ {s+=$2} END {print s}'; }
sample() { # $1 label
  if [ "$TOPO" = A ]; then
    say "measure $1 proxy_tcp_listeners=$(listens proxy) proxy_rss_kib=$(rss) mem: $(mem)"
  else
    say "measure $1 proxy_sess_sockets=$(sess_socks) browser_tcp_listeners=$(listens browser) proxy_rss_kib=$(rss) mem: $(mem)"
  fi
}

if compose exec -T browser sh -c 'test -e /run/forage/registry-sock || test -e /run/forage/registry.key'; then
  say "fail:registry-reachable-from-browser"
else
  say "ok:registry-absent-in-browser"
fi

for scenario in isolation same_host; do
  for mode in sessions sequential; do
    start=$(plog | wc -l)
    CTL_STDIN="$OUT/sessions.json" ctl "$mode-$scenario" "$mode" --scenario=$scenario
    slice "$start" > "$OUT/$mode-$scenario.proxy"
    say "== $mode $scenario (rc=$(cat "$OUT/$mode-$scenario.rc"))"
    grep -E '^(ok|fail):|^request ' "$OUT/$mode-$scenario.out" | tee -a "$SUMMARY"
    $HOST_PY -m spikes.browser_egress.session_check "$OUT/sessions.json" "$scenario" \
      "$OUT/$mode-$scenario.out" "$OUT/$mode-$scenario.proxy" --expect-challenge=0 | tee -a "$SUMMARY"
  done
done

say "== connection types: was the session identified?"
for kind in navigation subresource fetch websocket_first websocket_later redirect serviceworker; do
  start=$(plog | wc -l)
  ctl "conntype-$kind" conntype --type=$kind
  slice "$start" > "$OUT/conntype-$kind.proxy"
  $HOST_PY -m spikes.browser_egress.session_check conntype \
    "$OUT/conntype-$kind.out" "$OUT/conntype-$kind.proxy" | tee -a "$SUMMARY"
done
say "background: $(plog | grep -c 'refuse reason=background') refuse reason=background lines so far"

say "== lifecycle (revoke closes a tunnel and the listener; WebSocket first)"
start=$(plog | wc -l)
ctl port-lifecycle port-lifecycle
slice "$start" > "$OUT/port-lifecycle.proxy"
grep -E '^lifecycle' "$OUT/port-lifecycle.out" | tee -a "$SUMMARY"
say "lifecycle proxy lines: challenge=$(grep -c 'challenge$' "$OUT/port-lifecycle.proxy") session_closed=$(grep -c 'reason=session_closed' "$OUT/port-lifecycle.proxy") allow=$(grep -c ' allow ' "$OUT/port-lifecycle.proxy")"
if [ "$TOPO" = B ]; then say "lifecycle sess sockets left after revoke: $(sess_socks)"; fi

say "== cross-port and range sweep (a page in alpha addresses beta's port)"
start=$(plog | wc -l)
ctl crossport crossport
slice "$start" > "$OUT/crossport.proxy"
grep -E '^crossport' "$OUT/crossport.out" | tee -a "$SUMMARY"
$HOST_PY -m spikes.browser_egress.session_check crossport \
  "$OUT/crossport.out" "$OUT/crossport.proxy" | tee -a "$SUMMARY"

say "== listener count and memory"
sample "sessions=0"
for n in 10 64; do
  compose run --rm --no-deps -T controller scale --count=$n --hold-seconds=25 > "$OUT/scale-$n.out" 2>"$OUT/scale-$n.err" &
  SCALE=$!
  for _ in $(seq 200); do grep -q 'scale ready' "$OUT/scale-$n.out" 2>/dev/null && break; sleep 0.3; done
  grep -E '^scale ready' "$OUT/scale-$n.out" | tee -a "$SUMMARY"
  sleep 3
  sample "sessions=$n"
  wait $SCALE
  grep -E '^scale done' "$OUT/scale-$n.out" | tee -a "$SUMMARY"
  sleep 2
  sample "after-revoke-$n"
done
say "registry refusals (no_port etc.): $(plog | grep -c 'registry refuse')"
say "challenge lines in the whole run: $(plog | grep -c 'challenge$')"

say "== sentinel sweep (the registry key; kept artefacts)"
compose logs --no-color > "$OUT/compose.log" 2>&1
{ cat "$KEY"; echo; } > "$OUT/needles.txt"
mapfile -t FILES < <(find "$OUT" -type f ! -name needles.txt ! -name '*.summary.txt')
$HOST_PY -m spikes.browser_egress.session_check sweep "$OUT/needles.txt" "${FILES[@]}" | tee -a "$SUMMARY"
say "== done $TAG"
