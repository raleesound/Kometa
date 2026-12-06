#!/usr/bin/env bash
#
# Deploy our Kometa fork to this host. Runs ON 10.3.16.4 from a git checkout
# of this deploy/ tree (raleesound/Kometa, deploy branch) — see README.md.
#
# What this does, in order:
#   1. Fetch our fork (raleesound/Kometa) at the pinned ref in KOMETA_REF.
#   2. Build the base image (deps, from the fork's own requirements.txt) and
#      the app image (our source) using upstream's OWN two Dockerfiles,
#      unmodified — so the merge bot never has to reconcile a custom one.
#   3. Sync curated collection YAML from collections/ into the live config dir.
#   4. Recreate the container with the same runtime shape it has today.
#
# It does NOT touch:
#   - config.yml            — host-owned, Kometa writes to it (Trakt OAuth
#                             refresh, default backfill). See ../README.md.
#   - config.cache, logs/, anidb_cache/, UUID, *_report.yml — runtime state.
#   - movies/assets/        — 285MB of poster binaries, host-local by design.
#
set -euo pipefail

cd "$(dirname "$0")"
# shellcheck source-path=SCRIPTDIR source=.env.example
source ./.env

# TZ is load-bearing: without it the container runs UTC and KOMETA_TIMES is
# interpreted in UTC, which is how a run landed inside Plex's butler window
# (ButlerStartHour=3/EndHour=7) and deadlocked Plex on 2026-09-03.
if [[ -z "${TZ:-}" ]]; then
  echo "FATAL: TZ is not set in .env - refusing to recreate the container in UTC" >&2
  exit 1
fi

SRC_DIR="${SRC_DIR:-/home/rob/kometa-src}"
FORK_URL="${FORK_URL:-https://github.com/raleesound/Kometa.git}"
REF="$(tr -d '[:space:]' < KOMETA_REF)"
IMAGE="${IMAGE:-kometa-fork}"
# BRANCH_NAME is baked into the image as an env var that Kometa only uses to
# label its version/update check (kometa.py env_branch). It does NOT choose
# what gets built — KOMETA_REF does. Defaults to the channel the fork tracks.
BRANCH_NAME="${BRANCH_NAME:-nightly}"

if [[ -z "$REF" ]]; then
  echo "FATAL: KOMETA_REF is empty" >&2
  exit 1
fi

# Every Kometa run (scheduled sweep or the trigger's item-scoped run) holds an
# exclusive flock on this file while it runs. Recreating a container mid-run
# kills that run, so refuse unless FORCE=1. Checked before the (slow) build and
# again right before the recreate, since a scheduled run can start in between.
RUN_LOCK="${CONFIG_DIR}/.kometa.run.lock"
require_idle() {
  local lock="$1"
  if [[ -e "$lock" ]] && ! flock -n -s "$lock" true; then
    if [[ "${FORCE:-0}" == "1" ]]; then
      echo "    FORCE=1 -- Kometa is mid-run; recreating anyway"
    else
      echo "FATAL: Kometa is mid-run (${lock} is locked). Recreating now would kill it." >&2
      echo "       Wait for the run to finish, or re-run with FORCE=1." >&2
      exit 1
    fi
  fi
}

# kometa-jf (the Jellyfin run) is opt-in: it exists only when CONFIG_DIR_JF is set
# in .env. Unset or empty, nothing below changes what this script does for Plex.
CONFIG_DIR_JF="${CONFIG_DIR_JF:-}"
KOMETA_TIMES_JF="${KOMETA_TIMES_JF:-08:00}"
JF_ENABLED=0
RUN_LOCK_JF=""
if [[ -n "$CONFIG_DIR_JF" ]]; then
  JF_ENABLED=1
  RUN_LOCK_JF="${CONFIG_DIR_JF}/.kometa.run.lock"
fi

require_idle "$RUN_LOCK"
if [[ "$JF_ENABLED" == "1" ]]; then
  require_idle "$RUN_LOCK_JF"
fi

# The import trigger publishes kometa.item.arrived to NATS as the nkey user
# kometa-trigger. Its seed lives in an env file on this host (NATS_NKEY_SEED=...),
# never in .env and never on a command line. Checked before the slow build.
NATS_ENV_FILE="${NATS_ENV_FILE:-$(pwd)/.env.nats}"
NATS_URL="${NATS_URL:-nats://10.43.155.192:4222}"
if [[ ! -f "$NATS_ENV_FILE" ]]; then
  echo "FATAL: ${NATS_ENV_FILE} is missing (NATS_NKEY_SEED for the kometa-trigger nkey user)" >&2
  exit 1
fi
if [[ "$(stat -c %a "$NATS_ENV_FILE")" != "600" ]]; then
  echo "FATAL: ${NATS_ENV_FILE} must be mode 0600 (it holds an nkey seed)" >&2
  exit 1
