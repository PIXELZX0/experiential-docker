#!/bin/sh
# Entrypoint for the experiential image.
#
#   serve [exp run options]   start the gateway (default) and publish it on 0.0.0.0:$EXP_PORT
#   exp ... / config ... etc. run any exp command (a bare exp subcommand gets "exp" prepended)
#   any other executable      run it as-is (e.g. sh)
set -eu

PORT="${EXP_PORT:-8000}"
INTERNAL_PORT="${EXP_INTERNAL_PORT:-18000}"

if [ "$#" -eq 0 ]; then
  set -- serve
fi

# Without a terminal the first-run wizard cannot open, and `exp run` would exit right away,
# making `docker compose up` / `restart: always` crash-loop. Instead, wait until the gateway
# passes `exp run --check`, so it can be configured with `docker exec` while the container runs.
wait_for_setup() {
  if [ -t 0 ] || [ "${EXP_WAIT_FOR_SETUP:-1}" != 1 ]; then
    return 0
  fi
  n=0
  # shellcheck disable=SC2086
  while ! out="$(exp run --check --non-interactive --port "$INTERNAL_PORT" ${EXP_RUN_ARGS:-} "$@" 2>&1 < /dev/null)"; do
    if [ $((n % 60)) -eq 0 ]; then
      printf '%s\n' "$out" | grep -v -e '█' -e '╚'
      cat >&2 <<'MSG'

[experiential-docker] The gateway is not set up yet; waiting (re-checking every 5s).
  Configure it inside this container, for example:
    docker compose exec experiential exp config gateway init --non-interactive --json
    (or: docker exec -it <container> exp config gateway ...)
  Or stop this container and run the interactive wizard once:
    docker compose run --rm --service-ports experiential
MSG
    fi
    n=$((n + 1))
    sleep 5
  done
  echo "[experiential-docker] Gateway configuration is ready; starting." >&2
}

case "$1" in
  serve)
    shift
    if [ "$PORT" = "$INTERNAL_PORT" ]; then
      echo "EXP_PORT and EXP_INTERNAL_PORT must differ" >&2
      exit 64
    fi
    wait_for_setup "$@"
    # The upstream gateway always binds loopback; forward the public port to it.
    socat "TCP-LISTEN:${PORT},fork,reuseaddr,bind=0.0.0.0" "TCP:127.0.0.1:${INTERNAL_PORT}" &
    # shellcheck disable=SC2086
    exec exp run --port "$INTERNAL_PORT" ${EXP_RUN_ARGS:-} "$@"
    ;;
  -*)
    # Options only, e.g. `docker run image --ghost` -> serve with those options.
    exec "$0" serve "$@"
    ;;
esac

if command -v "$1" > /dev/null 2>&1; then
  exec "$@"
fi
exec exp "$@"
