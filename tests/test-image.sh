#!/bin/bash
# Boots a BUILT image for real, both editions, and checks what a customer depends on. Needs the
# network: the supervisor downloads the servers from terraria.org and GitHub. CI runs this BEFORE it
# publishes.
#
#   ./tests/test-image.sh [image]        default terraria-server-flux:local
set -euo pipefail
cd "$(dirname "$0")/.." || exit 1

image="${1:-terraria-server-flux:local}"
name="flux-terraria-test-$$"
data="${name}-data"
plugins="${name}-plugins"

cleanup() {
  docker rm -f "${name}" >/dev/null 2>&1 || true
  docker volume rm "${data}" "${plugins}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  docker logs "${name}" 2>&1 | grep -v '%' | tail -40 >&2 || true
  exit 1
}

# start <world> <extra docker args...>
start() {
  local world="$1"
  shift
  docker rm -f "${name}" >/dev/null 2>&1 || true
  docker run -d --name "${name}" -v "${data}:/tshock" -v "${plugins}:/plugins" \
    -e "WORLD_FILENAME=${world}" -e WORLD_SIZE=Small "$@" "${image}" >/dev/null
}

in_server() { docker exec "${name}" "$@"; }

wait_state() {
  for _ in $(seq 1 200); do
    if in_server flux-terraria status 2>/dev/null | grep "\"state\": \"$1\"" >/dev/null; then return 0; fi
    sleep 3
  done
  fail "the server never reached the state $1"
}

# hello <protocol> -> accepted | password | refused
hello() {
  docker exec -i "${name}" python3 - 127.0.0.1 7777 "$1" <tests/handshake.py
}

echo "== vanilla: a new world"
start Vanilla.wld
wait_state running
[ "$(hello 329)" = accepted ] || fail "vanilla refused the current protocol"
# Bare TCP probes, as FluxOS port checks send them: 1.4.5.8 died on the second.
for _ in 1 2 3 4 5; do
  in_server python3 -c 'import socket; socket.create_connection(("127.0.0.1", 7777), 5).close()'
done
[ "$(hello 329)" = accepted ] || fail "vanilla did not survive port probes"
in_server python3 -c 'import urllib.request as u; print(u.urlopen("http://127.0.0.1:7878/v2/server/status?players=true").read().decode())' \
  | grep '"playercount": 0' >/dev/null || fail "no status API in vanilla"

echo "== vanilla: the password in config.json is applied by a restart"
in_server python3 -c 'import json; p="/tshock/config.json"; d=json.load(open(p)); d["Settings"]["ServerPassword"]="sekret"; json.dump(d, open(p, "w"), indent=2)'
in_server flux-terraria restart >/dev/null
sleep 5
wait_state running
[ "$(hello 329)" = password ] || fail "vanilla came up without the password"

echo "== vanilla: stop saves the world"
in_server flux-terraria command 'say bye' >/dev/null
docker stop -t 60 "${name}" >/dev/null
docker logs "${name}" 2>&1 | grep 'Saving before exit' >/dev/null || fail "the world was not saved on stop"

echo "== tshock: refuses the world vanilla saved"
start Vanilla.wld -e TERRARIA_EDITION=tshock
wait_state blocked

echo "== tshock: a new world, the same password"
start Shock.wld -e TERRARIA_EDITION=tshock
wait_state running
[ "$(hello 329)" != password ] || echo "note: TShock now speaks 1.4.6"
in_server flux-terraria command /playing | grep -i 'players' >/dev/null || fail "the TShock console did not answer"
docker stop -t 60 "${name}" >/dev/null
docker logs "${name}" 2>&1 | grep 'Saving before exit' >/dev/null || fail "TShock did not save on stop"

echo "== tshock -> vanilla: the world is backed up and the password kept"
start Shock.wld
wait_state running
[ "$(hello 329)" = password ] || fail "the password was lost between editions"
in_server sh -c 'ls /tshock/backups/flux-*-before-vanilla-*-Shock.wld' >/dev/null || fail "no backup before the upgrade"

echo "image tests passed"
