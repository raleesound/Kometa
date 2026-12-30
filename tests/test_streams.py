"""Stream-only fill: ordered run quota, ledger-scoped untagging, the hasFile guard, dry run, the bridge wake-up POST and the Plex-ignored path."""

from __future__ import annotations

import json
import random
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

import modules.builder  # noqa: F401
from modules import streams
from modules.builder import CollectionBuilder
from modules.media_server import PlexMediaServer
from modules.mediabrowser import EmbyMediaServer, JellyfinMediaServer
from modules.util import BuilderValidationError, CollectionNotFound
from tests.conftest import FakeLogger

TODAY = date(2026, 12, 6)
PAST = datetime(2001, 1, 1)
TAG = "stream-only"
TAG_ID = 64


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    log = FakeLogger()
    for module in ("modules.streams", "modules.radarr", "modules.builder"):
        monkeypatch.setattr(f"{module}.logger", log)
    return log


def entry(name, missing, on_list=(), blocked=False, release=None):
    """missing: iterable of tmdb ids, all released unless ``release`` says otherwise."""
    missing = {i: f"T{i}" for i in missing}
    release = {i: PAST for i in missing} | (release or {})
    return streams.Entry(f"Movies/{name}", missing, release, set(on_list) | set(missing), blocked)


def ids(plan):
    return [i for i, _ in plan.ordered]


class TestOrdering:
    def test_whole_collections_fewest_missing_first(self):
        entries = [entry("Big", [1, 2, 3, 4]), entry("One", [10]), entry("Two", [20, 21])]
        plan = streams.plan_streams(entries, {}, 3, TODAY)
        assert plan.ordered == [(10, 1), (20, 1), (21, 1)]
        assert plan.deferred == [1, 2, 3, 4]

    def test_a_collection_that_does_not_fit_stops_the_completion_tier(self):
        # Three left: One (1) fits, Three (3) does not fit in the remaining 2, so the shared/rest tiers fill the rest.
        entries = [entry("One", [10]), entry("Three", [30, 31, 32]), entry("Other", [40, 41, 30])]
        plan = streams.plan_streams(entries, {}, 3, TODAY)
        assert plan.ordered[0] == (10, 1)
        # 30 sits in two collections, so it comes before the single-collection titles
        assert plan.ordered[1] == (30, 2)
        assert len(plan.ordered) == 3 and len(plan.deferred) == 3

    def test_shared_titles_by_collection_count_then_rest_by_smallest_list(self):
        entries = [
            entry("A", [1, 2, 3, 100], on_list=range(1000, 1050)),
            entry("B", [2, 4, 5, 200], on_list=range(2000, 2040)),
            entry("C", [1, 300], on_list=range(3000, 3005)),
        ]
        plan = streams.plan_streams(entries, {}, 4, TODAY)
        # C (2 left) is completed first; then A needs 3 and B needs 4, neither fits the 2 left
        assert plan.ordered[:2] == [(1, 1), (300, 1)]
        # 2 sits in A and B; then single-collection titles from the smaller list (B: 44) before A (54)
        assert plan.ordered[2:] == [(2, 2), (4, 3)]
        assert plan.deferred == [5, 200, 3, 100]

    def test_completing_a_collection_shrinks_the_others(self):
        # Taking Small completes 1 for Big too, so Big then needs only 2 and fits.
        entries = [entry("Big", [1, 2, 3]), entry("Small", [1])]
        plan = streams.plan_streams(entries, {}, 3, TODAY)
        assert ids(plan) == [1, 2, 3]
        assert {t for _, t in plan.ordered} == {1}

    def test_order_is_deterministic(self):
        rng = random.Random(7)
        entries = [entry(f"C{n}", rng.sample(range(1, 200), rng.randint(1, 30)), on_list=range(n)) for n in range(40)]
        first = streams.plan_streams(entries, {}, 120, TODAY)
        for _ in range(5):
            rng.shuffle(entries)
            again = streams.plan_streams(entries, {}, 120, TODAY)
            assert again.ordered == first.ordered and again.deferred == first.deferred

    def test_limit_is_one_total_across_collections(self):
        entries = [entry(f"C{n}", [n * 10, n * 10 + 1]) for n in range(1, 11)]
        plan = streams.plan_streams(entries, {}, 7, TODAY)
        assert len(plan.ordered) == 7
        assert len(plan.deferred) == 13

    def test_zero_limit_streams_nothing_new(self):
        plan = streams.plan_streams([entry("A", [1, 2])], {}, 0, TODAY)
        assert plan.ordered == [] and plan.deferred == [1, 2]

    def test_unreleased_undated_has_file_and_already_tagged_are_skipped(self):
        e = entry("A", [1, 2, 3, 4, 5], release={2: datetime(2027, 3, 1), 3: None})
        state = {4: (True, False), 5: (False, True)}
        plan = streams.plan_streams([e], state, 10, TODAY)
        assert ids(plan) == [1]
        assert plan.unreleased == {2, 3}
        assert plan.has_file == {4}
        assert plan.streaming == {5}
        assert plan.per_collection["Movies/A"] == {"missing": 5, "streaming": 1, "chosen": 1, "deferred": 0, "skipped": 3}

    def test_released_today_counts(self):
        assert streams.released(date(2026, 12, 6), TODAY)
        assert streams.released(datetime(2026, 12, 6, 23, 0), TODAY)
        assert not streams.released(date(2026, 12, 7), TODAY)


