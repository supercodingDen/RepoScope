#!/usr/bin/env bash
# Probe access as the image user without reading or displaying secret values.
set -euo pipefail
compose=(docker compose -f compose.production.yaml)
set --
if [[ "${PROVIDER_MODE:-mock}" == openai ]]; then
  compose+=(-f compose.production.live.yaml)
  set -- openai_api_key
fi
probe() {
  local role="$1"
  shift
  "${compose[@]}" run --rm --no-deps -T --entrypoint /bin/sh "$role" -ec '
    test "$(id -u)" != 0
    for name in "$@"; do
      file="/run/secrets/$name"
      if ! test -f "$file" || ! test -r "$file" || ! test -s "$file" || test -w "$file"; then
        echo "Missing, empty, unreadable or writable secret mount for $0" >&2
        exit 1
      fi
    done
    for file in /run/secrets/*; do
      case " $* " in
        *" ${file##*/} "*) ;;
        *) echo "Unexpected secret mount for $0" >&2; exit 1 ;;
      esac
    done
  ' "$role" "$@"
}
probe postgres postgres_password
probe migrate postgres_password app_database_password
probe api app_database_password api_token "$@"
probe indexer app_database_password "$@"
probe agent app_database_password "$@"
