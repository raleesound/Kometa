"""Stream-only fill for Jellyfin/Emby libraries.

When a movie collection in a Jellyfin or Emby library does not add its missing movies to Radarr (``add_missing`` is off), Kometa can instead hand them to a
streaming bridge: each missing movie is put in Radarr with the stream tag (default ``stream-only``), unmonitored and never searched. A movie already in
Radarr only gains the tag and keeps its monitored state. A movie Radarr already has a file for is left alone.

Collections only report what they are missing while they run; the tagging happens once, after every library has run, so ``stream_limit`` is a total for
the run across all collections that share a Radarr. The run's quota is filled in this order:

1. Titles that complete a collection: the collection with the fewest titles left to stream is taken whole first, and so on while whole collections fit.
2. Then titles that sit in the most collections.
3. Then the rest, by the size of the smallest list the title is on, then by TMDb id.

Titles without a release date or released after today are skipped. Everything over the quota is deferred to the next run and counted in the log.

Kometa only ever removes the stream tag from movies it tagged itself. Those are kept in a ledger file next to the config, with the collections each movie
was streamed for. A tagged movie is untagged once it is on none of this run's lists and every collection it was streamed for ran cleanly this run; a
collection that did not run, or whose list may be incomplete, holds its movies' tags. Radarr movies are never deleted.

Radarr sends no webhook when an existing movie only gains a tag, so after a run that changed any tag Kometa sends one ``POST {}`` to ``stream_notify_url``
(when set). A failure is logged and never fails the run.
"""

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime

import requests

from modules import util

logger = util.logger

STREAM_TAG = "stream-only"
STREAM_LIMIT = 25
LEDGER_FILE = "stream_ledger.json"
DRY_RUN_FILE = "stream_dry_run.json"
NOTIFY_TIMEOUT = 5
NOTIFY_RETRY_DELAY = 3

TIER_COMPLETES = 1
TIER_SHARED = 2
TIER_REST = 3
TIER_NAMES = {TIER_COMPLETES: "completes a collection", TIER_SHARED: "in several collections", TIER_REST: "remaining"}


def applies(library):
    """Stream-only fill runs for Jellyfin and Emby movie libraries only; Plex and Silo ignore it."""
    from modules.mediabrowser import JellyfinMediaServer

    return isinstance(getattr(library, "server", None), JellyfinMediaServer) and bool(getattr(library, "is_movie", False))


def released(value, today):
    """True when a TMDb release date is known and not after ``today``."""
    if value is None:
        return False
    if isinstance(value, datetime):
        value = value.date()
    return value <= today


@dataclass
class Entry:
    """One collection's view this run."""

    key: str  # "<library>/<collection>"
    missing: dict  # tmdb_id -> title, missing titles that passed the collection's missing filters
    release: dict  # tmdb_id -> release date (date/datetime) or None
    on_list: set  # every tmdb id on the collection's list: in the library, missing or filtered
    blocked: bool = False  # the list may be incomplete this run


@dataclass
class Group:
    """Every collection sharing one Radarr (and stream tag) this run."""

    radarr: object
    tag: str
    limits: set = field(default_factory=set)
    notify_urls: list = field(default_factory=list)
    entries: list = field(default_factory=list)

    @property
    def limit(self):
        return min(self.limits) if self.limits else STREAM_LIMIT


class StreamPool:
    """Collects each collection's missing movies during the run, keyed by Radarr."""

    def __init__(self):
        self.groups = {}

    def record(self, library, collection, missing_with_names, release, on_list, blocked=False):
        radarr = library.Radarr
        tag = (getattr(radarr, "stream_tag", None) or STREAM_TAG).lower()
        key = (radarr_key(radarr.url), tag)
        group = self.groups.get(key)
        if group is None:
            group = self.groups[key] = Group(radarr, tag)
        group.limits.add(getattr(radarr, "stream_limit", STREAM_LIMIT))
        url = getattr(radarr, "stream_notify_url", None)
        if url and url not in group.notify_urls:
            group.notify_urls.append(url)
        missing = {_id: title for title, _id in missing_with_names}
        group.entries.append(Entry(f"{library.name}/{collection}", missing, {_id: release.get(_id) for _id in missing}, set(on_list), blocked))


def radarr_key(url):
    """Ledger key for a Radarr: a hash, so the ledger file never holds the URL."""
    return hashlib.sha1(str(url).rstrip("/").lower().encode("utf-8")).hexdigest()[:12]