class TestUntag:
    def test_untags_only_ledger_movies_that_left_every_list(self):
        entries = [entry("A", [1], on_list=[2])]
        ledger = {2: ["Movies/A"], 3: ["Movies/A"]}
        state = {2: (False, True), 3: (False, True), 9: (False, True)}  # 9 is tagged by someone else: never ours to remove
        untag, keep = streams.plan_untags(entries, ledger, state)
        assert untag == [3]
        assert keep == {2: ["Movies/A"]}

    def test_a_collection_that_did_not_run_holds_its_tags(self):
        entries = [entry("A", [1])]
        untag, keep = streams.plan_untags(entries, {5: ["Movies/A", "Movies/Gone"]}, {5: (False, True)})
        assert untag == []
        assert keep == {5: ["Movies/A", "Movies/Gone"]}

    def test_a_blocked_collection_holds_its_tags(self):
        entries = [entry("A", [], blocked=True)]
        untag, keep = streams.plan_untags(entries, {5: ["Movies/A"]}, {5: (False, True)})
        assert untag == [] and keep == {5: ["Movies/A"]}

    def test_a_streamed_movie_now_found_in_the_library_keeps_its_tag(self):
        # The stream made it appear in Jellyfin, so it is no longer missing but still on the list: no untag/retag churn.
        entries = [entry("A", [], on_list=[5])]
        untag, keep = streams.plan_untags(entries, {5: ["Movies/A"]}, {5: (False, True)})
        assert untag == [] and keep == {5: ["Movies/A"]}

    def test_movies_no_longer_tagged_or_gone_drop_out_of_the_ledger(self):
        untag, keep = streams.plan_untags([entry("A", [])], {5: ["Movies/A"], 6: ["Movies/A"]}, {5: (False, False)})
        assert untag == [] and keep == {}


def _radarr(movies, url="http://radarr:7878", limit=25, notify=None):
    from modules.radarr import Radarr

    r = Radarr.__new__(Radarr)
    r.url = url
    r.stream_tag = TAG
    r.stream_limit = limit
    r.stream_notify_url = notify
    r.root_folder_path = "/movies"
    r.quality_profile = "HD"
    r.availability = "announced"
    r.api = MagicMock()
    r.api.all_tags.return_value = [SimpleNamespace(id=TAG_ID, label=TAG), SimpleNamespace(id=1, label="other")]
    r.api.all_movies.return_value = movies
    r.api.get_movie.side_effect = lambda tmdb_id: SimpleNamespace(tmdbId=tmdb_id, title=f"T{tmdb_id}")
    r.api.add_multiple_movies.side_effect = lambda movies, *a, **k: (list(movies), [], [], [])
    r.api.edit_multiple_movies.side_effect = lambda ids, **k: ([SimpleNamespace(tmdbId=i, title=f"T{i}", tags=[]) for i in ids], [])
    return r


def _movie(tmdb_id, tagged=False, has_file=False):
    return SimpleNamespace(tmdbId=tmdb_id, title=f"T{tmdb_id}", hasFile=has_file, tagsIds=[TAG_ID] if tagged else [1])


