"""Tests for modules/plex_pacer.py, the choke point that paces every mutating Plex request.

No network: requests go to a fake transport adapter mounted on a real requests.Session, and time is a fake
clock that the adapter and the pacer's sleep both advance, so every assertion is deterministic.
"""

from __future__ import annotations

import ast
import pathlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from plexapi.collection import Collection
from plexapi.server import PlexServer
from requests.adapters import BaseAdapter
from requests.exceptions import ReadTimeout

from modules import plex_pacer
from modules.plex_pacer import MAX_BACKOFF_LEVEL, MAX_GAP, PlexWritePacer

PLEX = "http://plex.local:32400"
ROOT_XML = b'<MediaContainer size="0" friendlyName="Test" machineIdentifier="abc" version="1.41.0" platform="Linux" platformVersion="6" myPlexSubscription="1"/>'


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(round(seconds, 6))
        self.now += seconds


class FakeAdapter(BaseAdapter):
    """Answers every request instantly in wall time, advancing the fake clock by the configured duration."""

    def __init__(self, clock, duration=0.1, status=200, body=b"<MediaContainer/>"):
        super().__init__()
        self.clock = clock
        self.duration = duration
        self.status = status
        self.body = body
        self.raise_timeout = False
        self.sent = []

    def send(self, request, **kwargs):
        self.sent.append((request.method, request.url, round(self.clock.now, 6)))
        self.clock.now += self.duration
        if self.raise_timeout:
            raise ReadTimeout("fake timeout")
        response = requests.Response()
        response.status_code = self.status
        response._content = ROOT_XML if request.path_url.split("?")[0] == "/" else self.body
        response.headers["Content-Type"] = "text/xml"
        response.url = request.url
        response.request = request
        return response

    def close(self):
        pass


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def paced(clock):
    """A real requests.Session with a fake transport and the pacer installed for PLEX."""
    session = requests.Session()
    adapter = FakeAdapter(clock)
    # Both schemes: a test that names an https URL must never leave the process (see the module docstring).
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    pacer = plex_pacer.install(session, PLEX)
    pacer._clock = clock
    pacer._sleep = clock.sleep
    return SimpleNamespace(session=session, adapter=adapter, pacer=pacer, clock=clock)


# ═══════════════════════════════════════════════════════════════════════
# Defaults
# ═══════════════════════════════════════════════════════════════════════


def test_defaults_are_on_and_non_zero():
    assert plex_pacer.CONFIG_DEFAULTS == {"write_delay": 1.0, "write_slow_threshold": 1.0, "write_backoff_factor": 2.0}
    pacer = PlexWritePacer()
    assert pacer.enabled
    assert (pacer.write_delay, pacer.write_slow_threshold, pacer.write_backoff_factor) == (1.0, 1.0, 2.0)


def test_zero_delay_and_factor_turn_pacing_off():
    assert not PlexWritePacer(write_delay=0, write_backoff_factor=0).enabled
    assert PlexWritePacer(write_delay=0).enabled


@pytest.mark.parametrize("bad", [-1, "1", None, True])
def test_settings_must_be_non_negative_numbers(bad):
    with pytest.raises(ValueError):
        PlexWritePacer(write_delay=bad)


# ═══════════════════════════════════════════════════════════════════════
# Backoff maths
# ═══════════════════════════════════════════════════════════════════════


def test_fast_write_waits_the_base_delay():
    assert PlexWritePacer().gap_after(0.5) == 1.0


def test_slow_write_waits_a_multiple_of_its_duration():
    pacer = PlexWritePacer()
    assert pacer.gap_after(4.0) == 8.0
    assert pacer.level == 0, "a slow but successful write does not escalate"


def test_slow_write_never_waits_less_than_the_base_delay():
    assert PlexWritePacer(write_delay=5.0, write_backoff_factor=2.0).gap_after(1.5) == 5.0


def test_failures_double_the_gap_and_healthy_writes_halve_it_back():
    pacer = PlexWritePacer()
    assert pacer.gap_after(0.2, failed=True) == 2 * 1.0
    assert pacer.gap_after(0.2, failed=True) == 4 * 1.0
    assert pacer.level == 2
    assert pacer.gap_after(0.2) == 2 * 1.0
    assert pacer.gap_after(0.2) == 1.0
    assert pacer.level == 0


