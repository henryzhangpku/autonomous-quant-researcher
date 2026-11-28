"""A generic point-in-time panel: every value knows its period and when it became public.

A :class:`Point` is one value of one field for one instrument: the period it describes
(``period_end``) and the moment it was published (``published_at``). The same period can
be published more than once (a restatement); each publication is a separate point, and a
reader at time ``t`` sees the latest publication made on or before ``t``. Nothing is
forward-filled, interpolated or backfilled: a value not yet published is ``None``.

An :class:`Event` is a dated occurrence for one instrument (an earnings release, a filing,
an index change) with numeric fields, visible from its ``published_at``.

Data reaches the panel through a :class:`PITSource`, an interface rather than a bundled
vendor client. :mod:`research.v4.synthetic` is the only source shipped here.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from typing import Iterable, Mapping, Protocol, Sequence

NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


class PITError(ValueError):
    """Data that breaks the point-in-time rules."""


@dataclass(frozen=True, slots=True)
class Point:
    instrument: str
    field: str
    period_end: date
    published_at: datetime
    value: float


@dataclass(frozen=True, slots=True)
class Event:
    instrument: str
    kind: str
    published_at: datetime
    fields: Mapping[str, float] = field(default_factory=dict)


class PITSource(Protocol):
    """Anything that can hand over points and events. Adapters implement this."""

    name: str

    def points(self) -> Iterable[Point]: ...

    def events(self) -> Iterable[Event]: ...

    def sessions(self) -> Sequence[date]: ...


def _utc(stamp: datetime, what: str) -> datetime:
    if not isinstance(stamp, datetime) or stamp.tzinfo is None:
        raise PITError(f"{what} must be a timezone-aware datetime")
    return stamp.astimezone(timezone.utc)


def _check_point(point: Point) -> Point:
    if not point.instrument or not NAME.match(point.field):
        raise PITError(f"bad instrument or field name: {point.instrument!r} {point.field!r}")
    published = _utc(point.published_at, "published_at")
    if isinstance(point.value, bool) or not isinstance(point.value, (int, float)) \
            or not math.isfinite(point.value):
        raise PITError(f"{point.instrument}.{point.field} {point.period_end}: value must be finite")
    if published.date() < point.period_end:
        raise PITError(f"{point.instrument}.{point.field}: published {published.date()} "
                       f"before its period ends {point.period_end}")
    return Point(point.instrument, point.field, point.period_end, published, float(point.value))


def _check_event(event: Event) -> Event:
    if not event.instrument or not NAME.match(event.kind):
        raise PITError(f"bad event: {event.instrument!r} {event.kind!r}")
    for name, value in event.fields.items():
        if not NAME.match(name) or isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(value):
            raise PITError(f"event {event.kind} field {name!r} must be a finite number")
    return Event(event.instrument, event.kind, _utc(event.published_at, "published_at"),
                 {k: float(v) for k, v in event.fields.items()})


class PITPanel:
    """Point-in-time reads over a fixed set of points, events and trading sessions.

    ``close_utc`` is the decision cut-off on each session: a decision "at session d"
    sees what was published on or before d at that time.
    """

    def __init__(self, points: Iterable[Point], events: Iterable[Event] = (),
                 sessions: Sequence[date] = (), *, close_utc: time = time(21, 0)):
        self.close_utc = close_utc
        self.sessions = tuple(sorted(set(sessions)))
        self._points = sorted((_check_point(p) for p in points),
                              key=lambda p: (p.instrument, p.field, p.published_at, p.period_end))
        self._events = sorted((_check_event(e) for e in events),
                              key=lambda e: (e.published_at, e.instrument, e.kind))
        self._series: dict[tuple[str, str], list[Point]] = defaultdict(list)
        for point in self._points:
            self._series[(point.instrument, point.field)].append(point)
        self._published = {key: [p.published_at for p in pts] for key, pts in self._series.items()}
        self._event_times = [e.published_at for e in self._events]
        self.instruments = tuple(sorted({p.instrument for p in self._points}
                                        | {e.instrument for e in self._events}))

    @classmethod
    def from_source(cls, source: PITSource, **kwargs) -> "PITPanel":
        return cls(source.points(), source.events(), source.sessions(), **kwargs)

    # -- time ----------------------------------------------------------------------

    def decision_time(self, session: date) -> datetime:
        return datetime.combine(session, self.close_utc, tzinfo=timezone.utc)

    def truncated(self, at: datetime) -> "PITPanel":
        """The panel as it stood at ``at``: nothing published later exists in it."""
        at = _utc(at, "at")
        return PITPanel([p for p in self._points if p.published_at <= at],
                        [e for e in self._events if e.published_at <= at],
                        self.sessions, close_utc=self.close_utc)

    # -- reads ---------------------------------------------------------------------

    def _known(self, instrument: str, name: str, at: datetime) -> dict[date, Point]:
        """Each period's latest publication on or before ``at``."""
        key = (instrument, name)
        points = self._series.get(key, ())
        cut = bisect.bisect_right(self._published.get(key, ()), _utc(at, "at"))
        latest: dict[date, Point] = {}
        for point in points[:cut]:  # sorted by publication, so later ones overwrite
            latest[point.period_end] = point
        return latest

    def history(self, instrument: str, name: str, at: datetime, count: int) -> list[float] | None:
        """The last ``count`` periods' values as known at ``at``, oldest first."""
        known = self._known(instrument, name, at)
        if len(known) < count:
            return None
        return [known[period].value for period in sorted(known)[-count:]]

    def value(self, instrument: str, name: str, at: datetime, lag: int = 0) -> float | None:
        values = self.history(instrument, name, at, lag + 1)
        return None if values is None else values[0]

    def on_period(self, instrument: str, name: str, period: date, at: datetime) -> float | None:
        """The value for exactly ``period``, as known at ``at``."""
        point = self._known(instrument, name, at).get(period)
        return None if point is None else point.value

    def events_between(self, kind: str, after: datetime | None, until: datetime) -> list[Event]:
        """Events of ``kind`` published in (after, until]."""
        lo = 0 if after is None else bisect.bisect_right(self._event_times, _utc(after, "after"))
        hi = bisect.bisect_right(self._event_times, _utc(until, "until"))
        return [e for e in self._events[lo:hi] if e.kind == kind]

    # -- identity ------------------------------------------------------------------

    @property
    def content_hash(self) -> str:
        rows = [[p.instrument, p.field, p.period_end.isoformat(), p.published_at.isoformat(), p.value]
                for p in self._points]
        events = [[e.instrument, e.kind, e.published_at.isoformat(), dict(sorted(e.fields.items()))]
                  for e in self._events]
        payload = {"points": rows, "events": events, "sessions": [s.isoformat() for s in self.sessions],
                   "close_utc": self.close_utc.isoformat()}
        data = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(data.encode()).hexdigest()


def as_points(rows: Iterable[Mapping[str, object]]) -> list[Point]:
    """Points from plain mappings (for file-based adapters): ISO dates and timestamps."""
    out = []
    for row in rows:
        out.append(Point(str(row["instrument"]), str(row["field"]),
                         date.fromisoformat(str(row["period_end"])),
                         datetime.fromisoformat(str(row["published_at"])), row["value"]))  # type: ignore[arg-type]
    return out