@dataclass
class Plan:
    ordered: list = field(default_factory=list)  # (tmdb_id, tier) chosen this run, in order
    deferred: list = field(default_factory=list)  # candidates over the quota, in the order they would come next
    unreleased: set = field(default_factory=set)
    has_file: set = field(default_factory=set)
    streaming: set = field(default_factory=set)  # already carry the tag
    per_collection: dict = field(default_factory=dict)  # key -> {"missing", "streaming", "chosen", "deferred", "skipped"}


def plan_streams(entries, state, limit, today):
    """Order this run's stream quota. Deterministic for the same input.

    entries: Entry list.
    state:   {tmdb_id: (has_file, tagged)} for every movie in Radarr.
    limit:   new tags allowed this run.
    today:   date; titles released after it are skipped.
    """
    plan = Plan()
    cands = {}
    for entry in entries:
        mine = set()
        for _id in entry.missing:
            has_file, tagged = state.get(_id, (False, False))
            if tagged:
                plan.streaming.add(_id)
            elif has_file:
                plan.has_file.add(_id)
            elif not released(entry.release.get(_id), today):
                plan.unreleased.add(_id)
            else:
                mine.add(_id)
        cands[entry.key] = mine

    sizes = {entry.key: len(entry.on_list | set(entry.missing)) for entry in entries}
    chosen = set()
    left = max(int(limit), 0)

    # 1. Whole collections, fewest titles left first, while each fits.
    while left > 0:
        best = None
        for key in sorted(cands):
            need = len(cands[key] - chosen)
            if need and (best is None or need < best[0]):
                best = (need, key)
        if best is None or best[0] > left:
            break
        for _id in sorted(cands[best[1]] - chosen):
            plan.ordered.append((_id, TIER_COMPLETES))
            chosen.add(_id)
        left -= best[0]

    # 2 and 3. Titles in the most collections, then the rest by their smallest list.
    count = {}
    smallest = {}
    for key, ids in cands.items():
        for _id in ids:
            count[_id] = count.get(_id, 0) + 1
            smallest[_id] = min(smallest.get(_id, sizes[key]), sizes[key])
    rest = sorted((_id for _id in count if _id not in chosen), key=lambda i: (0 if count[i] > 1 else 1, -count[i], smallest[i], i))
    for _id in rest:
        if left > 0:
            plan.ordered.append((_id, TIER_SHARED if count[_id] > 1 else TIER_REST))
            chosen.add(_id)
            left -= 1
        else:
            plan.deferred.append(_id)

    for entry in entries:
        mine = cands[entry.key]
        plan.per_collection[entry.key] = {
            "missing": len(entry.missing),
            "streaming": len([i for i in entry.missing if i in plan.streaming]),
            "chosen": len(mine & chosen),
            "deferred": len(mine - chosen),
            "skipped": len([i for i in entry.missing if i in plan.unreleased or i in plan.has_file]),
        }
    return plan


def plan_untags(entries, ledger, state):
    """Split the ledger ({tmdb_id: [collection keys]}) into (untag, keep) given this run's entries.

    keep is the new ledger for still-tagged movies. Movies no longer tagged, or no longer in Radarr, drop out of the ledger."""
    recorded = {entry.key for entry in entries if not entry.blocked}
    listing = {}
    for entry in entries:
        for _id in entry.on_list | set(entry.missing):
            listing.setdefault(_id, set()).add(entry.key)
    untag = []
    keep = {}
    for _id, colls in sorted(ledger.items()):
        if not state.get(_id, (False, False))[1]:
            continue
        if _id in listing:
            keep[_id] = sorted({c for c in colls if c not in recorded} | listing[_id])
        elif all(c in recorded for c in colls):
            untag.append(_id)
        else:
            keep[_id] = sorted(colls)
    return untag, keep


def load_ledger(path, key):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise util.Failed(f"Stream Ledger Error: cannot read {path}: {e}")
    return {int(_id): list(colls) for _id, colls in data.get(key, {}).items()}


def save_ledger(path, key, ledger):
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    data[key] = {str(_id): colls for _id, colls in sorted(ledger.items())}
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def notify(url, sleep=time.sleep):
    """One fire-and-forget POST {} to wake the bridge. A connection failure is retried once; nothing here raises."""
    for attempt in (1, 2):
        try:
            response = requests.post(url, json={}, timeout=NOTIFY_TIMEOUT)
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == 1:
                logger.info(f"Stream Notify: no answer ({type(e).__name__}); retrying once in {NOTIFY_RETRY_DELAY}s")
                sleep(NOTIFY_RETRY_DELAY)
                continue
            logger.warning(f"Stream Notify: no answer after a retry ({type(e).__name__}); the bridge will pick the tags up on its own schedule")
            return False
        except requests.RequestException as e:
            logger.warning(f"Stream Notify: request failed ({type(e).__name__})")
            return False
        if response.status_code >= 400:
            logger.warning(f"Stream Notify: the bridge answered HTTP {response.status_code}")
            return False
        logger.info(f"Stream Notify: the bridge answered HTTP {response.status_code}")
        return True
    return False