def test_slow_writes_hold_the_backoff_level_instead_of_recovering():
    pacer = PlexWritePacer()
    pacer.gap_after(0.2, failed=True)
    assert pacer.gap_after(2.0) == 2.0 * 2.0 * 2
    assert pacer.level == 1


def test_failed_write_uses_its_duration_when_that_is_larger():
    assert PlexWritePacer().gap_after(10.0, failed=True) == min(MAX_GAP, 10.0 * 2.0 * 2)


def test_backoff_level_and_gap_are_capped():
    pacer = PlexWritePacer()
    for _ in range(MAX_BACKOFF_LEVEL + 5):
        gap = pacer.gap_after(0.1, failed=True)
    assert pacer.level == MAX_BACKOFF_LEVEL
    assert gap == 2**MAX_BACKOFF_LEVEL
    assert pacer.gap_after(120.0, failed=True) == MAX_GAP


def test_zero_threshold_disables_slow_detection():
    assert PlexWritePacer(write_slow_threshold=0).gap_after(30.0) == 1.0


# ═══════════════════════════════════════════════════════════════════════
# The session hook
# ═══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("method", ["put", "post", "delete", "patch"])
def test_every_mutating_method_to_plex_is_paced(paced, method):
    getattr(paced.session, method)(f"{PLEX}/library/collections/1/items/2/move")
    getattr(paced.session, method)(f"{PLEX}/library/collections/1/items/3/move")
    assert paced.pacer.writes == 2
    assert paced.clock.sleeps == [1.0]


@pytest.mark.parametrize("method", ["get", "head", "options"])
def test_reads_are_not_paced(paced, method):
    for _ in range(3):
        getattr(paced.session, method)(f"{PLEX}/library/sections/1/all")
    assert paced.pacer.writes == 0
    assert paced.clock.sleeps == []
    assert len(paced.adapter.sent) == 3


def test_writes_to_other_hosts_on_a_shared_session_are_not_paced(paced):
    for _ in range(3):
        paced.session.post("https://api.themoviedb.org/3/list")
        paced.session.put("http://plex.local:7878/api/v3/movie")
    assert paced.pacer.writes == 0
    assert paced.clock.sleeps == []
    # All six went out, unpaced, through the fake transport, not to the real TMDb API.
    assert [method for method, _, _ in paced.adapter.sent] == ["POST", "PUT"] * 3
    assert paced.adapter.sent[0][1] == "https://api.themoviedb.org/3/list"


def test_reads_between_writes_count_toward_the_gap(paced):
    paced.session.put(f"{PLEX}/a")
    paced.adapter.duration = 0.4
    paced.session.get(f"{PLEX}/b")
    paced.session.get(f"{PLEX}/c")
    paced.session.put(f"{PLEX}/d")
    assert paced.clock.sleeps == [pytest.approx(0.2)]


def test_write_after_a_quiet_spell_does_not_wait(paced):
    paced.session.put(f"{PLEX}/a")
    paced.clock.now += 5
    paced.session.put(f"{PLEX}/b")
    assert paced.clock.sleeps == []


def test_slow_write_stretches_the_next_gap(paced):
    paced.adapter.duration = 3.5
    paced.session.put(f"{PLEX}/library/sections/2/all")
    paced.adapter.duration = 0.1
    paced.session.put(f"{PLEX}/library/sections/2/all")
    assert paced.clock.sleeps == [7.0]
    assert paced.pacer.slow_writes == 1


def test_server_errors_back_off(paced):
    paced.adapter.status = 500
    paced.session.put(f"{PLEX}/a")
    paced.session.put(f"{PLEX}/b")
    paced.adapter.status = 200
    paced.session.put(f"{PLEX}/c")
    paced.session.put(f"{PLEX}/d")
    assert paced.clock.sleeps == [2.0, 4.0, 2.0]
    assert paced.pacer.failed_writes == 2


def test_client_errors_do_not_back_off(paced):
    paced.adapter.status = 404
    paced.session.delete(f"{PLEX}/a")
    paced.session.delete(f"{PLEX}/b")
    assert paced.clock.sleeps == [1.0]


def test_timeouts_back_off_and_still_raise(paced):
    paced.adapter.raise_timeout = True
    with pytest.raises(ReadTimeout):
        paced.session.put(f"{PLEX}/a")
    paced.adapter.raise_timeout = False
    paced.session.put(f"{PLEX}/b")
    assert paced.pacer.failed_writes == 1
    assert paced.clock.sleeps == [2.0]


