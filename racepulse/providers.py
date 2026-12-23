"""Historical source adapters with explicit event-availability timestamps."""

import logging
import math
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import sleep

import httpx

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

log = logging.getLogger(__name__)
OPENF1 = "https://api.openf1.org/v1"
TRACK_STATUS = {
    "1": "Green",
    "2": "Yellow",
    "4": "Safety car",
    "5": "Red",
    "6": "Virtual safety car",
    "7": "VSC ending",
}
COMPOUNDS = {"SOFT", "MEDIUM", "HARD", "INTERMEDIATE", "WET"}


class ArchiveUnavailable(RuntimeError):
    """An upstream archive did not return enough data for a replay."""


def numeric(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def positive(value):
    number = numeric(value)
    return number if number is not None and number > 0 else None


def whole(value, minimum=0):
    number = numeric(value)
    return int(number) if number is not None and number >= minimum and number.is_integer() else None


def seconds(value):
    return numeric(value.total_seconds()) if hasattr(value, "total_seconds") else None


def truth(value):
    text = str(value).lower()
    return {"true": True, "false": False, "1": True, "0": False}.get(text)


def at(timestamp, origin):
    if not isinstance(timestamp, str):
        return None
    try:
        return (datetime.fromisoformat(timestamp) - origin).total_seconds()
    except (ValueError, TypeError):
        return None


def utc_timestamp(value):
    stamp = value.to_pydatetime()
    return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def fastf1_race(year: int, event: str | int, cache: Path, with_telemetry: bool) -> SessionData:
    import fastf1
    from fastf1.exceptions import DataNotLoadedError

    cache.mkdir(parents=True, exist_ok=True)
    fastf1.Cache.enable_cache(str(cache))
    race = fastf1.get_session(year, event, "R")
    scheduled = utc_timestamp(race.event.get_session_date("R", utc=True))
    if scheduled + timedelta(hours=6) > datetime.now(UTC):
        raise ValueError("Only completed historical races are supported")
    race.load(laps=True, telemetry=with_telemetry, weather=True, messages=True)
    try:
        lap_rows = race.laps.to_dict("records")
    except DataNotLoadedError as exc:
        raise ArchiveUnavailable("FastF1 did not provide lap timing for this race") from exc
    if not lap_rows:
        raise ArchiveUnavailable("FastF1 returned no laps for this race")
    # FastF1 creates t0_date only when raw telemetry is loaded.
    try:
        clock_offset = seconds(race.session_start_time) or 0
    except DataNotLoadedError:
        clock_offset = 0
    try:
        origin = utc_timestamp(race.t0_date) if with_telemetry else None
    except (AttributeError, ValueError, DataNotLoadedError):
        origin = None
    aligned_clock = origin is not None
    origin = origin or scheduled - timedelta(seconds=clock_offset)
    drivers, number_to_code = [], {}
    for row in race.results.to_dict("records"):
        number = whole(row.get("DriverNumber"), 1)
        code = str(row.get("Abbreviation", ""))
        if number is None or len(code) != 3 or not code.isalnum() or not code.isupper():
            continue
        color = str(row.get("TeamColor", ""))
        if len(color) != 6 or any(char not in "0123456789abcdefABCDEF" for char in color):
            color = "aab3c4"
        number_to_code[str(number)] = code
        drivers.append(
            Driver(
                code=code,
                number=number,
                name=str(row.get("FullName", code)),
                team=str(row.get("TeamName", "Unknown")),
                color=f"#{color}",
            )
        )
    laps, pits, starts = {}, [], {}
    source = "FastF1"
    for row in sorted(lap_rows, key=lambda item: seconds(item.get("Time")) or 0):
        t = seconds(row.get("Time"))
        start = seconds(row.get("LapStartTime"))
        code = number_to_code.get(str(row.get("DriverNumber")))
        lap = whole(row.get("LapNumber"), 1)
        if (
            t is None
            or start is None
            or t < 0
            or code is None
            or lap is None
            or truth(row.get("FastF1Generated"))
        ):
            continue
        compound = row.get("Compound")
        pit_in = seconds(row.get("PitInTime"))
        pit_out = seconds(row.get("PitOutTime"))
        if pit_in is not None and (pit_out is None or pit_in < pit_out):
            starts[code] = (pit_in, lap)
        if pit_out is not None and code in starts and pit_out > starts[code][0]:
            entered, pit_lap = starts.pop(code)
            pits.append(
                Pit(t=pit_out, source=source, driver=code, lap=pit_lap, seconds=pit_out - entered)
            )
        if pit_in is not None and pit_out is not None and pit_in > pit_out:
            starts[code] = (pit_in, lap)
        pitted = pit_in is not None or pit_out is not None
        duration = positive(seconds(row.get("LapTime")))
        sectors = tuple(positive(seconds(row.get(f"Sector{i}Time"))) for i in range(1, 4))
        valid_sectors = all(value is not None for value in sectors)
        laps[code, lap] = Lap(
            t=t,
            source=source,
            driver=code,
            number=lap,
            seconds=duration,
            sectors=sectors,
            compound=compound if compound in COMPOUNDS else "UNKNOWN",
            tyre_age=whole(row.get("TyreLife")),
            stint=whole(row.get("Stint"), 1),
            position=whole(row.get("Position"), 1),
            pitted=pitted,
            clean=bool(
                duration
                and lap > 1
                and not pitted
                and str(row.get("TrackStatus")) == "1"
                and valid_sectors
                and abs(sum(sectors) - duration) <= 0.05
            ),
        )
    if not laps:
        raise ArchiveUnavailable("FastF1 timing did not contain usable completed laps")
    finish = max(lap.t for lap in laps.values())
    duration = max(finish, max((pit.t for pit in pits), default=0))
    positions, telemetry = [], []
    outline, outline_at = [], 0.0
    if with_telemetry:
        for number, code in number_to_code.items():
            for row in observed_rows(getattr(race, "pos_data", {}).get(number), duration):
                x, y = numeric(row.X), numeric(row.Y)
                if x is not None and y is not None:
                    positions.append(
                        Position(t=seconds(row.SessionTime), source=source, driver=code, x=x, y=y)
                    )
            for row in observed_rows(getattr(race, "car_data", {}).get(number), duration):
                telemetry.append(
                    Telemetry(
                        t=seconds(row.SessionTime),
                        source=source,
                        driver=code,
                        speed=whole(row.Speed),
                        throttle=whole(row.Throttle) if 0 <= row.Throttle <= 100 else None,
                        brake=truth(row.Brake),
                        rpm=whole(row.RPM),
                        gear=whole(row.nGear),
                    )
                )
        by_code = {}
        for row in positions:
            by_code.setdefault(row.driver, []).append(row)
        for lap in sorted(laps.values(), key=lambda row: row.t):
            if lap.clean and lap.seconds:
                points = [
                    (p.x, p.y)
                    for p in by_code.get(lap.driver, [])
                    if lap.t - lap.seconds <= p.t <= lap.t
                ]
                if len(points) >= 50:
                    outline, outline_at = [*points, points[0]], lap.t
                    break
    weather = []
    for row in optional_records(race, "weather_data"):
        t = seconds(row.get("Time"))
        if t is not None and 0 <= t <= duration:
            weather.append(
                Weather(
                    t=t,
                    source=source,
                    air=numeric(row.get("AirTemp")),
                    track=numeric(row.get("TrackTemp")),
                    humidity=numeric(row.get("Humidity")),
                    wind=numeric(row.get("WindSpeed")),
                    rain=truth(row.get("Rainfall")),
                )
            )
    flags = []
    for row in optional_records(race, "track_status"):
        t = seconds(row.get("Time"))
        if t is not None and 0 <= t <= duration:
            status = str(row.get("Status"))
            flags.append(Flag(t=t, source=source, status=TRACK_STATUS.get(status, "Unknown")))
    return SessionData(
        session=Session(
            id=f"{year}-round-{int(race.event['RoundNumber']):02d}",
            year=year,
            name=race.event["EventName"],
            circuit=race.event["Location"],
            country=race.event["Country"],
            round=int(race.event["RoundNumber"]),
            starts_at=origin,
            duration=duration,
            scheduled_laps=whole(race.total_laps, 1),
            source=source,
            drivers=drivers,
            clock_aligned=aligned_clock,
        ),
        laps=list(laps.values()),
        positions=positions,
        telemetry=telemetry,
        weather=weather,
        pits=pits,
        flags=flags,
        outline=outline,
        outline_available_at=outline_at,
    )


def optional_records(session, name):
    from fastf1.exceptions import DataNotLoadedError

    try:
        return getattr(session, name).to_dict("records")
    except (AttributeError, ValueError, DataNotLoadedError):
        log.warning("FastF1 %s unavailable", name)
        return []


def observed_rows(frame, duration):
    if frame is None or frame.empty:
        return []
    times = frame.SessionTime.dt.total_seconds()
    frame = frame.loc[times.between(0, duration)].sort_values("SessionTime")
    bins = frame.SessionTime.dt.floor("s")
    return frame.loc[~bins.duplicated()].itertuples(index=False)


def get_json(client: httpx.Client, url: str, params: dict):
    for attempt in range(3):
        response = client.get(url, params=params)
        if response.status_code == 429 and attempt < 2:
            retry_after = numeric(response.headers.get("Retry-After")) or 1
            if retry_after > 25:
                response.raise_for_status()
            sleep(max(1, retry_after))
            continue
        response.raise_for_status()
        return response.json()


def enrich_openf1(
    data: SessionData, client: httpx.Client, session_key: int | None, automatic: bool = True
) -> SessionData:
    session = data.session
    if session.year < 2023 or (not automatic and session_key is None):
        return data
    if not session.clock_aligned:
        if session_key is not None:
            raise ValueError("OpenF1 enrichment needs an absolute clock from FastF1 telemetry")
        log.info("OpenF1 enrichment skipped for %s: estimated clock", session.id)
        return data
    params = (
        {"session_key": session_key}
        if session_key
        else {"year": session.year, "session_name": "Race"}
    )
    meetings = get_json(client, f"{OPENF1}/sessions", params)
    candidates = [
        row
        for row in meetings
        if row.get("session_name") == "Race"
        and row.get("year") == session.year
        and (delta := at(row.get("date_start"), session.starts_at)) is not None
        and abs(delta) <= 5400
        and str(row.get("country_name", "")).casefold() == session.country.casefold()
    ]
    if len(candidates) != 1:
        if session_key is not None:
            raise ValueError("OpenF1 key did not match the selected archived race")
        log.warning("OpenF1 session match ambiguous or unavailable for %s", session.id)
        return data
    key = candidates[0]["session_key"]
    codes = {driver.number: driver.code for driver in session.drivers}
    positions, weather = list(data.positions), list(data.weather)
    channels = ["position", "intervals"] + ([] if weather else ["weather"])
    for channel in channels:
        try:
            rows = get_json(client, f"{OPENF1}/{channel}", {"session_key": key})
        except httpx.HTTPError as exc:
            log.warning("OpenF1 %s unavailable: %s", channel, exc)
            continue
        for row in rows:
            t = at(row.get("date"), session.starts_at)
            if t is None or not 0 <= t <= session.duration:
                continue
            code = codes.get(row.get("driver_number"))
            if channel == "position" and code and whole(row.get("position"), 1):
                positions.append(
                    Position(t=t, source="OpenF1", driver=code, position=row["position"])
                )
            elif channel == "intervals" and code:
                raw = row.get("gap_to_leader")
                gap = numeric(raw)
                lapped = re.fullmatch(r"\+?(\d+)\s*L(?:APS?)?", str(raw).upper())
                down = whole(lapped[1], 1) if lapped else None
                if gap is not None or down:
                    positions.append(
                        Position(t=t, source="OpenF1", driver=code, gap=gap, laps_down=down)
                    )
            elif channel == "weather":
                weather.append(
                    Weather(
                        t=t,
                        source="OpenF1",
                        air=numeric(row.get("air_temperature")),
                        track=numeric(row.get("track_temperature")),
                        humidity=numeric(row.get("humidity")),
                        wind=numeric(row.get("wind_speed")),
                        rain=truth(row.get("rainfall")),
                    )
                )
    return SessionData.model_validate(
        {**data.model_dump(), "positions": positions, "weather": weather}
    )


def enrich_meteo(
    data: SessionData, client: httpx.Client, latitude: float, longitude: float
) -> SessionData:
    if not data.session.clock_aligned or any(not row.retrospective for row in data.weather):
        return data
    session = data.session
    end = session.starts_at + timedelta(seconds=session.duration)
    variables = ("temperature_2m", "relative_humidity_2m", "wind_speed_10m", "precipitation")
    hourly = get_json(
        client,
        "https://archive-api.open-meteo.com/v1/archive",
        {
            "latitude": latitude,
            "longitude": longitude,
            "start_date": session.starts_at.date().isoformat(),
            "end_date": end.date().isoformat(),
            "hourly": ",".join(variables),
            "timezone": "UTC",
            "wind_speed_unit": "ms",
        },
    )["hourly"]
    records = []
    for index, timestamp in enumerate(hourly["time"]):
        # Precipitation is a trailing sum. Wait another hour for all archive fields and
        # keep reanalysis out of models and live-style decisions altogether.
        t = at(f"{timestamp}+00:00", session.starts_at) + 3600
        if not 0 <= t <= session.duration:
            continue
        air, humidity, wind, rain = (numeric(hourly[name][index]) for name in variables)
        records.append(
            Weather(
                t=t,
                source="Open-Meteo",
                retrospective=True,
                air=air,
                humidity=humidity,
                wind=wind,
                rain=rain > 0 if rain is not None else None,
            )
        )
    return SessionData.model_validate({**data.model_dump(), "weather": records})
