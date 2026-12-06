#!/usr/bin/env bash
#
# One-shot Kometa run against Jellyfin: a throwaway `kometa-jf-once` container
# with the same mounts, env file and network as the scheduled `kometa-jf`.
# Arguments pass straight through to Kometa, e.g.
#
#   ./jf-once.sh --run --run-libraries Movies --no-countdown
#
# Refuses to run while either run lock is held (a scheduled Plex or Jellyfin
# run is mid-flight) or while a kometa-jf-once container already exists.
set -euo pipefail

cd "$(dirname "$0")"
# shellcheck source-path=SCRIPTDIR source=.env.example
source ./.env

if [[ -z "${TZ:-}" ]]; then
  echo "FATAL: TZ is not set in .env" >&2
  exit 1
fi
if [[ -z "${CONFIG_DIR_JF:-}" ]]; then
  echo "FATAL: CONFIG_DIR_JF is not set in .env (kometa-jf is not enabled on this host)" >&2
  exit 1
fi

IMAGE="${IMAGE:-kometa-fork}"
JF_ENV_FILE="${JF_ENV_FILE:-$(pwd)/.env.jf}"
# shellcheck source-path=SCRIPTDIR source=jf-preflight.sh
source ./jf-preflight.sh
jf_preflight

# With no arguments Kometa starts its scheduler: a second, unnamed kometa-jf.
if [[ $# -eq 0 ]]; then
  echo "FATAL: pass Kometa arguments, e.g. ./jf-once.sh --run --run-libraries Movies --no-countdown" >&2
  exit 1
fi

for lock in "${CONFIG_DIR}/.kometa.run.lock" "${CONFIG_DIR_JF}/.kometa.run.lock"; do
  if [[ -e "$lock" ]] && ! flock -n -s "$lock" true; then
    echo "FATAL: Kometa is mid-run (${lock} is locked). Wait for it to finish." >&2
    exit 1
  fi
done

if [[ -n "$(docker ps -aq --filter name='^kometa-jf-once$')" ]]; then
  echo "FATAL: a kometa-jf-once container already exists (docker rm -f it if it is stale)" >&2
  exit 1
fi

exec docker run --rm \
  --name kometa-jf-once \
  --network "${NETWORK}" \
  -v "${CONFIG_DIR_JF}:/config:rw" \
  -v "${CONFIG_DIR}/members:/config/members:ro" \
  -v "${CONFIG_DIR}/movies/assets:/config/movies/assets:ro" \
  -e TZ="${TZ}" \
  --env-file "${JF_ENV_FILE}" \
  "${IMAGE}:local" "$@"
