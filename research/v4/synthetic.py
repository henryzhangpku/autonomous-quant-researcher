"""A deterministic synthetic point-in-time source, the only data source shipped here.

Prices follow a seeded random walk, published at each session's close. Every 63
sessions each instrument reports an ``earnings`` event with a ``surprise`` field
(published the evening after the quarter's last session) and a quarterly ``sales``
value published with the event, then restated 21 sessions later.

``drift_after_surprise`` plants an effect for tests and demos: after an event with
``surprise > 1``, the next ``drift_sessions`` closes each rise by that fraction. With
the default of zero there is nothing to find.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from research.v4.pit import Event, Point

QUARTER = 63


def business_days(start: date, count: int) -> list[date]:
    out, day = [], start
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


@dataclass
class SyntheticSource:
    seed: int = 7
    instruments: int = 6
    sessions_count: int = 756
    start: date = date(2020, 1, 2)
    volatility: float = 0.015
    drift_after_surprise: float = 0.0
    drift_sessions: int = 5
    close_utc: time = time(21, 0)

    def __post_init__(self) -> None:
        self.name = f"synthetic(seed={self.seed})"
        self._days = business_days(self.start, self.sessions_count)
        self._build()

    def _at(self, day: date, hours_after_close: float = 0.0) -> datetime:
        return datetime.combine(day, self.close_utc, tzinfo=timezone.utc) + timedelta(hours=hours_after_close)

    def _build(self) -> None:
        rng = random.Random(self.seed)
        self._points: list[Point] = []
        self._events: list[Event] = []
        for k in range(self.instruments):
            name = f"SYN{k:02d}"
            price, boost_left, sales = 100.0, 0, 1000.0 * (1 + k)
            for i, day in enumerate(self._days):
                step = rng.gauss(0.0, self.volatility)
                if boost_left:
                    step += self.drift_after_surprise
                    boost_left -= 1
                price *= 1.0 + step
                self._points.append(Point(name, "close", day, self._at(day), round(price, 6)))
                if i % QUARTER == QUARTER - 1:
                    surprise = rng.gauss(0.0, 1.0)
                    sales *= 1.0 + rng.gauss(0.02, 0.05)
                    published = self._at(day, 2.0)  # after the close: tradable next session
                    self._events.append(Event(name, "earnings", published,
                                              {"surprise": round(surprise, 6)}))
                    self._points.append(Point(name, "sales", day, published, round(sales, 3)))
                    if i + 21 < len(self._days):  # restated a month later
                        self._points.append(Point(name, "sales", day, self._at(self._days[i + 21]),
                                                  round(sales * (1 + rng.gauss(0, 0.01)), 3)))
                    if surprise > 1:
                        boost_left = self.drift_sessions

    def points(self) -> list[Point]:
        return list(self._points)

    def events(self) -> list[Event]:
        return list(self._events)

    def sessions(self) -> list[date]:
        return list(self._days)

    @property
    def content_hash(self) -> str:
        text = repr((self._points, self._events)).encode()
        return hashlib.sha256(text).hexdigest()