fi
if ! grep -q '^NATS_NKEY_SEED=.' "$NATS_ENV_FILE"; then
  echo "FATAL: ${NATS_ENV_FILE} has no NATS_NKEY_SEED" >&2
  exit 1
fi

# live_watch (#5634 S5): a full sweep PUTs the watched Letterboxd list URLs to the
# bridge, bearer-authenticated. The token lives in its own env file, never in .env
# and never on a command line. Checked before the slow build.
BRIDGE_ENV_FILE="${BRIDGE_ENV_FILE:-$(pwd)/.env.bridge}"
LB_BRIDGE_URL="${LB_BRIDGE_URL:-http://10.43.254.65/api}"
if [[ ! -f "$BRIDGE_ENV_FILE" ]]; then
  echo "FATAL: ${BRIDGE_ENV_FILE} is missing (LB_BRIDGE_TOKEN for PUT /watched-lists)" >&2
  exit 1
fi
if [[ "$(stat -c %a "$BRIDGE_ENV_FILE")" != "600" ]]; then
  echo "FATAL: ${BRIDGE_ENV_FILE} must be mode 0600 (it holds a bearer token)" >&2
  exit 1
fi
if ! grep -q '^LB_BRIDGE_TOKEN=.' "$BRIDGE_ENV_FILE"; then
  echo "FATAL: ${BRIDGE_ENV_FILE} has no LB_BRIDGE_TOKEN" >&2
  exit 1
fi

# kometa-jf preflight, before the slow build. Secrets come from their own env file
# (mode 0600), passed to the container with --env-file. Only key NAMES are ever
# printed, and the file is checked with grep, never sourced.
if [[ "$JF_ENABLED" == "1" ]]; then
  JF_ENV_FILE="${JF_ENV_FILE:-$(pwd)/.env.jf}"
  if [[ ! -f "$JF_ENV_FILE" ]]; then
    echo "FATAL: ${JF_ENV_FILE} is missing (Jellyfin and API secrets for kometa-jf)" >&2
    exit 1
  fi
  if [[ "$(stat -c %a "$JF_ENV_FILE")" != "600" ]]; then
    echo "FATAL: ${JF_ENV_FILE} must be mode 0600 (it holds a Jellyfin token and API keys)" >&2
    exit 1
  fi
  JF_MISSING=""
  for key in KOMETA_JELLYFIN_URL KOMETA_JELLYFIN_TOKEN KOMETA_TMDB_APIKEY KOMETA_MDBLIST_APIKEY; do
    grep -q "^${key}=." "$JF_ENV_FILE" || JF_MISSING+=" ${key}"
  done
  if [[ -n "$JF_MISSING" ]]; then
    echo "FATAL: ${JF_ENV_FILE} is missing or has empty:${JF_MISSING}" >&2
    exit 1
  fi
  if ! compgen -G "${CONFIG_DIR}/members/*.yml" >/dev/null; then
    echo "FATAL: ${CONFIG_DIR}/members has no *.yml (kometa-jf mounts it read-only)" >&2
    exit 1
  fi
else
  echo "kometa-jf: CONFIG_DIR_JF unset, skipping"
fi

echo "==> Fetching fork at ${REF}"
if [[ ! -d "$SRC_DIR/.git" ]]; then
  git clone "$FORK_URL" "$SRC_DIR"
fi
git -C "$SRC_DIR" fetch --tags origin
git -C "$SRC_DIR" checkout --detach "$REF"
BUILT_SHA="$(git -C "$SRC_DIR" rev-parse HEAD)"
echo "==> Building ${BUILT_SHA}"

# Upstream's Dockerfile is a thin `COPY . /` over a base image carrying the
# deps. We build BOTH from the fork so the image always matches the fork's own
# requirements.txt, rather than trusting upstream's published :base to still
# agree with us once our diff is non-empty.
#
# Careful: that Dockerfile is `FROM kometateam/kometa:${BASE_TAG}` — the
# REPOSITORY is hardcoded, so BASE_TAG only picks a tag under upstream's name.
# Passing BASE_TAG=base silently builds against upstream's PUBLISHED base and
# ignores whatever we just built. Harmless while our diff is empty and the deps
# match; the moment requirements.txt diverges the image ships the wrong deps and
# still looks fine. So we tag our locally-built base under the name the
# Dockerfile expects, with a tag upstream does not publish. Docker resolves the
# local tag, and we avoid patching the Dockerfile (keeping the merge bot's job
# trivial).
# Upstream keeps the base under docker/ (it was at the repo root until 2026-11).
docker build -f "$SRC_DIR/docker/Dockerfile.base" -t "${IMAGE}:base" "$SRC_DIR"
docker tag "${IMAGE}:base" kometateam/kometa:forkbase
docker build -f "$SRC_DIR/Dockerfile" \
  --build-arg BASE_TAG=forkbase \
  --build-arg BRANCH_NAME="${BRANCH_NAME}" \
  --build-arg KOMETA_GIT_SHA="${BUILT_SHA}" \
  --build-arg KOMETA_VERSION="$(tr -d '[:space:]' < "$SRC_DIR/VERSION")" \
  -t "${IMAGE}:${BUILT_SHA}" -t "${IMAGE}:local" "$SRC_DIR"

