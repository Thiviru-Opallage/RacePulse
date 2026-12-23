from datetime import UTC, datetime, timedelta

import httpx
import pytest

from racepulse.demo import sample
from racepulse.openf1 import flags_at, openf1_race
from racepulse.providers import enrich_meteo, enrich_openf1, truth
from racepulse.replay import Replay


def test_openf1_enrichment_matches_clock_and_observes_timestamps():
    data = sample(include_streams=False)
    origin = data.session.starts_at
    code = data.session.drivers[0].code

    def get(request):
        rows = {
            "sessions": [
                {
                    "session_name": "Race",
                    "year": 2025,
                    "country_name": "Bahrain",
                    "date_start": origin.isoformat(),
                    "session_key": 124,
                }
            ],
            "position": [
                {
                    "date": (origin + timedelta(seconds=3)).isoformat(),
                    "driver_number": 4,
                    "position": 2,
                }
            ],
            "intervals": [
                {
                    "date": (origin + timedelta(seconds=4)).isoformat(),
                    "driver_number": 4,
                    "gap_to_leader": "+1 LAP",
                }
            ],
        }[request.url.path.rsplit("/", 1)[-1]]
        return httpx.Response(200, json=rows)

    with httpx.Client(transport=httpx.MockTransport(get)) as client:
        result = Replay(enrich_openf1(data, client, 124))
        before = next(row for row in result.snapshot(2).standings if row.driver.code == code)
        after = next(row for row in result.snapshot(4).standings if row.driver.code == code)
        assert before.position is None and before.laps_down is None
        assert after.position == 2 and after.laps_down == 1
        assert result.positions[code].last(4).source == "OpenF1"
    assert truth("false") is False and truth("true") is True


def test_meteo_fill_is_retrospective_and_delayed():
    data = sample(include_streams=False).model_copy(update={"weather": []})

    def get(request):
        assert request.url.params["wind_speed_unit"] == "ms"
        return httpx.Response(
            200,
            json={
                "hourly": {
                    "time": ["2025-04-12T15:00"],
                    "temperature_2m": [29.4],
                    "relative_humidity_2m": [30],
                    "wind_speed_10m": [2],
                    "precipitation": [0],
                }
            },
        )

    with httpx.Client(transport=httpx.MockTransport(get)) as client:
        augmented = enrich_meteo(data, client, 26.03, 50.51)
    view = Replay(augmented)
    assert view.snapshot(3599).weather is None
    assert view.snapshot(3600).weather.retrospective
    assert view.snapshot(3600).weather.track is None


def test_explicit_openf1_key_rejects_cross_join():
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    ) as client:
        with pytest.raises(ValueError, match="did not match"):
            enrich_openf1(sample(include_streams=False), client, 1)


def test_openf1_standalone_import_tracks_pit_exit_and_avoids_future_stint_data(monkeypatch):
    monkeypatch.setattr("racepulse.openf1.sleep", lambda _: None)
    origin = datetime(2024, 3, 2, 15, tzinfo=UTC)

    def stamp(t):
        return (origin + timedelta(seconds=t)).isoformat()

    rows = {
        "sessions": [
            {
                "session_key": 9472,
                "session_name": "Race",
                "year": 2024,
                "country_name": "Bahrain",
                "date_start": stamp(0),
                "date_end": stamp(600),
                "circuit_short_name": "Sakhir",
            }
        ],
        "drivers": [{"driver_number": 1, "name_acronym": "VER", "team_colour": "3671c6"}],
        "race_control": [{"date": stamp(1), "flag": "GREEN", "scope": "Track"}],
        "stints": [
            {
                "driver_number": 1,
                "stint_number": 1,
                "lap_start": 1,
                "lap_end": 2,
                "compound": "MEDIUM",
                "tyre_age_at_start": 0,
            },
            {
                "driver_number": 1,
                "stint_number": 2,
                "lap_start": 3,
                "lap_end": 4,
                "compound": "HARD",
                "tyre_age_at_start": 2,
            },
        ],
        "laps": [
            {
                "date_start": stamp(2 + (lap - 1) * 100),
                "driver_number": 1,
                "lap_number": lap,
                "lap_duration": 100,
                "is_pit_out_lap": lap == 3,
            }
            for lap in range(1, 5)
        ],
        "pit": [{"date": stamp(191), "driver_number": 1, "lap_number": 2, "lane_duration": 21}],
        "weather": [{"date": stamp(200), "rainfall": 0, "track_temperature": 37}],
        "position": [{"date": stamp(205), "driver_number": 1, "position": 1}],
        "intervals": [],
    }

    def get(request):
        return httpx.Response(200, json=rows[request.url.path.rsplit("/", 1)[-1]])

    with httpx.Client(transport=httpx.MockTransport(get)) as client:
        data = openf1_race(2024, 1, "Bahrain Grand Prix", "Bahrain", origin, None, False, client)

    replay = Replay(data)
    assert data.session.source == "OpenF1"
    assert replay.snapshot(201).pits == []
    assert replay.snapshot(212).pits[0].seconds == 21
    assert replay.snapshot(250).standings[0].last.compound == "MEDIUM"
    assert replay.snapshot(302).standings[0].last.tyre_age == 3
    assert replay.snapshot(302).standings[0].last.pitted
    assert replay.snapshot(199).weather is None
    assert replay.snapshot(200).weather.track == 37


def test_openf1_track_clear_ends_vsc_after_the_ending_message():
    origin = datetime(2024, 3, 24, 4, tzinfo=UTC)
    rows = [
        {"flag": "GREEN", "scope": "Track"},
        {"category": "SafetyCar", "message": "VIRTUAL SAFETY CAR DEPLOYED"},
        {"flag": "CLEAR", "scope": "Track"},
        {"category": "SafetyCar", "message": "VIRTUAL SAFETY CAR ENDING"},
        {"flag": "CLEAR", "scope": "Sector", "sector": 15},
        {"flag": "CLEAR", "scope": "Track"},
        {"flag": "CHEQUERED", "scope": "Track"},
        {"flag": "CLEAR", "scope": "Track"},
    ]
    for t, row in enumerate(rows):
        row["date"] = (origin + timedelta(seconds=t)).isoformat()
    assert [(flag.t, flag.status) for flag in flags_at(rows, origin)] == [
        (0, "Green"),
        (1, "Virtual safety car"),
        (5, "Green"),
        (6, "Chequered"),
    ]
