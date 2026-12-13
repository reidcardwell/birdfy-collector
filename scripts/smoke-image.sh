#!/usr/bin/env bash
# Build the image for this machine, run it with no network, and check it answers.
set -u
cd "$(dirname "$0")/.."

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "smoke-image: Docker is missing or not running; install Docker and start it." >&2
  exit 1
fi

tag="birdfy-collector-smoke:$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
name="birdfy-smoke-${tag##*:}"
cleanup() {
  docker rm -f "$name" >/dev/null 2>&1
  docker rmi -f "$tag" >/dev/null 2>&1
}
trap cleanup EXIT
trap 'exit 130' INT TERM

fail() { echo "smoke-image: FAIL: $1" >&2; docker logs "$name" 2>&1 | tail -n 20 >&2; exit 1; }

docker build -q -t "$tag" . >/dev/null || { echo "smoke-image: FAIL: build failed" >&2; exit 1; }

docker run -d --name "$name" --network none \
  -e BIRDFY_COLLECTOR_BIRDFY_EMAIL=smoke@example.invalid \
  -e BIRDFY_COLLECTOR_BIRDFY_PASSWORD=smoke-not-a-real-password \
  -e BIRDFY_COLLECTOR_PAGE_ACCESS=password \
  -e BIRDFY_COLLECTOR_PAGE_PASSWORD=smoke-page-password \
  "$tag" >/dev/null || fail "container did not start"

probe='import sys,urllib.request
r=urllib.request.urlopen("http://127.0.0.1:8099/login",timeout=3)
sys.exit(0 if r.status==200 else 1)'

for _ in $(seq 1 60); do
  [ "$(docker inspect -f '{{.State.Running}}' "$name")" = true ] || fail "container stopped"
  if docker exec "$name" python -c "$probe" >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
[ "${ok:-0}" = 1 ] || fail "login page did not answer within 60 s"

docker exec "$name" birdfy-collector check-config >/dev/null || fail "check-config failed"
echo "smoke-image: OK"