# Assert we actually built on OUR base, not upstream's published one.
if ! docker history --no-trunc "${IMAGE}:local" --format '{{.CreatedBy}}' \
     | grep -q .; then
  echo "FATAL: could not inspect image history" >&2
  exit 1
fi
BASE_ID=$(docker image inspect "${IMAGE}:base" --format '{{.Id}}')
APP_BASE=$(docker image inspect "${IMAGE}:local" --format '{{index .RootFS.Layers 0}}')
BASE_FIRST=$(docker image inspect "${IMAGE}:base" --format '{{index .RootFS.Layers 0}}')
if [[ "$APP_BASE" != "$BASE_FIRST" ]]; then
  echo "FATAL: app image was not built on ${IMAGE}:base (${BASE_ID})" >&2
  echo "       check the FROM/BASE_TAG wiring in $SRC_DIR/Dockerfile" >&2
  exit 1
fi

# The base installs the dependencies into /.venv, and python3 resolves there
# (PATH), which the trigger's `--entrypoint python3` relies on. A .venv in the
# source tree must never be COPY'd over it, so upstream's .dockerignore has to
# keep excluding it.
if ! grep -qxF '.venv' "$SRC_DIR/.dockerignore"; then
  echo "FATAL: $SRC_DIR/.dockerignore no longer excludes .venv" >&2
  exit 1
fi
if ! docker run --rm --entrypoint python3 "${IMAGE}:local" -c 'import sys, plexapi; assert sys.prefix == "/.venv", sys.prefix'; then
  echo "FATAL: python3 in the image is not the /.venv the base built" >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# Drift guard. `collections/` here is the source of truth and the rsync below
# is `-a --delete`, so ANY edit made directly to the live config dir is
# silently reverted with no log line. On 2026-09-08 that ate five files,
# including "Rob's Monthly List" (flipped back to August's Letterboxd list) and
# the whole Halloweeners collection.
#
# So: after every successful sync we record a checksum of each file we wrote.
# Before the next sync we re-check them. A file that no longer matches was
# edited live, behind this script's back -- refuse rather than clobber it.
# Reconcile by copying the change into collections/ (and commit it), or set
# ALLOW_CONFIG_CLOBBER=1 to deliberately discard the live edits.
#
# check_drift and sync_collections are shared by the Plex config dir and (when
# enabled) the Jellyfin one; each destination keeps its own manifest.
check_drift() {
  local manifest="$1/.kometa-deploy-manifest.sha256" drift="" sum file
  [[ -f "$manifest" ]] || return 0
  echo "==> Checking live config for edits made outside collections/"
  while read -r sum file; do
    [[ -n "$sum" ]] || continue
    if [[ ! -f "$file" ]]; then
      drift+="  DELETED LIVE: $file"$'\n'
    elif [[ "$(sha256sum "$file" | awk '{print $1}')" != "$sum" ]]; then
      drift+="  EDITED LIVE:  $file"$'\n'
    fi
  done < "$manifest"
  if [[ -n "$drift" ]] && [[ "${ALLOW_CONFIG_CLOBBER:-0}" != "1" ]]; then
    echo "FATAL: live Kometa config has edits that are NOT in collections/." >&2
    echo "       Syncing now would silently revert them:" >&2
    printf '%s' "$drift" >&2
    echo "       Copy them into collections/ first, or re-run with" >&2
    echo "       ALLOW_CONFIG_CLOBBER=1 to discard them on purpose." >&2
    exit 1
  fi
  if [[ -n "$drift" ]]; then
    echo "    ALLOW_CONFIG_CLOBBER=1 -- discarding the live edits above"
  fi
}

