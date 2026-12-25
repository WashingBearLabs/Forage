#!/usr/bin/env bash
# The thelab run (US-010): both topologies, with before/after host snapshots.
# Run ON thelab, from ~/forage-spike (a copy of the repo subset; see README):
#   nohup spikes/browser_egress/thelab_run.sh <tag> > thelab-<tag>.log 2>&1 &
# It never touches anything outside the `forage-spike*` compose projects, the
# images this run created, and ~/forage-spike/spikes/browser_egress/out. It
# changes no sysctl, iptables rule, daemon setting or file outside the
# directory. Owner approval is required in the session before starting it.
#
# One-line abort, any time:  docker compose -p forage-spike down -v
# (and: docker compose -p forage-spike-none --profile '*' down -v)
#
# Prints tokens, counts, versions and snapshot verdicts only. The EXIT trap
# tears both projects down and removes the raw artefacts (observer capture,
# NetLog, proxy log); the summaries stay for copying out. Each topology runs
# under `timeout 30m`.
set -uo pipefail

SPIKE=spikes/browser_egress
TAG=${1:?usage: $0 <tag>}
OUT=$SPIKE/out
SNAP=$OUT/snapshots-$TAG
REPORT=$OUT/$TAG.thelab-report.txt
mkdir -p "$SNAP"
: > "$REPORT"
say() { printf '%s\n' "$*" | tee -a "$REPORT"; }

# Subnets this spike uses (compose.yml, compose.none.yml).
SPIKE_SUBNETS="172.30.10.0/24 172.30.20.0/24 172.30.30.0/24 172.30.40.0/24 172.30.31.0/24"

teardown() {
  docker compose -p forage-spike -f $SPIKE/compose.yml --profile '*' down -v >/dev/null 2>&1 || true
  docker compose -p forage-spike-none -f $SPIKE/compose.none.yml --profile '*' down -v >/dev/null 2>&1 || true
}

scrub_raw() { # raw artefacts only; summaries and the report stay
  rm -rf "$OUT"/"$TAG"-[AB]-*/ 2>/dev/null
  # Files a container created under a uid we are not may survive: remove them
  # through an image this run built (still present at this point), as root.
  if ls -d "$OUT"/"$TAG"-[AB]-*/ >/dev/null 2>&1; then
    docker run --rm --user 0 --entrypoint sh -v "$PWD/$OUT:/o" forage-spike-proxy \
      -c "rm -rf /o/$TAG-[AB]-*" >/dev/null 2>&1 || true
  fi
}

# BuildKit (owner ruling 2026-12-24): build with a dedicated builder and remove
# it whole, which removes its cache; the shared cache is never pruned.
BUILDER=forage-spike
remove_builder() {
  docker buildx rm "$BUILDER" >/dev/null 2>&1 || true
}

cleanup() {
  trap - EXIT INT TERM
  teardown
  scrub_raw
  remove_builder
  # Remove only images that did not exist before this run, and spike networks/volumes.
  if [ -f "$SNAP/images-ids.before" ]; then
    docker image ls -aq --no-trunc | sort -u > "$SNAP/images-ids.now"
    for id in $(comm -13 "$SNAP/images-ids.before" "$SNAP/images-ids.now"); do
      docker image rm "$id" >/dev/null 2>&1 || true
    done
  fi
  for n in $(docker network ls --format '{{.Name}}' | grep '^forage-spike' || true); do
    docker network rm "$n" >/dev/null 2>&1 || true
  done
  for v in $(docker volume ls -q | grep '^forage-spike' || true); do
    docker volume rm "$v" >/dev/null 2>&1 || true
  done
}
trap cleanup EXIT INT TERM

snapshot() { # $1 = before|after
  # Stable columns only (no uptime/age), so a difference means a real change.
  docker ps -a --no-trunc --format '{{.ID}} {{.Names}} {{.Image}} {{.State}}' | sort > "$SNAP/ps.$1"
  docker network ls --no-trunc --format '{{.ID}} {{.Name}} {{.Driver}} {{.Scope}}' | sort > "$SNAP/network.$1"
  docker image ls -a --no-trunc --format '{{.ID}} {{.Repository}} {{.Tag}}' | sort > "$SNAP/image.$1"
  docker volume ls --format '{{.Driver}} {{.Name}}' | sort > "$SNAP/volume.$1"
  docker image ls -aq --no-trunc | sort -u > "$SNAP/images-ids.$1"
  local h
  if h=$(iptables-save 2>/dev/null) && [ -n "$h" ]; then
    printf '%s\n' "$h" | sha256sum | cut -d' ' -f1 > "$SNAP/iptables.$1"
  else
    echo "not-readable" > "$SNAP/iptables.$1"
  fi
}

