#!/usr/bin/env bash
# One run of spec 2 US-002 (per-session proxy credentials) for one topology:
#   spikes/browser_egress/run_sessions.sh A|B [tag]
# from the repo root. Prints tokens and counts only (never a credential, a key or
# page text); raw artefacts stay in out/<tag>-<topo>/. Order: key and fixture;
# bring up proxy + browser with the sessions override; the registration path is
# absent in the browser; both scenarios (concurrent, sequential); each connection
# type; lifecycle (no/unknown/revoked credential, revoke closing a tunnel,
# WebSocket first); the crash path; the leak check; the sentinel sweep. The key
# and the sink of secrets are deleted on exit, however it ends.
set -uo pipefail

SPIKE=spikes/browser_egress
case "${1:-}" in
  A) PROJECT=forage-spike FILE=$SPIKE/compose.yml OVER=$SPIKE/compose.sessions.yml
     BROWSER_ARGS="--cdp-pipe" ;;
  B) PROJECT=forage-spike-none FILE=$SPIKE/compose.none.yml OVER=$SPIKE/compose.sessions.none.yml
     BROWSER_ARGS="--cdp-pipe --background-relay" ;;
  *) echo "usage: $0 A|B [tag]" >&2; exit 2 ;;
esac
TOPO=$1
TAG=${2:-sessions-$(date +%Y%m%d%H%M%S)}-$TOPO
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
export FORAGE_SPIKE_DOCKER_VERSION
FORAGE_SPIKE_DOCKER_VERSION=$(docker version --format '{{.Server.Version}}')
compose() { docker compose -p "$PROJECT" -f "$FILE" -f "$OVER" "$@"; }
cleanup() {
  compose --profile '*' down -v >/dev/null 2>&1 || true
  rm -f "$KEY" "$OUT"/controller/secrets.sink "$OUT"/needles.txt "$OUT"/sessions.json.tmp
}
trap cleanup EXIT INT TERM

# the per-run registry key: mode 0400, mounted read-only into controller + proxy
rm -rf "$KEY"
( umask 077; $HOST_PY -c "import secrets,sys; sys.stdout.write(secrets.token_hex(32))" > "$KEY" )
chmod 0400 "$KEY"
$HOST_PY -c "import json,sys,yaml; print(json.dumps(yaml.safe_load(open('tests/spike_browser_egress/fixtures/sessions.yaml'))))" > "$OUT/sessions.json"

say "== sessions run $TAG topology $TOPO"
compose --profile '*' build proxy browser controller >/dev/null 2>&1 || { say "fail:run:build"; exit 1; }
compose up -d proxy browser >/dev/null 2>&1 || { say "fail:run:compose-up"; exit 1; }
sleep 6
plog() { cat "$OUT/proxy/proxy.log" 2>/dev/null; }
ctl() { # $1 label, rest controller args; stdout to $OUT/<label>.out
  local label=$1; shift
  compose run --rm --no-deps -T controller "$@" > "$OUT/$label.out" 2>"$OUT/$label.err" < "${CTL_STDIN:-/dev/null}"
  echo $? > "$OUT/$label.rc"
}
slice() { # $1 from-line -> proxy log lines after it
  plog | tail -n +"$(( $1 + 1 ))"
}

if compose exec -T browser sh -c 'test -e /run/forage/registry-sock || test -e /run/forage/registry.key'; then
  say "fail:registry-reachable-from-browser"
else
  say "ok:registry-absent-in-browser"
fi
say "launch-level proxy: $(compose exec -T browser printenv FORAGE_SPIKE_PROXY | tr -d '\r')"

for scenario in isolation same_host; do
  for mode in sessions sequential; do
    start=$(plog | wc -l)
    CTL_STDIN="$OUT/sessions.json" ctl "$mode-$scenario" "$mode" --scenario=$scenario
    slice "$start" > "$OUT/$mode-$scenario.proxy"
    say "== $mode $scenario (rc=$(cat "$OUT/$mode-$scenario.rc"))"
    grep -E '^(ok|fail):|^request ' "$OUT/$mode-$scenario.out" | tee -a "$SUMMARY"
    $HOST_PY -m spikes.browser_egress.session_check "$OUT/sessions.json" "$scenario" \
      "$OUT/$mode-$scenario.out" "$OUT/$mode-$scenario.proxy" | tee -a "$SUMMARY"
  done
done

say "== connection types: was the credential carried?"
for kind in navigation subresource fetch websocket_first websocket_later redirect serviceworker; do
  start=$(plog | wc -l)
  ctl "conntype-$kind" conntype --type=$kind
  slice "$start" > "$OUT/conntype-$kind.proxy"
  $HOST_PY -m spikes.browser_egress.session_check conntype \
    "$OUT/conntype-$kind.out" "$OUT/conntype-$kind.proxy" | tee -a "$SUMMARY"
done
say "background: $(plog | grep -c 'refuse reason=background') refuse reason=background lines in the whole run"

say "== lifecycle (no / unknown / revoked credential; revoke closes a tunnel; WebSocket first)"
start=$(plog | wc -l)
ctl lifecycle lifecycle
slice "$start" > "$OUT/lifecycle.proxy"
grep -E '^lifecycle' "$OUT/lifecycle.out" | tee -a "$SUMMARY"
say "lifecycle proxy lines: challenge=$(grep -c '^.*challenge$' "$OUT/lifecycle.proxy") no_session=$(grep -c 'reason=no_session' "$OUT/lifecycle.proxy") session_closed=$(grep -c 'reason=session_closed' "$OUT/lifecycle.proxy")"

say "== leak (can a page observe its own credential?)"
ctl leak leak
grep -E '^leak' "$OUT/leak.out" | tee -a "$SUMMARY"

say "== crash (renderer killed mid-render; the session is revoked)"
start=$(plog | wc -l)
compose run --rm --no-deps -T controller crash > "$OUT/crash.out" 2>"$OUT/crash.err" &
CRASH=$!
for _ in $(seq 100); do grep -q 'crash ready' "$OUT/crash.out" 2>/dev/null && break; sleep 0.3; done
sleep 1
compose exec -T browser sh -c "pkill -f 'type=rendere[r]'" >/dev/null 2>&1
wait $CRASH
grep -E '^(crash|ok|fail)' "$OUT/crash.out" | tee -a "$SUMMARY"
say "crash proxy revoke lines: $(slice "$start" | grep -c 'registry ok op=revoke')"

say "== sentinel sweep (every secret, its Basic form and the key; kept artefacts)"
compose logs --no-color > "$OUT/compose.log" 2>&1
{ cat "$OUT/controller/secrets.sink" 2>/dev/null; cat "$KEY"; echo; } > "$OUT/needles.txt"
say "needles: $(wc -w < "$OUT/needles.txt")"
mapfile -t FILES < <(find "$OUT" -type f ! -name needles.txt ! -name secrets.sink ! -name '*.summary.txt')
$HOST_PY -m spikes.browser_egress.session_check sweep "$OUT/needles.txt" "${FILES[@]}" | tee -a "$SUMMARY"
say "== done $TAG"