def _pool(radarr, *entries_):
    pool = streams.StreamPool()
    library = SimpleNamespace(name="Movies", Radarr=radarr)
    for name, missing, on_list, blocked in entries_:
        pool.record(library, name, [(f"T{i}", i) for i in missing], {i: PAST for i in missing}, on_list, blocked)
    return pool


def _ledger_json(radarr, tagged=None, pending=None, failed=None):
    section = {
        "tagged": {str(i): c for i, c in (tagged or {}).items()},
        "pending": {str(i): c for i, c in (pending or {}).items()},
        "failed": {str(i): f for i, f in (failed or {}).items()},
    }
    return json.dumps({streams.radarr_key(radarr.url, TAG): section})


def _section(path, radarr):
    return json.loads(path.read_text())[streams.radarr_key(radarr.url, TAG)]


def _writes(radarr):
    return radarr.api.add_multiple_movies.call_args_list + radarr.api.edit_multiple_movies.call_args_list + radarr.api.delete_multiple_movies.call_args_list


class TestFinish:
    def test_tags_existing_and_adds_new_unmonitored_without_search(self, tmp_path, monkeypatch):
        post = MagicMock()
        monkeypatch.setattr(streams.requests, "post", post)
        r = _radarr([_movie(1), _movie(2, has_file=True)])
        streams.finish(_pool(r, ("A", [1, 2, 3], [], False)), str(tmp_path), today=TODAY)
        r.api.edit_multiple_movies.assert_called_once_with([1], tags=[TAG], apply_tags="add", per_request=100)
        args = r.api.add_multiple_movies.call_args.args
        assert [m.tmdbId for m in args[0]] == [3]
        assert args[1:] == ("/movies", "HD", False, False, "announced", [TAG])
        ledger = json.loads((tmp_path / streams.LEDGER_FILE).read_text())
        assert ledger[streams.radarr_key(r.url, TAG)] == {"tagged": {"1": ["Movies/A"], "3": ["Movies/A"]}, "pending": {}, "failed": {}}
        post.assert_not_called()  # no stream_notify_url

    def test_never_tags_more_than_the_limit(self, tmp_path):
        r = _radarr([], limit=2)
        streams.finish(_pool(r, ("A", [1, 2], [], False), ("B", [3, 4, 5], [], False)), str(tmp_path), today=TODAY)
        assert [m.tmdbId for m in r.api.add_multiple_movies.call_args.args[0]] == [1, 2]

    def test_untags_what_left_and_never_deletes(self, tmp_path):
        r = _radarr([_movie(7, tagged=True), _movie(8, tagged=True)])
        path = tmp_path / streams.LEDGER_FILE
        path.write_text(_ledger_json(r, {7: ["Movies/A"]}))
        streams.finish(_pool(r, ("A", [], [], False)), str(tmp_path), today=TODAY)
        r.api.edit_multiple_movies.assert_called_once_with([7], tags=[TAG], apply_tags="remove", per_request=100)
        r.api.delete_multiple_movies.assert_not_called()
        assert json.loads(path.read_text())[streams.radarr_key(r.url, TAG)]["tagged"] == {}

    def test_dry_run_makes_no_radarr_writes_and_reports_the_order(self, tmp_path, monkeypatch):
        post = MagicMock()
        monkeypatch.setattr(streams.requests, "post", post)
        r = _radarr([_movie(7, tagged=True)], notify="http://bridge.example/wake")
        (tmp_path / streams.LEDGER_FILE).write_text(_ledger_json(r, {7: ["Movies/A"]}))
        streams.finish(_pool(r, ("A", [1, 2, 3], [], False), ("B", [4], [], False)), str(tmp_path), dry_run=True, today=TODAY)
        assert _writes(r) == []
        r.api.get_movie.assert_not_called()
        post.assert_not_called()
        report = json.loads((tmp_path / streams.DRY_RUN_FILE).read_text())
        assert [o["tmdb_id"] for o in report["ordered"]] == [4, 1, 2, 3]
        assert report["candidates"] == 4 and report["deferred"] == 0 and report["would_untag"] == [7]
        # the ledger is untouched by a dry run
        assert json.loads((tmp_path / streams.LEDGER_FILE).read_text()) == json.loads(_ledger_json(r, {7: ["Movies/A"]}))

    def test_wakes_the_bridge_once_when_tags_changed(self, tmp_path, monkeypatch):
        post = MagicMock(return_value=SimpleNamespace(status_code=202))
        monkeypatch.setattr(streams.requests, "post", post)
        r = _radarr([], notify="http://bridge.example/wake")
        pool = _pool(r, ("A", [1], [], False), ("B", [2], [], False))
        streams.finish(pool, str(tmp_path), today=TODAY)
        post.assert_called_once_with("http://bridge.example/wake", json={}, timeout=5)

    def test_no_wake_when_nothing_changed(self, tmp_path, monkeypatch):
        post = MagicMock()
        monkeypatch.setattr(streams.requests, "post", post)
        r = _radarr([_movie(1, tagged=True)], notify="http://bridge.example/wake")
        streams.finish(_pool(r, ("A", [1], [], False)), str(tmp_path), today=TODAY)
        post.assert_not_called()

    def test_a_radarr_failure_never_fails_the_run(self, tmp_path, _quiet):
        r = _radarr([])
        r.api.all_movies.side_effect = RuntimeError("radarr down")
        streams.finish(_pool(r, ("A", [1], [], False)), str(tmp_path), today=TODAY)
        assert any("radarr down" in m for m in _quiet.error_messages)

    def test_an_unreadable_ledger_tags_and_untags_nothing(self, tmp_path, _quiet):
        (tmp_path / streams.LEDGER_FILE).write_text("{not json")
        r = _radarr([_movie(7, tagged=True)])
        streams.finish(_pool(r, ("A", [1], [], False)), str(tmp_path), today=TODAY)
        assert _writes(r) == []
        assert any("Stream Ledger Error" in m for m in _quiet.error_messages)
        assert (tmp_path / streams.LEDGER_FILE).read_text() == "{not json"

    def test_an_empty_ledger_file_is_unreadable_too(self, tmp_path):
        (tmp_path / streams.LEDGER_FILE).write_text("")
        r = _radarr([])
        streams.finish(_pool(r, ("A", [1], [], False)), str(tmp_path), today=TODAY)
        assert _writes(r) == []

    def test_save_never_overwrites_a_corrupt_ledger_silently(self, tmp_path, _quiet):
        path = tmp_path / streams.LEDGER_FILE
        path.write_text("{oops")
        streams.save_ledger(str(path), "k", streams.Ledger(tagged={1: ["Movies/A"]}))
        assert json.loads(path.read_text())["k"]["tagged"] == {"1": ["Movies/A"]}
        aside = [p for p in tmp_path.iterdir() if ".corrupt-" in p.name]
        assert len(aside) == 1 and aside[0].read_text() == "{oops"
        assert any("corrupt" in m for m in _quiet.error_messages)
        assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []

    def test_the_ledger_key_includes_the_tag(self):
        assert streams.radarr_key("http://r", "stream-only") != streams.radarr_key("http://r", "other")
        assert streams.radarr_key("http://r/", "Stream-Only") == streams.radarr_key("http://r", "stream-only")

    def test_intent_is_saved_before_the_radarr_write(self, tmp_path):
        r = _radarr([])
        path = tmp_path / streams.LEDGER_FILE
        seen = {}

        def add(movies, *a, **k):
            seen["pending"] = _section(path, r)["pending"]
            return list(movies), [], [], []

        r.api.add_multiple_movies.side_effect = add
        streams.finish(_pool(r, ("A", [1, 2], [], False)), str(tmp_path), today=TODAY)
        assert seen["pending"] == {"1": ["Movies/A"], "2": ["Movies/A"]}
        assert _section(path, r)["pending"] == {}

    def test_a_crash_mid_write_keeps_pending_and_still_wakes_the_bridge(self, tmp_path, monkeypatch):
        post = MagicMock(return_value=SimpleNamespace(status_code=202))
        monkeypatch.setattr(streams.requests, "post", post)
        r = _radarr([], notify="http://bridge.example/wake")
        r.api.add_multiple_movies.side_effect = RuntimeError("boom")
        streams.finish(_pool(r, ("A", [1], [], False)), str(tmp_path), today=TODAY)
        assert _section(tmp_path / streams.LEDGER_FILE, r)["pending"] == {"1": ["Movies/A"]}
        post.assert_called_once()

    def test_next_run_adopts_pending_ids_that_carry_the_tag_and_drops_the_rest(self, tmp_path):
        r = _radarr([_movie(1, tagged=True), _movie(2)])
        path = tmp_path / streams.LEDGER_FILE
        path.write_text(_ledger_json(r, pending={1: ["Movies/A"], 2: ["Movies/A"]}))
        streams.finish(_pool(r, ("A", [1], [], False)), str(tmp_path), today=TODAY)
        section = _section(path, r)
        assert section["tagged"] == {"1": ["Movies/A"]} and section["pending"] == {}

    def test_untagged_orphans_are_warned_about_never_adopted_or_untagged(self, tmp_path, _quiet):
        r = _radarr([_movie(5, tagged=True), _movie(6, tagged=True, has_file=True)])
        streams.finish(_pool(r, ("A", [5, 6], [], False)), str(tmp_path), today=TODAY)
        assert any("1 movie(s)" in m and "[5]" in m for m in _quiet.warning_messages)
        assert _writes(r) == []
        assert _section(tmp_path / streams.LEDGER_FILE, r)["tagged"] == {}


