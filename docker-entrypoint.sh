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

case "$1" in
  serve)
    shift
    if [ "$PORT" = "$INTERNAL_PORT" ]; then
      echo "EXP_PORT and EXP_INTERNAL_PORT must differ" >&2
      exit 64
    fi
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