# sync_collections DEST DIR...: rsync collections/<DIR> into DEST, then record
# what was written so check_drift can spot a live edit on the next run.
sync_collections() {
  local dest="$1" manifest="$1/.kometa-deploy-manifest.sha256" d
  shift
  echo "==> Syncing curated collection YAML -> ${dest}"
  # --delete so a collection file removed from git is removed here too. Scoped to
  # the curated dirs ONLY. Backups predating git are preserved until the import is
  # proven; drop --exclude once you trust the history. <dir>/assets is never in
  # git: on Plex it holds the posters, and in the Jellyfin config dir it is the
  # (empty, host-side) mountpoint for them, which --delete would otherwise remove.
  for d in "$@"; do
    [[ -d "collections/$d" ]] || continue
    mkdir -p "${dest}/${d}"
    rsync -a --delete --filter='protect /assets/' \
      --include='*/' --include='*.yml' --include='*.yaml' --include='*.txt' --exclude='*' \
      --filter='protect *.bak*' \
      "collections/${d}/" "${dest}/${d}/"
  done

  # Same filter as the rsync, so the two can never disagree.
  : > "$manifest"
  for d in "$@"; do
    [[ -d "${dest}/${d}" ]] || continue
    find "${dest}/${d}" -type f \( -name '*.yml' -o -name '*.yaml' -o -name '*.txt' \) \
      ! -name '*.bak*' -print0 | sort -z | xargs -0 -r sha256sum >> "$manifest"
  done
  echo "    recorded $(wc -l < "$manifest") files in $manifest"
}

check_drift "$CONFIG_DIR"
if [[ "$JF_ENABLED" == "1" ]]; then
  check_drift "$CONFIG_DIR_JF"
fi

sync_collections "$CONFIG_DIR" movies tv playlists overlays
if [[ "$JF_ENABLED" == "1" ]]; then
  sync_collections "$CONFIG_DIR_JF" movies tv
  install -m 0644 jellyfin/config.yml "${CONFIG_DIR_JF}/config.yml"
fi

require_idle "$RUN_LOCK"
if [[ "$JF_ENABLED" == "1" ]]; then
  require_idle "$RUN_LOCK_JF"
fi
echo "==> Recreating container"
docker rm -f kometa >/dev/null 2>&1 || true
docker run -d \
  --name kometa \
  --restart unless-stopped \
  --network "${NETWORK}" \
  -v "${DATA_DIR}:/data:rw" \
  -v "${CONFIG_DIR}:/config:rw" \
  -e KOMETA_TIMES="${KOMETA_TIMES}" \
  -e TZ="${TZ}" \
  -e LB_BRIDGE_URL="${LB_BRIDGE_URL}" \
  --env-file "${BRIDGE_ENV_FILE}" \
  "${IMAGE}:local"

echo "==> Recreating import trigger"
# Same image as the scheduler, so the trigger is always version-locked to the fork it
# shells out to. It listens on Plex's websocket (outbound only, no published port).
# It refuses to start if that build has no --run-items (Kometa ignores unknown
# flags and would run a full sweep per import instead). It publishes the arrival
# outbox to NATS (#5634), so it gets the nkey seed by env file. Its collection
# rebuilds push the live_watch set like any run that builds collections, so it
# carries the bridge env too (without it each rebuild logs "not telling the bridge").
docker rm -f kometa-import-trigger >/dev/null 2>&1 || true
docker run -d \
  --name kometa-import-trigger \
  --restart unless-stopped \
  --network "${NETWORK}" \
  -v "${CONFIG_DIR}:/config:rw" \
  -v "$(pwd)/trigger:/trigger:ro" \
  -e TZ="${TZ}" \
  -e DEBOUNCE_SECONDS="${TRIGGER_DEBOUNCE_SECONDS}" \
  -e NATS_URL="${NATS_URL}" \
  --env-file "${NATS_ENV_FILE}" \
  -e LB_BRIDGE_URL="${LB_BRIDGE_URL}" \
  --env-file "${BRIDGE_ENV_FILE}" \
  --entrypoint python3 \
  "${IMAGE}:local" /trigger/import_trigger.py

if [[ "$JF_ENABLED" == "1" ]]; then
  echo "==> Recreating kometa-jf"
  # Same image as the scheduler, pointed at the Jellyfin config. Members and the
  # poster assets are the Plex config dir's, mounted read-only; the rest of /config
  # (cache, logs, run lock) is its own. No bridge env: live_watch stays on Plex.
  docker rm -f kometa-jf >/dev/null 2>&1 || true
  docker run -d \
    --name kometa-jf \
    --restart unless-stopped \
    --network "${NETWORK}" \
    -v "${CONFIG_DIR_JF}:/config:rw" \
    -v "${CONFIG_DIR}/members:/config/members:ro" \
    -v "${CONFIG_DIR}/movies/assets:/config/movies/assets:ro" \
    -e KOMETA_TIMES="${KOMETA_TIMES_JF}" \
    -e TZ="${TZ}" \
    --env-file "${JF_ENV_FILE}" \
    "${IMAGE}:local"
fi

echo "==> Deployed ${BUILT_SHA}"
docker ps --filter name=kometa --format '{{.Names}}\t{{.Image}}\t{{.Status}}'