class TestFailures:
    def test_failed_titles_do_not_spend_quota_and_are_topped_up(self, tmp_path):
        r = _radarr([], limit=3)
        calls = []

        def add(movies, *a, **k):
            calls.append([m.tmdbId for m in movies])
            bad = [m for m in movies if m.tmdbId in (1, 2)]
            return [m for m in movies if m not in bad], [], bad, []

        r.api.add_multiple_movies.side_effect = add
        streams.finish(_pool(r, ("A", [1, 2, 3, 4, 5, 6], [], False)), str(tmp_path), today=TODAY)
        section = _section(tmp_path / streams.LEDGER_FILE, r)
        assert sorted(section["tagged"]) == ["3", "4", "5"]
        assert sorted(section["failed"]) == ["1", "2"]
        assert section["failed"]["1"] == {"reason": "rejected by Radarr", "first_failed": "2026-12-06", "last_failed": "2026-12-06"}
        assert len(calls) == 2

    def test_lookup_and_excluded_failures_are_recorded_with_reasons(self, tmp_path):
        from arrapi import ArrException

        r = _radarr([], limit=2)

        def get(tmdb_id):
            if tmdb_id == 1:
                raise ArrException("nope")
            return SimpleNamespace(tmdbId=tmdb_id, title=f"T{tmdb_id}")

        r.api.get_movie.side_effect = get
        r.api.add_multiple_movies.side_effect = lambda movies, *a, **k: ([m for m in movies if m.tmdbId != 2], [], [], [2] if any(m.tmdbId == 2 for m in movies) else [])
        streams.finish(_pool(r, ("A", [1, 2, 3, 4], [], False)), str(tmp_path), today=TODAY)
        section = _section(tmp_path / streams.LEDGER_FILE, r)
        assert sorted(section["tagged"]) == ["3", "4"]
        assert section["failed"]["1"]["reason"].startswith("lookup failed")
        assert section["failed"]["2"]["reason"] == "on Radarr's exclusion list"

    def test_failures_are_skipped_for_seven_days_then_retried(self, tmp_path):
        r = _radarr([], limit=1)
        path = tmp_path / streams.LEDGER_FILE
        failed = {1: {"reason": "x", "first_failed": "2026-12-01", "last_failed": "2026-12-01"}}
        path.write_text(_ledger_json(r, failed=failed))
        streams.finish(_pool(r, ("A", [1, 2], [], False)), str(tmp_path), today=TODAY)
        assert [m.tmdbId for m in r.api.add_multiple_movies.call_args.args[0]] == [2]  # 5 days: still backing off
        r2 = _radarr([], limit=1)
        failed = {1: {"reason": "x", "first_failed": "2026-11-20", "last_failed": "2026-11-29"}}
        path.write_text(_ledger_json(r2, failed=failed))
        streams.finish(_pool(r2, ("A", [1, 2], [], False)), str(tmp_path), today=TODAY)
        assert [m.tmdbId for m in r2.api.add_multiple_movies.call_args.args[0]] == [1]  # 7 days: retried
        assert "1" not in _section(path, r2)["failed"]

    def test_planner_skips_backoff_ids_without_spending_quota(self):
        plan = streams.plan_streams([entry("A", [1, 2, 3])], {}, 2, TODAY, skip={1})
        assert ids(plan) == [2, 3] and plan.backoff == {1}


