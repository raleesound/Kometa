"""Pace mutating Plex requests so a run never monopolises Plex's database.

Plex keeps its library in SQLite and serialises writers. Kometa's collection writes (item moves for a custom
sort order, batched collection tag edits, collection deletes) each hold that write lock for 0.5 to 5 seconds,
and Kometa used to issue them back to back with only a few milliseconds between them. Any other writer, such
as a member's player marking an episode as watched, waits on the busy database and Plex gives up after ten
seconds with an HTTP 500, so watch state is lost while a run is sorting a large collection.

The pacer is one choke point on the requests session Plex uses. Every PUT, POST, DELETE and PATCH sent to a
registered Plex host goes through it; reads (GET, HEAD, OPTIONS) and requests to other hosts pass straight
through. Before a write it waits until the gap required by the previous write has elapsed, measured from the
end of that write, so reads issued in between count toward the gap and a write after a quiet spell does not
wait at all.

The gap after a write is:

* ``write_delay`` seconds after a normal write;
* ``write_backoff_factor`` times the write's own duration when the write took ``write_slow_threshold`` seconds
  or more, which caps Kometa's share of the database write lock at 1 / (1 + factor) while Plex is slow;
* doubled for every recent failed write (HTTP 5xx, timeout or connection error), up to ``MAX_BACKOFF_LEVEL``
  doublings, and halved again by each healthy write that follows, so the pace recovers gradually.

No gap is ever longer than ``MAX_GAP`` seconds. Writes are also serialised, so concurrent threads never hold
Plex's write lock at the same time.
"""

import threading
import time
from functools import wraps

from requests.exceptions import ConnectionError, Timeout

from modules import timings

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

DEFAULT_WRITE_DELAY = 1.0
DEFAULT_WRITE_SLOW_THRESHOLD = 1.0
DEFAULT_WRITE_BACKOFF_FACTOR = 2.0
MAX_BACKOFF_LEVEL = 5
MAX_GAP = 60.0

CONFIG_DEFAULTS = {
    "write_delay": DEFAULT_WRITE_DELAY,
    "write_slow_threshold": DEFAULT_WRITE_SLOW_THRESHOLD,
    "write_backoff_factor": DEFAULT_WRITE_BACKOFF_FACTOR,
}

_SESSION_ATTR = "_kometa_plex_write_pacers"


class PlexWritePacer:
    """Write pacing state for one Plex server. Thread-safe."""

    def __init__(self, write_delay=DEFAULT_WRITE_DELAY, write_slow_threshold=DEFAULT_WRITE_SLOW_THRESHOLD, write_backoff_factor=DEFAULT_WRITE_BACKOFF_FACTOR, clock=time.monotonic, sleep=time.sleep):
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self.next_write_at = None
        self.level = 0
        self.writes = 0
        self.slow_writes = 0
        self.failed_writes = 0
        self.waited = 0.0
        self.configure(write_delay=write_delay, write_slow_threshold=write_slow_threshold, write_backoff_factor=write_backoff_factor)

    def configure(self, write_delay=DEFAULT_WRITE_DELAY, write_slow_threshold=DEFAULT_WRITE_SLOW_THRESHOLD, write_backoff_factor=DEFAULT_WRITE_BACKOFF_FACTOR):
        for name, value in (("write_delay", write_delay), ("write_slow_threshold", write_slow_threshold), ("write_backoff_factor", write_backoff_factor)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"{name} must be a number greater than or equal to 0, got {value!r}")
        self.write_delay = float(write_delay)
        self.write_slow_threshold = float(write_slow_threshold)
        self.write_backoff_factor = float(write_backoff_factor)

    @property
    def enabled(self):
        return self.write_delay > 0 or self.write_backoff_factor > 0

    def gap_after(self, duration, failed=False):
        """Return the gap required after a write that took ``duration`` seconds, and update the backoff level."""
        slow = self.write_slow_threshold > 0 and duration >= self.write_slow_threshold
        if failed:
            self.level = min(self.level + 1, MAX_BACKOFF_LEVEL)
        elif not slow and self.level > 0:
            self.level -= 1
        gap = self.write_delay
        if slow or failed:
            gap = max(gap, duration * self.write_backoff_factor)
        if self.level:
            gap *= 2**self.level
        return min(gap, MAX_GAP)

    def run(self, send):
        """Wait for the required gap, call ``send()`` and record how the write went."""
        with self._lock:
            if self.next_write_at is not None:
                wait = self.next_write_at - self._clock()
                if wait > 0:
                    self._sleep(wait)
                    self.waited += wait
            started = self._clock()
            try:
                response = send()
            except (Timeout, ConnectionError):
                self._record(self._clock() - started, failed=True)
                raise
            status = getattr(response, "status_code", 0) or 0
            self._record(self._clock() - started, failed=status >= 500)
            return response

    def _record(self, duration, failed):
        self.writes += 1
        if failed:
            self.failed_writes += 1
        elif self.write_slow_threshold > 0 and duration >= self.write_slow_threshold:
            self.slow_writes += 1
        self.next_write_at = self._clock() + self.gap_after(duration, failed=failed)

    def counters(self):
        """Running totals, to pass back to ``summary(since=...)`` for the writes of one library run."""
        return (self.writes, self.slow_writes, self.failed_writes, self.waited)

    def summary(self, since=None):
        writes, slow, failed, waited = (now - before for now, before in zip(self.counters(), since or (0, 0, 0, 0.0)))
        return f"{writes} writes, {slow} slow, {failed} failed, {waited:.1f}s spent waiting"