def test_disabled_pacer_passes_writes_straight_through(paced):
    paced.pacer.configure(write_delay=0, write_slow_threshold=1, write_backoff_factor=0)
    for _ in range(3):
        paced.session.put(f"{PLEX}/a")
    assert paced.clock.sleeps == []
    assert paced.pacer.writes == 0


def test_install_is_idempotent_per_session_and_host(clock):
    session = requests.Session()
    session.mount("http://", FakeAdapter(clock))
    first = plex_pacer.install(session, PLEX)
    wrapped = session.request
    second = plex_pacer.install(session, f"{PLEX}/", write_delay=3.0)
    assert second is first
    assert session.request is wrapped, "a second library on the same session must not wrap it twice"
    assert first.write_delay == 3.0
    assert plex_pacer.pacer_for(session, f"{PLEX}/library") is first
    assert plex_pacer.pacer_for(session, "http://other:32400/") is None


def test_each_plex_server_gets_its_own_pacer(clock):
    session = requests.Session()
    session.mount("http://", FakeAdapter(clock))
    one = plex_pacer.install(session, PLEX)
    two = plex_pacer.install(session, "http://plex2.local:32400")
    assert one is not two


# ═══════════════════════════════════════════════════════════════════════
# plexapi rides the hook
# ═══════════════════════════════════════════════════════════════════════


def test_plexapi_collection_moves_go_through_the_pacer(paced):
    server = PlexServer(PLEX, "fake-token", session=paced.session, timeout=5)
    collection = Collection(server, _collection_element(), initpath="/library/collections/5")
    items = [SimpleNamespace(ratingKey=key) for key in (11, 12, 13)]
    collection.moveItem(items[1], after=items[0])
    collection.moveItem(items[2], after=items[1])
    server.query("/library/metadata/11", method=server._session.delete)
    assert paced.pacer.writes == 3
    assert paced.clock.sleeps == [1.0, 1.0]
    moves = [url for method, url, _ in paced.adapter.sent if method == "PUT"]
    assert moves[0].startswith(f"{PLEX}/library/collections/5/items/12/move?after=11")


def _collection_element():
    from xml.etree import ElementTree  # nosec B405 - parsing a literal test fixture

    return ElementTree.fromstring('<Directory ratingKey="5" key="/library/collections/5/children" title="Test" smart="0" subtype="movie" type="collection"/>')  # nosec B314


# ═══════════════════════════════════════════════════════════════════════
# Wiring and bypass guards
# ═══════════════════════════════════════════════════════════════════════


def test_plex_library_installs_the_pacer_on_the_session_it_hands_plexapi(monkeypatch):
    from modules import builder  # noqa: F401 - modules.plex and modules.builder import each other; builder must load first
    from modules import plex as plex_module
    from modules.library import Library
    from modules.media_server import PlexMediaServer

    class Stop(Exception):
        pass

    captured = {}

    def fake_server(baseurl, token, session, timeout):
        captured["session"] = session
        raise Stop()

    def fake_library_init(self, config, params):
        self.config = config
        self.server = params["server"]

    monkeypatch.setattr(Library, "__init__", fake_library_init)
    monkeypatch.setattr(plex_module, "TracedPlexServer", fake_server)
    # modules.plex binds util.logger at import, which is None unless an earlier test in the same process set it up; under pytest-xdist
    # that depends on which worker runs this test, so it gets its own logger.
    monkeypatch.setattr(plex_module, "logger", MagicMock())
    session = requests.Session()
    config = SimpleNamespace(Requests=SimpleNamespace(session=session, global_ssl=True))
    params = {
        "server": PlexMediaServer(url=PLEX, token="fake-token", timeout=5),
        "plex": {"clean_bundles": False, "empty_trash": False, "optimize": False, "write_delay": 2.5, "write_slow_threshold": None},
    }
    with pytest.raises(Stop):
        plex_module.Plex(config, params)
    pacer = plex_pacer.pacer_for(captured["session"], PLEX)
    assert pacer is not None
    assert (pacer.write_delay, pacer.write_slow_threshold, pacer.write_backoff_factor) == (2.5, 1.0, 2.0)