class TestChunking:
    def test_250_ids_are_edited_in_chunks_of_100_and_all_ledgered(self, tmp_path):
        r = _radarr([_movie(i) for i in range(1, 251)], limit=480)
        streams.finish(_pool(r, ("A", range(1, 251), [], False)), str(tmp_path), today=TODAY)
        sizes = [len(c.args[0]) for c in r.api.edit_multiple_movies.call_args_list]
        assert sizes == [100, 100, 50]
        assert len(_section(tmp_path / streams.LEDGER_FILE, r)["tagged"]) == 250

    def test_250_new_movies_are_added_in_chunks_of_100(self, tmp_path):
        r = _radarr([], limit=480)
        streams.finish(_pool(r, ("A", range(1, 251), [], False)), str(tmp_path), today=TODAY)
        assert [len(c.args[0]) for c in r.api.add_multiple_movies.call_args_list] == [100, 100, 50]
        assert len(_section(tmp_path / streams.LEDGER_FILE, r)["tagged"]) == 250

    def test_250_untags_are_chunked_and_all_removed(self, tmp_path):
        r = _radarr([_movie(i, tagged=True) for i in range(1, 251)])
        path = tmp_path / streams.LEDGER_FILE
        path.write_text(_ledger_json(r, {i: ["Movies/A"] for i in range(1, 251)}))
        streams.finish(_pool(r, ("A", [], [], False)), str(tmp_path), today=TODAY)
        assert [len(c.args[0]) for c in r.api.edit_multiple_movies.call_args_list] == [100, 100, 50]
        assert _section(path, r)["tagged"] == {}

    def test_libraries_on_one_radarr_share_the_limit(self, tmp_path):
        r1 = _radarr([], limit=3)
        r2 = _radarr([], limit=3)
        pool = streams.StreamPool()
        pool.record(SimpleNamespace(name="Movies", Radarr=r1), "A", [("a", 1), ("b", 2)], {1: PAST, 2: PAST}, [])
        pool.record(SimpleNamespace(name="Kids", Radarr=r2), "B", [("c", 3), ("d", 4)], {3: PAST, 4: PAST}, [])
        assert len(pool.groups) == 1
        streams.finish(pool, str(tmp_path), today=TODAY)
        assert len(r1.api.add_multiple_movies.call_args.args[0]) == 3


