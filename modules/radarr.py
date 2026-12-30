from arrapi import RadarrAPI
from arrapi.exceptions import ArrException

from modules import exhaustive_reconcile, streams, timings, util
from modules.util import Continue, Failed

logger = util.logger

builders = ["radarr_all", "radarr_taglist"]
availability_translation = {"announced": "announced", "cinemas": "inCinemas", "released": "released", "db": "preDB"}
STREAM_CHUNK = 100


def _chunks(items, size=STREAM_CHUNK):
    items = list(items)
    return [items[i : i + size] for i in range(0, len(items), size)]


monitor_translation = {"movie": "movieOnly", "collection": "movieAndCollection", "none": "none"}
apply_tags_translation = {"": "add", "sync": "replace", "remove": "remove"}
availability_descriptions = {"announced": "For Announced", "cinemas": "For In Cinemas", "released": "For Released", "db": "For PreDB"}
monitor_descriptions = {"movie": "Monitor Only the Movie", "collection": "Monitor the Movie and Collection", "none": "Do not Monitor"}


class Radarr:
    def __init__(self, requests, cache, library, params):
        self.requests = requests
        self.cache = cache
        self.library = library
        self.url = params["url"]
        self.token = params["token"]
        logger.secret(self.url)
        logger.secret(self.token)
        try:
            self.api = RadarrAPI(self.url, self.token, session=self.requests.session)
            timings.registry.register_arr_host(self.url, "radarr")
            self.api.respect_list_exclusions_when_adding()
            self.api._validate_add_options(params["root_folder_path"], params["quality_profile"])  # noqa
            self.profiles = self.api.quality_profile()
        except ArrException as e:
            raise Failed(e)
        self.add_missing = params["add_missing"]
        self.add_existing = params["add_existing"]
        self.upgrade_existing = params["upgrade_existing"]
        self.monitor_existing = params["monitor_existing"]
        self.root_folder_path = params["root_folder_path"]
        self.monitor = params["monitor"]
        self.availability = params["availability"]
        self.quality_profile = params["quality_profile"]
        self.tag = params["tag"]
        self.search = params["search"]
        self.radarr_path = params["radarr_path"] if params["radarr_path"] and params["plex_path"] else ""
        self.plex_path = params["plex_path"] if params["radarr_path"] and params["plex_path"] else ""
        self.ignore_cache = params["ignore_cache"]
        self.skip_streams = params.get("skip_streams", False)
        self.stream_only = params.get("stream_only", False)
        self.stream_tag = (params.get("stream_tag") or streams.STREAM_TAG).lower()
        self.stream_limit = params.get("stream_limit", streams.STREAM_LIMIT)
        self.stream_notify_url = params.get("stream_notify_url")
        if self.stream_notify_url:
            logger.secret(self.stream_notify_url)

    def add_tmdb(self, tmdb_ids, **options):
        _ids = []
        _paths = []
        for tmdb_id in tmdb_ids:
            if isinstance(tmdb_id, tuple):
                _paths.append(tmdb_id)
            else:
                _ids.append(tmdb_id)
        logger.info("")
        logger.separator(f"{'Adding Missing' if _ids else 'Adding/Updating Existing'} to Radarr", space=False, border=False)
        logger.debug("")
        logger.debug(f"Radarr Adds/Updates: {_ids if _ids else ''}")
        for tmdb_id in _paths:
            logger.debug(tmdb_id)
        logger.trace("")
        upgrade_existing = options["upgrade_existing"] if "upgrade_existing" in options else self.upgrade_existing
        monitor_existing = options["monitor_existing"] if "monitor_existing" in options else self.monitor_existing
        ignore_cache = options["ignore_cache"] if "ignore_cache" in options else self.ignore_cache
        folder = options["folder"] if "folder" in options else self.root_folder_path
        monitor = options["monitor"] if "monitor" in options else self.monitor
        availability = availability_translation[options["availability"] if "availability" in options else self.availability]
        quality_profile = options["quality"] if "quality" in options else self.quality_profile
        tags = options["tag"] if "tag" in options else self.tag
        search = options["search"] if "search" in options else self.search
        logger.trace(f"Upgrade Existing: {upgrade_existing}")
        logger.trace(f"Monitor Existing: {monitor_existing}")
        logger.trace(f"Ignore Cache: {ignore_cache}")
        logger.trace(f"Folder: {folder}")
        logger.trace(f"Monitor: {monitor}")
        logger.trace(f"Availability: {availability}")
        logger.trace(f"Quality Profile: {quality_profile}")
        logger.trace(f"Tags: {tags}")
        logger.trace(f"Search: {search}")
        logger.trace("")

        # Items in the cache are skipped below, so the library is only needed if at least one is not in there.
        all_cached = tmdb_ids and self.cache and not ignore_cache
        all_cached = all_cached and all(self.cache.query_radarr_adds(item[0] if isinstance(item, tuple) else item, self.library.original_mapping_name) for item in tmdb_ids)

        arr_paths = {}
        arr_ids = {}
        for movie in [] if all_cached else self.api.all_movies():
            if movie.path:
                arr_paths[movie.path[:-1].lower() if movie.path.endswith(("/", "\\")) else movie.path.lower()] = movie.tmdbId
            arr_ids[movie.tmdbId] = movie
        logger.trace(arr_paths)
        logger.trace(arr_ids)
        logger.trace("")

        added = []
        exists = []
        skipped = []
        invalid = []
        excluded = []
        invalid_root = []
        movies = []
        path_lookup = {}
        mismatched = {}
        path_in_use = {}

        for i, item in enumerate(tmdb_ids, 1):
            path = item[1] if isinstance(item, tuple) else None
            tmdb_id = item[0] if isinstance(item, tuple) else item
            logger.ghost(f"Loading TMDb ID {i}/{len(tmdb_ids)} ({tmdb_id})")
            try:
                if self.cache and not ignore_cache:
                    _id = self.cache.query_radarr_adds(tmdb_id, self.library.original_mapping_name)
                    if _id:
                        skipped.append(item)
                        raise Continue
                if tmdb_id in arr_ids:
                    exists.append(arr_ids[tmdb_id])
                    raise Continue
                if path and path.lower() in arr_paths:
                    mismatched[path] = tmdb_id
                    raise Continue
                if path and not path.startswith(folder):
                    invalid_root.append(item)
                    raise Continue
                movie = self.api.get_movie(tmdb_id=tmdb_id)
                logger.trace(f"Folder to Check: {folder}/{movie.folder}")
                if f"{folder}/{movie.folder}".lower() in arr_paths:
                    path_in_use[f"{folder}/{movie.folder}"] = tmdb_id
                    raise Continue
                if path:
                    movies.append((movie, path))
                    path_lookup[path] = tmdb_id
                else:
                    movies.append(movie)
            except ArrException:
                invalid.append(item)
            except Continue:
                pass
            if movies and (len(movies) == 100 or len(tmdb_ids) == i):
                try:
                    _a, _e, _i, _x = self.api.add_multiple_movies(movies, folder, quality_profile, monitor, search, availability, tags, per_request=100)
                    added.extend(_a)
                    exists.extend(_e)
                    invalid.extend(_i)
                    excluded.extend(_x)
                    movies = []
                except ArrException as e:
                    logger.stacktrace()
                    raise Failed(f"Radarr Error: {e}")

        qp = None
        for profile in self.profiles:
            if (isinstance(quality_profile, int) and profile.id == quality_profile) or profile.name == quality_profile:
                qp = profile

        if len(added) > 0:
            logger.info("")
            for movie in added:
                logger.info(f"Added to Radarr | {movie.tmdbId:<7} | {movie.title}")
                if self.cache:
                    self.cache.update_radarr_adds(movie.tmdbId, self.library.original_mapping_name)
            logger.info(f"{len(added)} Movie{'s' if len(added) > 1 else ''} added to Radarr")

        if len(exists) > 0 or len(skipped) > 0:
            logger.info("")
            if len(exists) > 0:
                upgrade_qp = []
                remonitor = []
                for movie in exists:
                    if (movie.monitored != monitor and monitor_existing) or (qp is not None and movie.qualityProfileId != qp.id and upgrade_existing):
                        if movie.monitored != monitor and monitor_existing:
                            remonitor.append(movie)
                        if qp is not None and movie.qualityProfileId != qp.id and upgrade_existing:
                            upgrade_qp.append(movie)
                    else:
                        logger.info(f"Already in Radarr | {movie.tmdbId:<7} | {movie.title}")
                    if self.cache:
                        self.cache.update_radarr_adds(movie.tmdbId, self.library.original_mapping_name)
                if upgrade_qp and qp is not None:
                    self.api.edit_multiple_movies([m.tmdbId for m in upgrade_qp], quality_profile=qp.id)
                    for movie in upgrade_qp:
                        logger.info(f"Quality Upgraded To {qp.name} | {movie.tmdbId:<7} | {movie.title}")
                if remonitor:
                    self.api.edit_multiple_movies([m.tmdbId for m in remonitor], monitored=monitor)
                    for movie in remonitor:
                        logger.info(f"Monitored: {monitor} in Radarr | {movie.tmdbId:<7} | {movie.title}")
            if len(skipped) > 0:
                logger.info(f"Skipped In Cache: {skipped}")
            logger.info("")
            logger.info(f"{len(exists) + len(skipped)} Movie{'s' if len(exists) + len(skipped) > 1 else ''} already exist in Radarr")

        if len(mismatched) > 0:
            logger.info("")
            logger.info("Items in Plex that have already been added to Radarr but under a different TMDb ID then in Plex")
            for path, tmdb_id in mismatched.items():
                logger.info(f"Plex TMDb ID: {tmdb_id:<7} | Radarr TMDb ID: {arr_paths[path.lower()]:<7} | Path: {path}")
            logger.info("")
            logger.info(f"{len(mismatched)} Movie{'s' if len(mismatched) > 1 else ''} with mismatched TMDb IDs")

        if len(path_in_use) > 0:
            logger.info("")
            logger.info("TMDb IDs that cannot be added to Radarr because the path they will use is already in use by a different TMDb ID")
            for path, tmdb_id in path_in_use.items():
                logger.info(f"TMDb ID: {tmdb_id:<7} | Radarr TMDb ID: {arr_paths[path.lower()]:<7} | Path: {path}")
            logger.info("")
            logger.info(f"{len(path_in_use)} Movie{'s' if len(path_in_use) > 1 else ''} with paths already in use by other TMDb IDs")

        if len(invalid) > 0:
            logger.info("")
            logger.info(f"Invalid TMDb IDs: {invalid}")
            logger.info("")
            logger.info(f"{len(invalid)} Movie{'s' if len(invalid) > 1 else ''} with Invalid IDs")

        if len(excluded) > 0:
            logger.info("")
            logger.info(f"Excluded TMDb IDs: {excluded}")
            logger.info("")
            logger.info(f"{len(excluded)} Movie{'s' if len(excluded) > 1 else ''} ignored by Radarr's Exclusion List")

        if len(invalid_root) > 0:
            logger.info("")
            for tmdb_id, path in invalid_root:
                logger.info(f"Invalid Root Folder for TMDb ID | {tmdb_id:<7} | {path}")
            logger.info("")
            logger.info(f"{len(invalid_root)} Movie{'s' if len(invalid_root) > 1 else ''} with Invalid Paths")

        return added

    def edit_tags(self, tmdb_ids, tags, apply_tags):
        logger.info("")
        logger.info(f"{apply_tags_translation[apply_tags].capitalize()} Radarr Tags: {tags}")

        edited, not_exists = self.api.edit_multiple_movies(tmdb_ids, tags=tags, apply_tags=apply_tags_translation[apply_tags], per_request=100)

        if len(edited) > 0:
            logger.info("")
            for movie in edited:
                logger.info(f"Radarr Tags | {movie.title:<25} | {movie.tags}")
            logger.info(f"{len(edited)} Movie{'s' if len(edited) > 1 else ''} edited in Radarr")

        if len(not_exists) > 0:
            logger.info("")
            for tmdb_id in not_exists:
                logger.info(f"TMDb ID Not in Radarr | {tmdb_id}")

    def sync_tag(self, tag, keep_ids, hold_ids=(), refuse_empty=False):
        """Make ``tag`` sit on exactly the Radarr movies in ``keep_ids`` (TMDb ids), touching nothing else. Only the difference is sent, in batched editor calls,
        so a repeat run changes nothing. Tagged movies in ``hold_ids`` are left alone. With ``refuse_empty``, an empty keep and hold set (nothing wanted at all)
        removes nothing: an empty answer from a list that did not raise is as likely a soft failure as a finished collection. Returns the TMDb ids carrying the tag afterwards."""
        tag = tag.lower()
        exhaustive_reconcile.bound(self.api)
        in_radarr = set()
        tagged = set()
        # Compare tag ids: a movie's Tag objects load their label with one request each.
        tag_ids = {t.id for t in self.api.all_tags() if t.label.lower() == tag}
        for movie in self.api.all_movies():
            in_radarr.add(movie.tmdbId)
            if tag_ids.intersection(movie.tagsIds):
                tagged.add(movie.tmdbId)
        to_add = sorted(i for i in keep_ids if i in in_radarr and i not in tagged)
        to_remove = sorted(i for i in tagged if i not in keep_ids and i not in hold_ids)
        if refuse_empty and tagged and not keep_ids and not hold_ids:
            logger.info("")
            logger.warning(f"Radarr Exhaustive ({tag}): nothing is wanted but {len(tagged)} film(s) carry the tag; leaving them tagged until a later run confirms")
            return tagged
        absent = len([i for i in keep_ids if i not in in_radarr])
        logger.info("")
        logger.info(f"Radarr Exhaustive ({tag}): {len(tagged)} tagged, adding {len(to_add)}, removing {len(to_remove)}" + (f", {absent} not in Radarr" if absent else ""))
        if to_add:
            self.api.edit_multiple_movies(to_add, tags=[tag], apply_tags="add", per_request=100)
        if to_remove:
            self.api.edit_multiple_movies(to_remove, tags=[tag], apply_tags="remove", per_request=100)
        return (tagged | set(to_add)) - set(to_remove)

    def stream_state(self, tag):
        """{tmdb_id: (has_file, carries tag)} for every movie in Radarr, for the stream-only fill."""
        tag = tag.lower()
        tag_ids = {t.id for t in self.api.all_tags() if t.label.lower() == tag}
        return {movie.tmdbId: (bool(getattr(movie, "hasFile", False)), bool(tag_ids.intersection(movie.tagsIds))) for movie in self.api.all_movies()}

    def stream_tag_existing(self, tag, tmdb_ids):
        """Add the stream tag to movies already in Radarr; monitored state and everything else stay as they are.

        Returns ({tmdb ids tagged}, {tmdb id: reason} for the ones that could not be). arrapi keeps only the last request's movies from an edit of more than
        ``per_request`` ids, so the ids go in chunks of STREAM_CHUNK and the results are accumulated here."""
        tagged = []
        failed = {}
        for chunk in _chunks(tmdb_ids):
            edited, not_exists = self.api.edit_multiple_movies(chunk, tags=[tag], apply_tags="add", per_request=STREAM_CHUNK)
            tagged.extend(movie.tmdbId for movie in edited)
            for tmdb_id in not_exists:
                tmdb_id = getattr(tmdb_id, "tmdbId", tmdb_id)
                logger.info(f"Stream Fill | {tmdb_id} | no longer in Radarr; not tagged")
                failed[tmdb_id] = "no longer in Radarr"
        return tagged, failed

    def stream_add(self, tag, tmdb_ids):
        """Add movies to Radarr unmonitored, never searched, carrying the stream tag.

        Returns ({tmdb ids added or tagged}, {tmdb id: reason} for the ones that could not be)."""
        movies = []
        failed = {}
        for tmdb_id in tmdb_ids:
            try:
                movies.append(self.api.get_movie(tmdb_id=tmdb_id))
            except ArrException as e:
                logger.info(f"Stream Fill | {tmdb_id:<7} | Radarr cannot look it up: {e}")
                failed[tmdb_id] = f"lookup failed: {e}"
        ids = []
        availability = availability_translation[self.availability]
        for chunk in _chunks(movies):
            added, exists, invalid, excluded = self.api.add_multiple_movies(chunk, self.root_folder_path, self.quality_profile, False, False, availability, [tag], per_request=STREAM_CHUNK)
            for movie in added:
                logger.info(f"Stream Fill | {movie.tmdbId:<7} | added to Radarr unmonitored | {movie.title}")
            ids.extend(movie.tmdbId for movie in added)
            if exists:
                done, bad = self.stream_tag_existing(tag, [movie.tmdbId for movie in exists])
                ids.extend(done)
                failed.update(bad)
            if invalid:
                logger.info(f"Stream Fill: Radarr rejected {len(invalid)} TMDb id(s): {invalid}")
                for item in invalid:
                    failed[getattr(item, "tmdbId", item)] = "rejected by Radarr"
            if excluded:
                logger.info(f"Stream Fill: {len(excluded)} TMDb id(s) on Radarr's exclusion list, not added: {excluded}")
                for item in excluded:
                    failed[item] = "on Radarr's exclusion list"
        return ids, failed

    def stream_untag(self, tag, tmdb_ids):
        """Remove only the stream tag; the movies stay in Radarr. Returns the TMDb ids untagged."""
        untagged = []
        for chunk in _chunks(tmdb_ids):
            edited, _ = self.api.edit_multiple_movies(chunk, tags=[tag], apply_tags="remove", per_request=STREAM_CHUNK)
            for movie in edited:
                logger.info(f"Stream Fill | {movie.tmdbId:<7} | left every list; stream tag removed | {movie.title}")
            untagged.extend(movie.tmdbId for movie in edited)
        return untagged

    def remove_all_with_tags(self, tags):
        lower_tags = [_t.lower() for _t in tags]
        remove_items = []
        for movie in self.api.all_movies():
            tag_strs = [_t.label.lower() for _t in movie.tags]
            remove = True
            for tag in lower_tags:
                if tag not in tag_strs:
                    remove = False
                    break
            if remove:
                remove_items.append(movie)
        if remove_items:
            self.api.delete_multiple_movies(remove_items)

    def get_tmdb_ids(self, method, data):
        ids = []
        allowed = [t.id for t in self.api.all_tags() if t.label.lower() in data] if method == "radarr_taglist" else []
        for movie in self.api.all_movies():
            append = False
            if method == "radarr_all":
                append = True
            elif method == "radarr_taglist":
                if data:
                    for tag in movie.tags:
                        if tag.id in allowed:
                            append = True
                            break
                elif not movie.tags:
                    append = True
            if append:
                ids.append((movie.tmdbId, "tmdb"))
        return ids

    def budget_state(self, ledger_tag, candidates, ignore_cache):
        """Ledger snapshot for an add_missing drip: ({tmdb_id: (title, added)} tagged with ledger_tag, tmdb ids add_tmdb would skip anyway)."""
        tagged = {}
        in_radarr = set()
        for movie in self.api.all_movies():
            in_radarr.add(movie.tmdbId)
            if any(_t.label.lower() == ledger_tag for _t in movie.tags):
                tagged[movie.tmdbId] = (movie.title, getattr(movie, "added", None))
        unaddable = {c for c in candidates if c in in_radarr}
        if self.cache and not ignore_cache:
            unaddable.update(c for c in candidates if self.cache.query_radarr_adds(c, self.library.original_mapping_name))
        return tagged, unaddable