def library_start(library):
    """Snapshot a library's pacer before its run, or None for a library without one (Silo)."""
    pacer = getattr(library, "write_pacer", None)
    return None if pacer is None else pacer.counters()


def log_library(library, start, log):
    """Log what the pacer did during one library's run. Several libraries on one Plex server share a pacer, so this
    reports the difference from ``start``. Does nothing for a library without a pacer or with pacing off."""
    pacer = getattr(library, "write_pacer", None)
    if pacer is None or start is None or not pacer.enabled:
        return
    label = getattr(library, "pacing_label", "Plex")
    log(f"{label} write pacing: {pacer.summary(since=start)}")


def _host_key(url):
    return timings._netloc_key(url)


def pacer_for(session, url):
    """Return the pacer installed on ``session`` for the host of ``url``, or None."""
    pacers = getattr(session, _SESSION_ATTR, None)
    if not pacers:
        return None
    return pacers.get(_host_key(url))


def install(session, url, write_delay=DEFAULT_WRITE_DELAY, write_slow_threshold=DEFAULT_WRITE_SLOW_THRESHOLD, write_backoff_factor=DEFAULT_WRITE_BACKOFF_FACTOR):
    """Pace every mutating request ``session`` sends to the host of ``url``.

    Safe to call more than once for the same session and host (one per library): the session is wrapped once,
    the host keeps one pacer whose settings the latest call replaces, and other hosts on a shared session are
    never paced.
    """
    key = _host_key(url)
    if not key:
        raise ValueError("Plex write pacer needs a Plex URL with a host")
    pacers = getattr(session, _SESSION_ATTR, None)
    if pacers is None:
        pacers = {}
        original_request = session.request

        @wraps(original_request)
        def paced_request(method, url, *args, **kwargs):
            pacer = None if str(method).upper() in READ_METHODS else pacers.get(_host_key(url))
            if pacer is None or not pacer.enabled:
                return original_request(method, url, *args, **kwargs)
            return pacer.run(lambda: original_request(method, url, *args, **kwargs))

        session.request = paced_request
        setattr(session, _SESSION_ATTR, pacers)
    settings = {"write_delay": write_delay, "write_slow_threshold": write_slow_threshold, "write_backoff_factor": write_backoff_factor}
    pacer = pacers.get(key)
    if pacer is None:
        pacer = PlexWritePacer(**settings)
        pacers[key] = pacer
    else:
        pacer.configure(**settings)
    return pacer