class TestNotify:
    def test_success(self, monkeypatch):
        post = MagicMock(return_value=SimpleNamespace(status_code=202))
        monkeypatch.setattr(streams.requests, "post", post)
        assert streams.notify("http://bridge/wake", sleep=MagicMock()) is True
        post.assert_called_once()

    def test_connection_failure_retries_once_then_succeeds(self, monkeypatch):
        post = MagicMock(side_effect=[requests.ConnectionError("refused"), SimpleNamespace(status_code=202)])
        monkeypatch.setattr(streams.requests, "post", post)
        sleep = MagicMock()
        assert streams.notify("http://bridge/wake", sleep=sleep) is True
        assert post.call_count == 2
        sleep.assert_called_once_with(streams.NOTIFY_RETRY_DELAY)

    def test_two_connection_failures_log_and_move_on(self, monkeypatch, _quiet):
        post = MagicMock(side_effect=requests.Timeout("slow"))
        monkeypatch.setattr(streams.requests, "post", post)
        assert streams.notify("http://bridge/wake", sleep=MagicMock()) is False
        assert post.call_count == 2
        assert _quiet.warning_messages

    def test_an_http_error_is_not_retried(self, monkeypatch, _quiet):
        post = MagicMock(return_value=SimpleNamespace(status_code=500))
        monkeypatch.setattr(streams.requests, "post", post)
        assert streams.notify("http://bridge/wake", sleep=MagicMock()) is False
        post.assert_called_once()
        assert "HTTP 500" in _quiet.warning_messages[0]


def _server(cls):
    return cls.__new__(cls)