compare() {
  local ok=1 s
  for s in ps network image volume; do
    if diff -q "$SNAP/$s.before" "$SNAP/$s.after" >/dev/null; then
      say "snapshot $s: match"
    else
      say "snapshot $s: DIFFERS"
      ok=0
    fi
  done
  if [ "$(cat "$SNAP/iptables.before")" = "not-readable" ] || [ "$(cat "$SNAP/iptables.after")" = "not-readable" ]; then
    say "snapshot iptables: not compared"
  elif diff -q "$SNAP/iptables.before" "$SNAP/iptables.after" >/dev/null; then
    say "snapshot iptables: match"
  else
    say "snapshot iptables: DIFFERS"
    ok=0
  fi
  [ "$ok" = 1 ]
}

preflight() {
  command -v docker >/dev/null || { say "fail:preflight:no-docker"; return 1; }
  docker compose version >/dev/null 2>&1 || { say "fail:preflight:no-compose"; return 1; }
  command -v python3 >/dev/null || { say "fail:preflight:no-python3"; return 1; }
  # Choose subnets that do not collide: none of ours may overlap any existing network.
  local existing
  existing=$(docker network ls -q | xargs -r docker network inspect \
    --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | tr ' ' '\n' | grep . || true)
  SPIKE_NETS="$SPIKE_SUBNETS" EXISTING="$existing" python3 - <<'PY' || { say "fail:preflight:subnet-collision"; return 1; }
import ipaddress, os, sys
ours = [ipaddress.ip_network(s) for s in os.environ["SPIKE_NETS"].split()]
theirs = []
for s in os.environ["EXISTING"].split():
    try:
        theirs.append(ipaddress.ip_network(s, strict=False))
    except ValueError:
        pass
bad = [str(o) for o in ours for t in theirs if o.version == t.version and o.overlaps(t)]
sys.exit(1 if bad else 0)
PY
  say "preflight: ok (no subnet collision; docker, compose, python3 present)"
}

say "== thelab run $TAG"
preflight || exit 1

say "== host facts"
say "engine=$(docker version --format '{{.Server.Version}}')"
say "kernel=$(uname -r)"
say "arch=$(uname -m)"
say "userns.apparmor_restrict_unprivileged_userns=$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo absent)"
say "userns.unprivileged_userns_clone=$(sysctl -n kernel.unprivileged_userns_clone 2>/dev/null || echo absent)"
say "userns.max_user_namespaces=$(sysctl -n user.max_user_namespaces 2>/dev/null || echo unreadable)"
say "docker.userns_remap=$(docker info --format '{{.SecurityOptions}}' 2>/dev/null | grep -o 'userns' | head -1 || true)"
say "host listener ports (numbers only): $(ss -ltnH 2>/dev/null | awk '{n=split($4,a,":"); print a[n]}' | sort -nu | tr '\n' ',' | sed 's/,$//')"

say "== snapshots before"
snapshot before
say "iptables before: $( [ "$(cat "$SNAP/iptables.before")" = not-readable ] && echo not-readable || echo hashed )"

say "build cache before: $(docker system df --format '{{.Type}}={{.Size}}' 2>/dev/null | grep -i 'build' | head -1)"
if docker buildx create --name "$BUILDER" --driver docker-container >/dev/null 2>&1 \
  && docker buildx inspect --bootstrap "$BUILDER" >/dev/null 2>&1; then
  export BUILDX_BUILDER=$BUILDER
  say "builder: dedicated ($BUILDER, docker-container driver)"
else
  remove_builder
  say "builder: default (dedicated builder not workable); shared cache left alone"
fi

export FORAGE_SPIKE_HOST_PY="env PYTHONPATH=. python3"
rc=0
for T in A B; do
  say "== topology $T (timeout 30m)"
  timeout 30m $SPIKE/run_full.sh "$T" "$TAG" > "$OUT/$TAG-$T.stdout" 2>&1
  r=$?
  say "run_full $T exit=$r"
  [ "$r" = 0 ] || rc=1
done

teardown
if [ -n "${BUILDX_BUILDER:-}" ]; then
  say "dedicated builder cache used: $(docker buildx du --builder "$BUILDER" 2>/dev/null | tail -1 | tr -s ' ')"
fi
say "== snapshots after (spike artefacts removed first)"
# Remove run artefacts, then snapshot: the comparison is of the host after cleanup.
scrub_raw
remove_builder
if [ -f "$SNAP/images-ids.before" ]; then
  docker image ls -aq --no-trunc | sort -u > "$SNAP/images-ids.now"
  for id in $(comm -13 "$SNAP/images-ids.before" "$SNAP/images-ids.now"); do
    docker image rm "$id" >/dev/null 2>&1 || true
  done
fi
for n in $(docker network ls --format '{{.Name}}' | grep '^forage-spike' || true); do docker network rm "$n" >/dev/null 2>&1 || true; done
for v in $(docker volume ls -q | grep '^forage-spike' || true); do docker volume rm "$v" >/dev/null 2>&1 || true; done
snapshot after
compare || rc=1
say "build cache after: $(docker system df --format '{{.Type}}={{.Size}}' 2>/dev/null | grep -i 'build' | head -1)"
say "== done rc=$rc  (summaries: $OUT/$TAG-A.summary.txt, $OUT/$TAG-B.summary.txt; report: $REPORT)"
exit $rc
