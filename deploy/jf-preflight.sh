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
  for key in KOMETA_JELLYFIN_URL KOMETA_JELLYFIN_TOKEN KOMETA_TMDB_APIKEY KOMETA_MDBLIST_APIKEY KOMETA_RADARR_URL KOMETA_RADARR_TOKEN; do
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

# Both schedulers scrape the same Letterboxd lists. Started together (12-10: both at
# 08:00), Letterboxd answered the second scraper's list loads with 404s and 9 lists
# failed in each run. Every KOMETA_TIMES_JF start must sit at least
# JF_MIN_GAP_MINUTES (default 180) away from every KOMETA_TIMES start, both ways
# round the clock. Needs KOMETA_TIMES and KOMETA_TIMES_JF set (HH:MM,HH:MM,...).
jf_times_check() {
  local gap="${JF_MIN_GAP_MINUTES:-180}" p j pm jm d clash=""
  local -a plex_times jf_times
  IFS=',' read -r -a plex_times <<<"$KOMETA_TIMES"
  IFS=',' read -r -a jf_times <<<"$KOMETA_TIMES_JF"
  for j in "${jf_times[@]}"; do
    if [[ ! "$j" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]]; then
      echo "FATAL: KOMETA_TIMES_JF has '${j}', expected HH:MM" >&2
      exit 1
    fi
    jm=$((10#${j%%:*} * 60 + 10#${j##*:}))
    for p in "${plex_times[@]}"; do
      [[ "$p" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || continue
      pm=$((10#${p%%:*} * 60 + 10#${p##*:}))
      d=$(((jm - pm + 1440) % 1440))
      ((d > 720)) && d=$((1440 - d))
      ((d < gap)) && clash+=" ${j}~${p}"
    done
  done
  if [[ -n "$clash" ]]; then
    echo "FATAL: kometa-jf starts within ${gap} min of the Plex run:${clash}" >&2
    echo "       Both scrape Letterboxd; overlapping runs get list loads refused." >&2
    exit 1
  fi
}
