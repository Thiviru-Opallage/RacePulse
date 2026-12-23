from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from racepulse.domain import (
    Driver,
    Flag,
    Lap,
    Pit,
    Position,
    Session,
    SessionData,
    Telemetry,
    Weather,
)
from racepulse.replay import Replay


@pytest.fixture
def race():
    return SessionData(
        session=Session(
            id="test-replay",
            name="Replay test",
            circuit="Test circuit",
            country="Test",
            year=2024,
            round=1,
            starts_at=datetime(2024, 1, 1, tzinfo=UTC),
            duration=300,
            source="FastF1",
            drivers=[Driver(code="ONE", number=1, name="Driver One", team="Test", color="#abcdef")],
        ),
        laps=[
            Lap(t=190, source="test", driver="ONE", number=2, seconds=90),
            Lap(t=100, source="test", driver="ONE", number=1, seconds=100, clean=True),
        ],
        flags=[
            Flag(t=101, source="test", status="Safety car"),
            Flag(t=0, source="test", status="Green"),
        ],
        weather=[Weather(t=111, source="test", track=48), Weather(t=0, source="test", track=32)],
        pits=[Pit(t=191, source="test", driver="ONE", lap=2, seconds=20)],
        positions=[
            Position(t=103, source="test", driver="ONE", position=2, gap=3.2, x=9, y=3),
            Position(t=98, source="test", driver="ONE", position=1, gap=0, x=8, y=3),
        ],
        telemetry=[
            Telemetry(t=100, source="test", driver="ONE", speed=200),
            Telemetry(t=102, source="test", driver="ONE", speed=300),
        ],
        outline=[(0, 0), (10, 5)],
        outline_available_at=190,
    )


def test_seek_has_exact_edges_and_ignores_future(race):
    replay = Replay(race)
    view = replay.snapshot(100)
    assert view.lap == 1
    assert view.flag.status == "Green"
    assert view.weather.track == 32
    assert view.standings[0].position == 1
    assert view.standings[0].x == 8
    assert view.pits == [] and view.outline == []
    assert [point.speed for point in replay.samples("ONE", 100)] == [200]
    assert replay.snapshot(200).pits[0].seconds == 20
    assert replay.snapshot(200).outline == race.outline
    assert replay.snapshot(200).standings[0].x is None
    assert replay.snapshot(100) == view


def test_snapshot_equals_physically_truncated_archive(race):
    replay = Replay(race)
    truncated = race.model_copy(
        update={
            name: [row for row in getattr(race, name) if row.t <= 100]
            for name in ("laps", "flags", "weather", "pits", "positions", "telemetry")
        }
    )
    assert replay.snapshot(100) == Replay(truncated).snapshot(100)
    assert replay.history("ONE", 100) == Replay(truncated).history("ONE", 100)
    assert replay.samples("ONE", 100) == Replay(truncated).samples("ONE", 100)


def test_rejects_invalid_cursor_and_data(race):
    replay = Replay(race)
    for cursor in (-1, 301, float("nan")):
        with pytest.raises(ValueError):
            replay.snapshot(cursor)
    data = race.model_dump()
    data["laps"].append(data["laps"][0])
    with pytest.raises(ValidationError, match="unique"):
        SessionData.model_validate(data)
