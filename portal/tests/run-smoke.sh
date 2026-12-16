#!/bin/sh
# Smoke-test a portal image against a gateway image and a mock provider.
#   portal/tests/run-smoke.sh <portal-image> <gateway-image>
set -eu

PORTAL_IMAGE="$1"
GATEWAY_IMAGE="$2"
TESTS="$(cd "$(dirname "$0")" && pwd)"
P="portal-smoke-$$"

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    for c in gateway portal mock; do
      echo "----- $c logs" >&2
      docker logs "$P-$c" 2>&1 | tail -n 80 >&2 || true
    done
  fi
  docker rm -f "$P-gateway" "$P-portal" "$P-mock" > /dev/null 2>&1 || true
  docker volume rm "$P" > /dev/null 2>&1 || true
  docker network rm "$P" > /dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT

docker network create "$P" > /dev/null
docker volume create "$P" > /dev/null

docker run --rm -v "$TESTS:/opt/portal/tests:ro" "$PORTAL_IMAGE" python tests/test_payments.py

docker run -d --name "$P-mock" --network "$P" --network-alias mock \
  -v "$TESTS:/opt/portal/tests:ro" "$PORTAL_IMAGE" python tests/mock_provider.py > /dev/null
docker run -d --name "$P-gateway" --network "$P" --network-alias experiential \
  -v "$P:/data" -e MOCK_API_KEY=sk-mock "$GATEWAY_IMAGE" > /dev/null
docker run -d --name "$P-portal" --network "$P" --network-alias portal \
  -v "$P:/data" -e PORTAL_SYNC_SECONDS=3 "$PORTAL_IMAGE" > /dev/null

docker run --rm --network "$P" -v "$TESTS:/opt/portal/tests:ro" "$PORTAL_IMAGE" python tests/smoke.py

for i in $(seq 1 30); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$P-portal")" = healthy ] && break
  sleep 2
done
docker inspect -f '{{.State.Health.Status}}' "$P-portal" | grep -qx healthy
echo "portal container healthy"
