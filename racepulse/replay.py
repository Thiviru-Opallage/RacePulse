"""Point-in-time race views over immutable, ordered event streams."""

from bisect import bisect_right
from collections import defaultdict
from math import isfinite
from typing import Generic, TypeVar

from racepulse.domain import Event, SessionData, Snapshot, Standing

T = TypeVar("T", bound=Event)


class Timeline(Generic[T]):
    def __init__(self, events: list[T]):
        self.events = sorted(events, key=lambda item: item.t)
        self.times = [event.t for event in self.events]

    def last(self, t: float) -> T | None:
        end = bisect_right(self.times, t)
        return self.events[end - 1] if end else None

    def between(self, t: float, start: float = 0) -> list[T]:
        return self.events[
            bisect_right(self.times, start) if start else 0 : bisect_right(self.times, t)
        ]


def by_driver(events):
    grouped = defaultdict(list)
    for event in events:
        grouped[event.driver].append(event)
    return {driver: Timeline(items) for driver, items in grouped.items()}


class Replay:
    def __init__(self, data: SessionData):
        self.data = data
        self.session = data.session
        self.laps = by_driver(data.laps)
        self.coordinates = by_driver(
            [p for p in data.positions if p.x is not None and p.y is not None]
        )
        self.positions = by_driver([p for p in data.positions if p.position is not None])
        self.gaps = by_driver([p for p in data.positions if p.gap is not None or p.laps_down])
        self.telemetry = by_driver(data.telemetry)
        self.weather = Timeline(data.weather)
        self.flags = Timeline(data.flags)
        self.pits = Timeline(data.pits)

    def cursor(self, t: float) -> float:
        if not isfinite(t) or not 0 <= t <= self.session.duration:
            raise ValueError("Replay time is outside the session")
        return t

    def history(self, driver: str, t: float):
        self.cursor(t)
        timeline = self.laps.get(driver)
        return timeline.between(t) if timeline else []

    def samples(self, driver: str, t: float, window: float = 100):
        self.cursor(t)
        timeline = self.telemetry.get(driver)
        return timeline.between(t, max(0, t - window)) if timeline else []

    def snapshot(self, t: float) -> Snapshot:
        self.cursor(t)
        standings = []
        for driver in self.session.drivers:
            code = driver.code
            history = self.history(code, t)
            lap = history[-1] if history else None
            position = self.positions[code].last(t) if code in self.positions else None
            gap = self.gaps[code].last(t) if code in self.gaps else None
            coord = self.coordinates[code].last(t) if code in self.coordinates else None
            if coord is not None and t - coord.t > 20:
                coord = None
            if gap is not None and t - gap.t > 30:
                gap = None
            standings.append(
                Standing(
                    driver=driver,
                    position=position.position if position else lap.position if lap else None,
                    gap=gap.gap if gap else None,
                    laps_down=gap.laps_down if gap else None,
                    last=lap,
                    best=min(
                        (row.seconds for row in history if row.clean and row.seconds), default=None
                    ),
                    x=coord.x if coord else None,
                    y=coord.y if coord else None,
                )
            )
        standings.sort(
            key=lambda row: (
                row.position if row.position is not None else 999,
                -(row.last.number if row.last else 0),
                row.last.t if row.last else 0,
                row.driver.number,
            )
        )
        return Snapshot(
            t=t,
            lap=max((row.last.number for row in standings if row.last), default=0),
            standings=standings,
            flag=self.flags.last(t),
            weather=self.weather.last(t),
            pits=self.pits.between(t),
            outline=self.data.outline if t >= self.data.outline_available_at else [],
        )