def _builder(server, add_missing=False, library_skip=False, **attrs):
    b = CollectionBuilder.__new__(CollectionBuilder)
    b.name = "Picks"
    b.Type = "Collection"
    b.playlist = False
    b.smart_url = None
    b.collectionless = False
    b.exhaustive = False
    b.radarr_details = {"add_missing": add_missing}
    radarr = SimpleNamespace(skip_streams=library_skip)
    b.library = SimpleNamespace(is_movie=True, Radarr=radarr, server=server, name="Movies")
    for key, value in attrs.items():
        setattr(b, key, value)
    return b


class TestApplies:
    def test_jellyfin_and_emby_movie_libraries_stream_by_default(self):
        assert _builder(_server(JellyfinMediaServer))._streams_apply() is True
        assert _builder(_server(EmbyMediaServer))._streams_apply() is True

    def test_plex_ignores_it_even_with_skip_streams_set(self):
        b = _builder(_server(PlexMediaServer))
        b.radarr_details["skip_streams"] = False
        assert b._streams_apply() is False
        assert "skip_streams" not in b.radarr_details  # never reaches add_tmdb options

    def test_collection_skip_streams_overrides_the_library(self):
        b = _builder(_server(JellyfinMediaServer))
        b.radarr_details["skip_streams"] = True
        assert b._streams_apply() is False
        b = _builder(_server(JellyfinMediaServer), library_skip=True)
        assert b._streams_apply() is False
        b = _builder(_server(JellyfinMediaServer), library_skip=True)
        b.radarr_details["skip_streams"] = False
        assert b._streams_apply() is True

    def test_add_missing_exhaustive_playlists_and_show_libraries_do_not_stream(self):
        assert _builder(_server(JellyfinMediaServer), add_missing=True)._streams_apply() is False
        assert _builder(_server(JellyfinMediaServer), exhaustive=True)._streams_apply() is False
        assert _builder(_server(JellyfinMediaServer), playlist=True)._streams_apply() is False
        b = _builder(_server(JellyfinMediaServer))
        b.library.is_movie = False
        assert b._streams_apply() is False
        b = _builder(_server(JellyfinMediaServer))
        b.library.Radarr = None
        assert b._streams_apply() is False

    def test_radarr_skip_streams_must_be_a_bool(self):
        b = _builder(_server(JellyfinMediaServer))
        b._radarr("radarr_skip_streams", True)
        assert b.radarr_details["skip_streams"] is True
        with pytest.raises((BuilderValidationError, Exception)):
            b._radarr("radarr_skip_streams", "sometimes")

    def test_record_streams_hands_the_run_pool_the_collection(self):
        pool = streams.StreamPool()
        radarr = _radarr([])
        b = _builder(_server(JellyfinMediaServer), streams=True, do_missing=True, budget_blockers=[], stream_missing=[("T1", 1)], stream_release={1: PAST})
        b.library.Radarr = radarr
        b.config = SimpleNamespace(stream_pool=pool)
        b._list_ids = lambda is_movie: {1, 2}
        b.record_streams()
        (group,) = pool.groups.values()
        assert group.entries[0].key == "Movies/Picks" and group.entries[0].on_list == {1, 2}

    def test_no_missing_runs_record_nothing(self):
        pool = streams.StreamPool()
        b = _builder(_server(JellyfinMediaServer), streams=True, do_missing=False, budget_blockers=[], stream_missing=[], stream_release={})
        b.config = SimpleNamespace(stream_pool=pool)
        b.record_streams()
        assert pool.groups == {}


class TestWiring:
    @staticmethod
    def _source(name):
        import ast
        import pathlib

        tree = ast.parse((pathlib.Path(__file__).resolve().parent.parent / "kometa.py").read_text(encoding="utf-8"))
        return next(ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)

    def test_the_run_opens_one_pool_and_tags_once_after_every_library(self):
        source = self._source("run_libraries")
        assert "config.stream_pool = None if config.run_items else streams.StreamPool()" in source
        assert "streams.finish(config.stream_pool, config.default_dir, dry_run=config.stream_dry_run)" in source
        assert source.index("for library in config.libraries") < source.index("streams.finish(")

    def test_each_collection_records_before_exhaustive_runs(self):
        source = self._source("run_collection")
        assert source.index("builder.record_streams()") < source.index("builder.run_exhaustive(")


