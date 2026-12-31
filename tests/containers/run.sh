#!/bin/bash
# Test this checkout against the real apps, in throwaway containers.
#
#   tests/containers/run.sh                  everything (about 10 minutes)
#   tests/containers/run.sh clients sonarr   only these: clients sonarr radarr prowlarr upgrade
#
# Needs Docker. Everything it starts is named inspectarr-ct-*, sits on its own
# network without internet, and is removed at the end. Images you already have
# are used as they are and never updated, so tags your own containers use
# don't move; missing ones are pulled.
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd); ROOT=$(cd "$HERE/../.." && pwd)
P=inspectarr-ct; NET=$P-net; IMG=$P-image; LSIO=lscr.io/linuxserver
W=$(mktemp -d /tmp/$P.XXXXXX); chmod 777 "$W"; FAILED=()
PARTS=("$@"); [ $# -eq 0 ] && PARTS=(clients sonarr radarr prowlarr upgrade)

clean() {
  docker ps -aq --filter "name=^$P-" | xargs -r docker rm -fv >/dev/null 2>&1
  docker network rm $NET >/dev/null 2>&1
}
finish() {
  clean
  # Files the containers wrote belong to other users: remove them the same way.
  docker run --rm --user 0 -v "$W:/w" --entrypoint sh $IMG -c 'rm -rf /w/* /w/.[!.]*' >/dev/null 2>&1
  rm -rf "$W"; docker rmi $IMG >/dev/null 2>&1
}
trap finish EXIT
have() { docker image inspect "$1" >/dev/null 2>&1 || { echo "pulling $1"; docker pull -q "$1" >/dev/null; }; }
start() {  # name image [docker options]
  local name=$1 image=$2; shift 2
  have "$image" || return 1
  docker run -d --name "$P-$name" --network $NET --memory 800m -e PUID=1000 -e PGID=1000 "$@" "$image" >/dev/null
}
check() {  # title, then arguments for checks.py
  local title=$1; shift
  echo; echo "=== $title"
  timeout 300 docker run --rm --network $NET -e KEY="${KEY:-}" -e PW="${PW:-}" -v "$W:/w" -v "$HERE:/checks:ro" \
    -e PYTHONPATH=/app --entrypoint python $IMG /checks/checks.py "$@" || FAILED+=("$title")
}
arr_key() {
  local i; KEY=
  for i in $(seq 90); do
    KEY=$(docker exec "$P-$1" sed -n 's:.*<ApiKey>\(.*\)</ApiKey>.*:\1:p' /config/config.xml 2>/dev/null); [ -n "$KEY" ] && return; sleep 1
  done
}
qbit_password() {
  local i; PW=
  for i in $(seq 60); do
    PW=$(docker logs $P-qbit 2>&1 | sed -n 's/.*for this session: *//p' | tr -d '\r'); [ -n "$PW" ] && { sleep 3; return; }; sleep 1
  done
}

clients() {
  local v
  for v in version-3.00-r8 4.0.6 latest; do
    start transmission $LSIO/transmission:$v -e USER=u -e PASS=p; check "Transmission $v" client transmission; docker rm -fv $P-transmission >/dev/null
  done
  start deluge $LSIO/deluge:latest; check "Deluge" client deluge; docker rm -fv $P-deluge >/dev/null
  for v in 5.0.4 latest; do
    start qbit $LSIO/qbittorrent:$v; qbit_password; check "qBittorrent $v" client qbittorrent; docker rm -fv $P-qbit >/dev/null
  done
}

sonarr() {
  start sonarr $LSIO/sonarr:latest; start qbit $LSIO/qbittorrent:latest; arr_key sonarr; qbit_password
  check "Sonarr: start" sonarr up || return
  # Two grabs in its history, written while it is stopped: with no internet it can't grab.
  docker stop -t 10 $P-sonarr >/dev/null; mkdir -p "$W/c"
  local f; for f in sonarr.db sonarr.db-wal sonarr.db-shm; do docker cp "$P-sonarr:/config/$f" "$W/c/" >/dev/null 2>&1; done
  docker run --rm --user 0 -v "$W:/w" -v "$HERE:/checks:ro" --entrypoint sh $IMG -c 'python /checks/checks.py sonarr seed && chown 1000:1000 /w/c/sonarr.db'
  docker cp -a "$W/c/sonarr.db" $P-sonarr:/config/sonarr.db >/dev/null; docker start $P-sonarr >/dev/null
  check "Sonarr: a bad grab is removed and blocked" sonarr remove
  docker stop -t 10 $P-sonarr >/dev/null
  check "Sonarr down: removed now" sonarr down
  docker start $P-sonarr >/dev/null
  check "Sonarr back: blocked after all" sonarr back
  docker rm -fv $P-sonarr $P-qbit >/dev/null
}

radarr()   { start radarr $LSIO/radarr:latest; arr_key radarr; check "Radarr" radarr; docker rm -fv $P-radarr >/dev/null; }
prowlarr() {
  local t=develop; docker image inspect $LSIO/prowlarr:develop >/dev/null 2>&1 || t=latest
  start prowlarr $LSIO/prowlarr:$t; arr_key prowlarr; check "Prowlarr" prowlarr; docker rm -fv $P-prowlarr >/dev/null
}

upgrade() {
  local v D
  for v in 2.0.0 2.2.0 3.0.3 3.1.0; do
    D="$W/up-$v"; mkdir -p "$D/data"; cp "$HERE/old-config.yaml" "$D/config.yaml"; chmod -R a+rwX "$D"
    app() { start app "$1" -v "$D/data:/app/data" -v "$D/config.yaml:/app/config.yaml" -v "$HERE:/checks:ro"; sleep 8; }
    echo; echo "=== Upgrade from $v"
    app ghcr.io/o51r15/inspectarr:$v && docker exec -e PYTHONPATH=/app $P-app python /checks/checks.py upgrade before || FAILED+=("Upgrade from $v (old version)")
    docker rm -fv $P-app >/dev/null
    app $IMG && docker exec -e PYTHONPATH=/app $P-app python /checks/checks.py upgrade after || FAILED+=("Upgrade from $v")
    docker logs $P-app 2>&1 | grep -A8 Traceback && FAILED+=("Upgrade from $v: error in the log")
    docker rm -fv $P-app >/dev/null
  done
}

clean; docker network create --internal $NET >/dev/null || exit 1
echo "building this checkout"; docker build -q -t $IMG "$ROOT" >/dev/null || exit 1
for part in "${PARTS[@]}"; do
  case $part in clients|sonarr|radarr|prowlarr|upgrade) $part;; *) echo "unknown part: $part"; exit 2;; esac
done
echo
if [ ${#FAILED[@]} -gt 0 ]; then printf 'FAILED: %s\n' "${FAILED[@]}"; exit 1; fi
echo "ALL PASSED: ${PARTS[*]}"
