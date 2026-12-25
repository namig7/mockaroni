#!/bin/sh
# Starts an image the way the README says and checks that it works:  test-image.sh IMAGE [VERSION COMMIT]
set -eu
image=$1 version=${2:-dev} commit=${3:-}
name=mockaroni-test-$$
trap 'docker rm -f -v "$name" >/dev/null 2>&1 || true; docker volume rm "$name" >/dev/null 2>&1 || true' EXIT
fail() { echo "FAILED: $1" >&2; docker logs "$name" >&2 || true; exit 1; }
wait_ready() {
  for _ in $(seq 30); do curl -fs http://127.0.0.1:9100/health >/dev/null && return; sleep 1; done
  fail 'the control page does not answer'
}

docker run -d --name "$name" -p 127.0.0.1:9100-9130:9100-9130 -v "$name:/data" "$image" >/dev/null
wait_ready
own=$(curl -fs http://127.0.0.1:9100/version)
echo "$own" | grep -qF "\"version\": \"$version\"" || fail "/version says $own"
[ -z "$commit" ] || echo "$own" | grep -qF "$commit" || fail "/version names another commit: $own"
curl -fs http://127.0.0.1:9101/version | grep -q '"version"' || fail 'a fake deployment does not answer'
[ "$(docker exec "$name" id -u)" != 0 ] || fail 'it runs as root'

docker exec "$name" python mockaroni.py set shop-web/prod --version 9.9.9
docker stop "$name" >/dev/null
[ "$(docker inspect -f '{{.State.ExitCode}}' "$name")" = 0 ] || fail 'it does not stop cleanly'
docker start "$name" >/dev/null
wait_ready
curl -fs http://127.0.0.1:9101/version | grep -q '9.9.9' || fail 'a change does not survive a restart'
echo "OK: $image ($own)"