class TestStreamOnly:
    """radarr stream_only: a Radarr shared with another media server's collection files never acquires from this one."""

    def _b(self, stream_only, **details):
        b = _builder(_server(JellyfinMediaServer))
        b.library.Radarr = SimpleNamespace(skip_streams=False, stream_only=stream_only)
        b.radarr_details = {"add_missing": False, "add_existing": False, "upgrade_existing": False, "monitor_existing": False, **details}
        b.item_details = {}
        return b

    def test_collection_add_missing_is_ignored_and_the_collection_streams(self):
        b = self._b(True, add_missing=True, add_existing=True, upgrade_existing=True, monitor_existing=True)
        b.item_details["item_radarr_tag"] = ["adventure-sports"]
        b._apply_stream_only()
        assert not any(b.radarr_details[k] for k in ("add_missing", "add_existing", "upgrade_existing", "monitor_existing"))
        assert "item_radarr_tag" not in b.item_details
        assert b._streams_apply() is True

    def test_drip_and_exhaustive_are_dropped(self):
        b = self._b(True, add_missing=True, add_missing_initial=5, add_missing_per_week=2, add_missing_ledger_tag="t")
        b.exhaustive = True
        b._apply_stream_only()
        assert not {"add_missing_initial", "add_missing_per_week", "add_missing_ledger_tag"} & set(b.radarr_details)
        assert b.exhaustive is False and b._streams_apply() is True

    def test_without_stream_only_nothing_changes(self):
        b = self._b(False, add_missing=True)
        b.item_details["item_radarr_tag"] = ["x"]
        b._apply_stream_only()
        assert b.radarr_details["add_missing"] is True and "item_radarr_tag" in b.item_details
        assert b._streams_apply() is False

    def test_collection_skip_streams_still_opts_out(self):
        b = self._b(True, add_missing=True, skip_streams=True)
        b._apply_stream_only()
        assert b.radarr_details["add_missing"] is False
        assert b._streams_apply() is False


class TestBuilderInitWiring:
    """Sync 58a31784: upstream #4071 added Lidarr add_missing in the same spot as the fork's stream-only hooks in
    CollectionBuilder.__init__. Built through the real __init__ so both terms of do_missing stay wired."""

    @staticmethod
    def _library(server, is_music=False, radarr=True, lidarr=None):
        library = MagicMock()
        library.server = server
        library.is_movie = not is_music
        library.is_show = False
        library.is_music = is_music
        library.type = "Artist" if is_music else "Movie"
        library.mass_collection_mode = None
        library.minimum_items = 1
        library.collection_order = "release"
        library.default_collection_order = "release"
        library.sync_mode = "sync"
        library.show_missing = False
        library.show_missing_assets = False
        library.save_report = False
        arr_flags = {"add_missing": False, "add_existing": False, "upgrade_existing": False, "monitor_existing": False}
        library.Radarr = SimpleNamespace(skip_streams=False, stream_only=False, **arr_flags) if radarr and not is_music else None
        library.Sonarr = None
        library.Lidarr = lidarr
        library.split.side_effect = lambda key: (key, "", key)
        library.get_collection.side_effect = CollectionNotFound("Collection not found")
        return library

    @staticmethod
    def _config():
        config = MagicMock()
        config.no_report = False
        config.no_missing = False
        config.show_missing = False
        config.save_report = False
        config.Seerr = None
        return config

    def test_stream_fill_alone_turns_on_missing_on_jellyfin(self):
        b = CollectionBuilder(self._config(), MagicMock(), "Picks", {"library_all": True}, library=self._library(_server(JellyfinMediaServer)))
        assert b.streams is True
        assert b.lidarr_details["add_missing"] is False
        assert b.do_missing is True

    def test_plex_movie_collection_without_missing_options_skips_missing(self):
        b = CollectionBuilder(self._config(), MagicMock(), "Picks", {"library_all": True}, library=self._library(_server(PlexMediaServer)))
        assert b.streams is False
        assert b.do_missing is False

    def test_lidarr_add_missing_still_turns_on_missing_on_a_jellyfin_music_library(self):
        lidarr = SimpleNamespace(add_missing=True, add_albums=MagicMock())
        library = self._library(_server(JellyfinMediaServer), is_music=True, lidarr=lidarr)
        b = CollectionBuilder(self._config(), MagicMock(), "Albums", {"builder_level": "album", "library_all": True}, library=library)
        assert b.streams is False
        assert b.lidarr_details["add_missing"] is True
        assert b.do_missing is True