def finish(pool, default_dir, dry_run=False, today=None, sleep=time.sleep):
    """Tag (or, in a dry run, only report) every group's stream quota. Never raises."""
    if pool is None or not pool.groups:
        return
    today = today or date.today()
    for group in pool.groups.values():
        try:
            _run_group(group, default_dir, dry_run, today, sleep)
        except Exception as e:  # the stream fill must never fail the run
            logger.stacktrace()
            logger.error(f"Stream Fill ({group.tag}): stopped ({type(e).__name__}: {e})")


def _run_group(group, default_dir, dry_run, today, sleep):
    radarr = group.radarr
    key = radarr_key(radarr.url)
    ledger_path = os.path.join(default_dir, LEDGER_FILE)
    logger.info("")
    logger.separator(f"Stream Fill ({group.tag}){' Dry Run' if dry_run else ''}", space=False, border=False)
    state = radarr.stream_state(group.tag)
    plan = plan_streams(group.entries, state, group.limit, today)
    titles = {}
    for entry in group.entries:
        titles.update(entry.missing)

    logger.info("")
    for entry in sorted(group.entries, key=lambda e: e.key):
        c = plan.per_collection[entry.key]
        if c["missing"]:
            logger.info(f"Stream Fill | {entry.key} | {c['missing']} missing, {c['streaming']} streaming, {c['chosen']} new, {c['deferred']} deferred, {c['skipped']} skipped")
    candidates = len(plan.ordered) + len(plan.deferred)
    logger.info("")
    logger.info(f"Stream Fill ({group.tag}): {candidates} to stream across {len(group.entries)} collections, limit {group.limit} this run: {len(plan.ordered)} now, {len(plan.deferred)} deferred to later runs")
    logger.info(f"Stream Fill ({group.tag}): {len(plan.streaming)} already streaming, {len(plan.has_file)} have a file in Radarr, {len(plan.unreleased)} unreleased or undated")

    try:
        ledger = load_ledger(ledger_path, key)
        untag, keep = plan_untags(group.entries, ledger, state)
    except (util.Failed, OSError, ValueError) as e:
        logger.error(f"{e}; removing no stream tags this run")
        ledger, untag, keep = None, [], {}

    if dry_run:
        logger.info("")
        for i, (_id, tier) in enumerate(plan.ordered, 1):
            logger.info(f"Stream Dry Run | {i:>4} | {_id:<8} | {TIER_NAMES[tier]} | {titles.get(_id, '')}")
        if untag:
            logger.info(f"Stream Dry Run: would untag {len(untag)}: {untag}")
        report = {
            "tag": group.tag,
            "limit": group.limit,
            "candidates": candidates,
            "ordered": [{"tmdb_id": _id, "tier": tier, "title": titles.get(_id, "")} for _id, tier in plan.ordered],
            "deferred": len(plan.deferred),
            "already_streaming": len(plan.streaming),
            "has_file": len(plan.has_file),
            "unreleased": len(plan.unreleased),
            "would_untag": untag,
            "per_collection": plan.per_collection,
        }
        path = os.path.join(default_dir, DRY_RUN_FILE)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, sort_keys=True)
        logger.info(f"Stream Dry Run: no Radarr changes made; ordered ids written to {path}")
        return

    ordered = [_id for _id, _ in plan.ordered]
    in_radarr = [_id for _id in ordered if _id in state]
    new = [_id for _id in ordered if _id not in state]
    tagged = set()
    if in_radarr:
        tagged.update(radarr.stream_tag_existing(group.tag, in_radarr))
    if new:
        tagged.update(radarr.stream_add(group.tag, new))
    removed = []
    if untag:
        removed = radarr.stream_untag(group.tag, untag)
    logger.info(f"Stream Fill ({group.tag}): tagged {len(tagged)}, untagged {len(removed)}")

    if ledger is not None:
        for _id in tagged:
            keep[_id] = sorted({entry.key for entry in group.entries if _id in entry.missing})
        for _id in untag:
            if _id not in removed:
                keep[_id] = ledger[_id]
        save_ledger(ledger_path, key, keep)

    if (tagged or removed) and group.notify_urls:
        for url in group.notify_urls:
            notify(url, sleep=sleep)