MODULES = pathlib.Path(__file__).resolve().parent.parent / "modules"
# Raw HTTP that does not ride a Requests session. None of these may target Plex; add an entry only with a reason.
RAW_HTTP_ALLOWED = {
    ("request.py", "Session"): "creates the shared and per-service sessions that Plex.__init__ installs the pacer on",
    ("silo.py", "put"): "uploads a report to the public transfer service, never Plex",
    ("apple_chart.py", "Session"): "fallback session for Apple's public charts, never Plex",
    ("spotify_chart.py", "Session"): "fallback session for Spotify's public charts, never Plex",
    ("integrity.py", "Session"): "fetches upstream source hashes from GitHub, never Plex",
    ("exhaustive_reconcile.py", "Session"): "timeout-bounded session for Radarr, never Plex",
    ("streams.py", "post"): "fire-and-forget wake-up POST to the configured stream_notify_url, never Plex",
}
RAW_HTTP_CALLS = {"get", "put", "post", "delete", "patch", "head", "request", "Session", "session"}


def test_no_module_sends_raw_http_around_the_session_hook():
    """Every Plex request must leave through a session the pacer is installed on. A new requests.put/post/... or
    requests.Session() in modules/ would bypass it, so this fails until the call is routed through the Plex
    session or listed above with a reason."""
    found = set()
    for path in sorted(MODULES.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                if node.func.value.id == "requests" and node.func.attr in RAW_HTTP_CALLS:
                    found.add((path.name, node.func.attr))
                if node.func.value.id in ("urllib", "http") or node.func.attr == "urlopen":
                    found.add((path.name, node.func.attr))
    assert found == set(RAW_HTTP_ALLOWED)


def test_plexapi_server_is_only_built_with_the_paced_session():
    """The only PlexServer Kometa builds is in Plex.__init__, after the pacer is installed on self.session."""
    calls = []
    for path in sorted(MODULES.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("PlexServer", "TracedPlexServer"):
                session = next((kw.value for kw in node.keywords if kw.arg == "session"), None)
                calls.append((path.name, ast.unparse(session) if session is not None else None))
    assert calls == [("plex.py", "self.session")]


# ═══════════════════════════════════════════════════════════════════════
# Per-library summary in meta.log
# ═══════════════════════════════════════════════════════════════════════


def test_each_library_logs_only_its_own_writes(paced):
    library = SimpleNamespace(write_pacer=paced.pacer)
    paced.session.put(f"{PLEX}/earlier-library")
    start = plex_pacer.library_start(library)
    paced.adapter.duration = 3.0
    paced.session.put(f"{PLEX}/a")
    paced.adapter.status = 500
    paced.adapter.duration = 0.1
    paced.session.put(f"{PLEX}/b")
    logged = []
    plex_pacer.log_library(library, start, logged.append)
    assert logged == ["Plex write pacing: 2 writes, 1 slow, 1 failed, 7.0s spent waiting"]


def test_library_summary_is_a_no_op_without_a_pacer_or_with_pacing_off(paced):
    logged = []
    jellyfin = SimpleNamespace()
    plex_pacer.log_library(jellyfin, plex_pacer.library_start(jellyfin), logged.append)
    paced.pacer.configure(write_delay=0, write_slow_threshold=1, write_backoff_factor=0)
    plex = SimpleNamespace(write_pacer=paced.pacer)
    plex_pacer.log_library(plex, plex_pacer.library_start(plex), logged.append)
    assert logged == []


def test_run_libraries_logs_the_summary_after_every_library():
    """kometa.py cannot be imported in tests, so check its per-library loop calls the helpers around the try block."""
    tree = ast.parse((MODULES.parent / "kometa.py").read_text(encoding="utf-8"))
    run_libraries = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_libraries")
    loop = next(node for node in ast.walk(run_libraries) if isinstance(node, ast.For) and ast.unparse(node.iter) == "config.libraries")
    calls = [ast.unparse(stmt) for stmt in loop.body if isinstance(stmt, (ast.Assign, ast.Expr))]
    assert "pacing_start = plex_pacer.library_start(library)" in calls
    assert calls[-1] == "plex_pacer.log_library(library, pacing_start, logger.info)"
    tries = [index for index, stmt in enumerate(loop.body) if isinstance(stmt, ast.Try)]
    assert tries and tries[-1] == len(loop.body) - 2, "the summary must follow the try/except so a failed library still logs it"
