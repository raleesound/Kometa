# shellcheck shell=bash
# Sourced by deploy.sh and jf-once.sh: the kometa-jf checks both scripts share.
# Needs CONFIG_DIR, CONFIG_DIR_JF and JF_ENV_FILE set. Prints key NAMES only, never
# a value; the env file is read with grep, never sourced.
jf_preflight() {
  local real_plex real_jf key missing="" quoted=""
  real_plex="$(realpath -m "$CONFIG_DIR")"
  real_jf="$(realpath -m "$CONFIG_DIR_JF")"
  if [[ "$real_jf" == "$real_plex" || "$real_jf" == "$real_plex"/* || "$real_plex" == "$real_jf"/* ]]; then
    echo "FATAL: CONFIG_DIR_JF (${CONFIG_DIR_JF}) must be separate from CONFIG_DIR (${CONFIG_DIR})" >&2
    echo "       The Jellyfin sync would overwrite the Plex config." >&2
    exit 1
  fi
  if [[ ! -f "$JF_ENV_FILE" ]]; then
    echo "FATAL: ${JF_ENV_FILE} is missing (Jellyfin and API secrets for kometa-jf)" >&2
    exit 1
  fi
  if [[ "$(stat -c %a "$JF_ENV_FILE")" != "600" ]]; then
    echo "FATAL: ${JF_ENV_FILE} must be mode 0600 (it holds a Jellyfin token and API keys)" >&2
    exit 1
  fi
  for key in KOMETA_JELLYFIN_URL KOMETA_JELLYFIN_TOKEN KOMETA_TMDB_APIKEY KOMETA_MDBLIST_APIKEY; do
    if ! grep -q "^${key}=." "$JF_ENV_FILE"; then
      missing+=" ${key}"
    elif grep -qE "^${key}=[\"']" "$JF_ENV_FILE"; then
      # docker --env-file keeps quotes literally, so KEY="x" reaches Kometa as "x" with quotes.
      quoted+=" ${key}"
    fi
  done
  if [[ -n "$missing" ]]; then
    echo "FATAL: ${JF_ENV_FILE} is missing or has empty:${missing}" >&2
    exit 1
  fi
  if [[ -n "$quoted" ]]; then
    echo "FATAL: ${JF_ENV_FILE} quotes the value of:${quoted} (docker --env-file keeps quotes; write KEY=value)" >&2
    exit 1
  fi
  if ! compgen -G "${CONFIG_DIR}/members/*.yml" >/dev/null; then
    echo "FATAL: ${CONFIG_DIR}/members has no *.yml (kometa-jf mounts it read-only)" >&2
    exit 1
  fi
}
